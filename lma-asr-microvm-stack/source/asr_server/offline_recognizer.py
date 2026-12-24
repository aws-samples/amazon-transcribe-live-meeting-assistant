# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Offline VAD-segmented recognizer for the ``accurate`` engine.

The ``accurate`` engine is the higher-accuracy **fallback** from
``docs/asr-model-selection-and-recipe.md`` §1/§2 and ``design.md`` §4: an
**offline** transducer (Parakeet TDT 0.6B v2 int8) driven **VAD-segmented** so it
still fits the streaming WebSocket contract. Unlike the frame-synchronous
streaming primary (:class:`asr_server.recognizer.SherpaOnlineRecognizer`), an
offline transducer buffers a whole utterance and decodes at silence, so the only
way to "stream" it is to segment the audio with Silero VAD and decode each closed
utterance offline. It therefore emits **one ``final`` per utterance** (R4.4) and
— because R4.4 permits it — a single synthetic ``partial`` at segment close so
clients with ``interim_results`` on still see the committed text as an interim.

Same :class:`~asr_server.recognizer.Recognizer` interface as the streaming path
(``accept_pcm(bytes) -> list[Event]``, ``flush() -> list[Event]``), so
:mod:`asr_server.ws_server` / :mod:`asr_server.warmup` drive both engines through
one seam and the protocol adapter maps the events onto the wire schema.

This module composes two engine-internal collaborators — a
:class:`asr_server.vad.VadGate` (segmentation) and an
:class:`OfflineDecoderBackend` (per-utterance decode) — and holds a rolling PCM
buffer so the samples for each VAD segment can be handed to the offline decoder.
It never imports the ``asr_protocol`` wire schema (the adapter owns that seam).

Testability without model weights
---------------------------------
Mirrors :mod:`asr_server.recognizer` / :mod:`asr_server.vad`: the recogniser
depends only on the small :class:`OfflineDecoderBackend` protocol (plus the
already-injectable :class:`~asr_server.vad.VadGate`) and takes both by injection.
Tests supply a scripted fake VAD backend and a scripted offline backend — no
weights, no ``sherpa_onnx`` / ``onnxruntime`` / ``numpy`` wheels needed. Production
uses :func:`create_sherpa_offline_backend`, which lazily imports ``sherpa_onnx``
only when a real engine is actually constructed (fail-closed until provisioned).
"""

from __future__ import annotations

import contextlib
import math
import os
import sys
import threading
import time
from array import array
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asr_server.recognizer import (
    DEFAULT_MODEL_DIR,
    DecodeClock,
    Event,
    Recognizer,
    RecognizerEngine,
    SessionConfig,
    SessionConfigError,
    WordTiming,
    log_decode_timing,
    words_from_tokens,
)
from asr_server.vad import (
    SileroVadConfig,
    VadGate,
    create_silero_session,
    make_silero_backend,
)

__all__ = [
    "EdgeConfig",
    "OfflineResult",
    "OfflineDecoderBackend",
    "OfflineModelConfig",
    "SherpaOfflineRecognizer",
    "SherpaOfflineEngine",
    "build_offline_model_config",
    "create_sherpa_offline_backend",
    "create_sherpa_offline_engine",
]

# Standard filenames a sherpa-onnx offline transducer export ships (Parakeet TDT),
# resolved relative to the model dir unless an explicit path / ``ASR_MODEL_*`` env
# overrides them. Deliberately the SAME env var names the streaming path uses
# (:data:`asr_server.recognizer._MODEL_FILES`): only ONE engine's model is baked
# per MicroVM image (recipe doc §4 sizing pins the tier by footprint), so the
# server and warmup resolve the single baked model through one set of env vars.
_MODEL_FILES: tuple[tuple[str, str, str], ...] = (
    ("tokens", "ASR_MODEL_TOKENS", "tokens.txt"),
    ("encoder", "ASR_MODEL_ENCODER", "encoder.onnx"),
    ("decoder", "ASR_MODEL_DECODER", "decoder.onnx"),
    ("joiner", "ASR_MODEL_JOINER", "joiner.onnx"),
)

# Silero VAD model default filename + its env override, resolved under the model
# dir (the offline engine needs BOTH the transducer AND the VAD model to segment).
_VAD_MODEL_ENV = "ASR_VAD_MODEL"
_RESCUE_ENV = "ASR_VAD_RESCUE"
_EDGES_ENV = "ASR_VAD_EDGES"
_RESCUE_SILENT_DB = -120.0
_VAD_MODEL_FILENAME = "silero_vad.onnx"

# The model's sentencepiece vocabulary, which turns a hotword into the model's own
# tokens. A transducer bundle that ships one is decoded with modified beam search,
# so a session can bias its final text towards a few words (SessionConfig.hotwords);
# without one the engine decodes greedily and ignores hotwords, as before.
_BPE_VOCAB_ENV = "ASR_MODEL_BPE_VOCAB"
_BPE_VOCAB_FILENAME = "bpe.vocab"
# ``0`` turns hotword support off even when the vocabulary is present, which puts
# the engine back on greedy decoding.
_HOTWORDS_ENV = "ASR_HOTWORDS"
_HOTWORDS_SCORE_ENV = "ASR_HOTWORDS_SCORE"
# Measured on issue #1096's synthetic set with Parakeet TDT 0.6B v3: 1.0 to 2.0 found
# every spoken "LMA" at clean and 10 dB SNR with no false "LMA" on the controls,
# while 3.0 began rewriting ordinary words ("Alma said..." became "LMA said...").
DEFAULT_HOTWORDS_SCORE = 1.5
# sherpa-onnx's default beam for modified beam search.
DEFAULT_MAX_ACTIVE_PATHS = 4

# A second offline model kind, Qwen3-ASR: convolution frontend + encoder + LLM decoder
# + tokenizer directory, no joiner or tokens file. Selected by ``ASR_MODEL_KIND``.
_MODEL_KIND_ENV = "ASR_MODEL_KIND"
MODEL_KIND_TRANSDUCER = "transducer"
MODEL_KIND_QWEN3_ASR = "qwen3_asr"
MODEL_KIND_COHERE_TRANSCRIBE = "cohere_transcribe"
MODEL_KINDS = (MODEL_KIND_TRANSDUCER, MODEL_KIND_QWEN3_ASR, MODEL_KIND_COHERE_TRANSCRIBE)
_MODEL_LANGUAGE_ENV = "ASR_MODEL_LANGUAGE"
_QWEN3_FILES: tuple[tuple[str, str, str], ...] = (
    ("conv_frontend", "ASR_MODEL_CONV_FRONTEND", "conv_frontend.onnx"),
    ("tokenizer", "ASR_MODEL_TOKENIZER", "tokenizer"),
)
_COHERE_FILES: tuple[tuple[str, str, str], ...] = (
    ("encoder_data", "ASR_MODEL_ENCODER_DATA", "encoder.int8.onnx.data"),
)

# 16-bit signed PCM full-scale magnitude (normalise samples to [-1, 1)). Kept in
# lock-step with :mod:`asr_server.recognizer` / :mod:`asr_server.vad` (same wire
# contract); duplicated rather than importing a private symbol across modules.
_INT16_FULL_SCALE = 32768.0


# --- Offline decode backend -------------------------------------------------


@dataclass(frozen=True)
class OfflineResult:
    """One offline decode of a single utterance (engine-internal, not wire).

    ``text`` is the best hypothesis for the decoded audio. ``words`` carries optional
    per-word timings whose ``s``/``e`` are **relative to the first decoded sample**
    (0-based); :class:`SherpaOfflineRecognizer` offsets them onto the absolute
    session timeline. Empty ``words`` means the backend produced no word timings.
    """

    text: str
    words: list[WordTiming] = field(default_factory=list)


class OfflineDecoderBackend:
    """Minimal offline decode surface the recogniser drives — one per session.

    A structural protocol (kept as a plain base with a ``NotImplementedError``
    default so a scripted fake can stand in without weights). Wraps a single
    sherpa-onnx ``OfflineRecognizer``; :meth:`decode` is called once per VAD
    segment with that segment's normalised float samples and returns the decode.
    """

    def decode(self, sample_rate: int, samples: Sequence[float]) -> OfflineResult:
        """Decode one utterance's float samples in [-1, 1) to an :class:`OfflineResult`."""
        raise NotImplementedError


# --- PCM helpers ------------------------------------------------------------


def _pcm16_to_float32(pcm: bytes) -> list[float]:
    """Decode little-endian 16-bit signed PCM bytes to floats in [-1, 1).

    Pure stdlib (no numpy) so the engine stays importable and testable without
    the ARM inference wheels installed.
    """
    if len(pcm) % 2 != 0:
        raise ValueError("PCM byte length must be even for 16-bit samples")
    samples = array("h")
    samples.frombytes(pcm)
    # ``array('h')`` uses native byte order; the wire format is little-endian.
    if sys.byteorder != "little":
        samples.byteswap()
    return [s / _INT16_FULL_SCALE for s in samples]


# --- Offline recogniser -----------------------------------------------------


class SherpaOfflineRecognizer(Recognizer):
    """VAD-segmented offline recognizer for the ``accurate`` engine.

    Feeds each incoming PCM chunk through a :class:`~asr_server.vad.VadGate` to
    find utterance boundaries while retaining the corresponding samples in a
    rolling buffer. When the gate closes a segment (``speech_end``), the segment's
    samples are handed to the offline decoder and the hypothesis is emitted as a
    ``final`` (optionally preceded by one synthetic ``partial`` — R4.4). Keeps a
    session-monotonic ``segment`` counter and never re-emits a finalized segment.

    Silence yields no VAD segment, so no events (matching the streaming path's
    "silence produces no partials"). :meth:`flush` closes any segment still open
    at end-of-audio and decodes it, so a trailing utterance is never dropped.
    """

    def __init__(
        self,
        vad_gate: VadGate,
        backend: OfflineDecoderBackend,
        *,
        sample_rate: int = 16000,
        emit_segment_partial: bool = True,
        max_idle_ms: int = 2000,
        rescue: RescueConfig | None = None,
        edges: EdgeConfig | None = None,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if max_idle_ms < 0:
            raise ValueError("max_idle_ms must be >= 0")
        self._rescue = rescue
        self._edges = edges
        self._floor_rise = (rescue or RescueConfig()).floor_rise_db_per_frame
        self._prev_seg: tuple[int, int] | None = None
        self._timed: bool | None = None
        self._rescue_frame = sample_rate * 20 // 1000
        self._energy_pos = 0
        self._floor_db: float | None = None
        self._cand_start: int | None = None
        self._cand_end = 0
        self._last_seg_end = 0
        self._vad = vad_gate
        self._backend = backend
        self._sample_rate = sample_rate
        self._emit_segment_partial = emit_segment_partial
        # While no segment is open, retain at most this much trailing audio so a
        # long pre-speech / inter-utterance silence can't grow the buffer without
        # bound (R7 spirit). Must comfortably exceed the gate's ``min_speech_ms +
        # speech_pad_ms`` so a future segment's retroactive padded onset still has
        # its samples buffered — ``from_model`` sizes it from the VAD config.
        if edges is not None:
            max_idle_ms = max(max_idle_ms, edges.context_ms + edges.reach_ms + 1000)
        self._max_idle_samples = sample_rate * max_idle_ms // 1000

        self._segment = 0
        # Rolling buffer of float samples not yet consumed by a decoded segment,
        # with the absolute sample index of ``_buffer[0]`` so VAD timestamps
        # (seconds on the same fed-sample timeline) can be sliced back to samples.
        self._buffer: list[float] = []
        self._buffer_base = 0  # absolute index of _buffer[0]
        self._total_samples = 0  # absolute samples fed so far (drives the timeline)
        self._seg_start_t: float | None = None  # open segment's start time, if any
        self._decodes = 0  # offline decodes run for this session (timing log)

    @classmethod
    def from_model(cls, config: OfflineModelConfig) -> SherpaOfflineRecognizer:
        """Build a recogniser backed by a real sherpa-onnx ``OfflineRecognizer`` + Silero VAD."""
        vad_gate = VadGate.from_model(config.vad)
        backend = create_sherpa_offline_backend(config)
        # Retain enough idle history to cover the gate's retroactive padded onset
        # (min_speech + pad), with a safety margin, so idle pruning never truncates
        # a real segment.
        max_idle_ms = (config.vad.min_speech_ms + config.vad.speech_pad_ms) * 2 + 1000
        return cls(
            vad_gate,
            backend,
            sample_rate=config.sample_rate,
            emit_segment_partial=config.emit_segment_partial,
            max_idle_ms=max_idle_ms,
            rescue=config.rescue,
            edges=config.edges,
        )

    def accept_pcm(self, pcm: bytes) -> list[Event]:
        samples = _pcm16_to_float32(pcm)
        if not samples:
            return []
        self._buffer.extend(samples)
        self._total_samples += len(samples)
        events = self._handle_vad_events(self._vad.accept_pcm(pcm))
        events.extend(self._scan_for_rescue())
        # No segment open (silence / between utterances): cap retained history so a
        # long pause can't grow the buffer without bound. Keeps the most recent
        # ``_max_idle_samples`` so a not-yet-confirmed onset's samples survive.
        if self._seg_start_t is None and len(self._buffer) > self._max_idle_samples:
            keep_from = len(self._buffer) - self._max_idle_samples
            if self._cand_start is not None and self._rescue is not None:
                pad = self._rescue.pad_ms * self._sample_rate // 1000
                keep_from = min(keep_from, self._cand_start - pad - self._buffer_base)
            self._prune_to_index(keep_from)
        return events

    def flush(self) -> list[Event]:
        # ``VadGate.flush`` closes any open segment (emitting a final ``speech_end``)
        # and resets the gate; decode that trailing utterance so it is not dropped.
        events = self._handle_vad_events(self._vad.flush())
        events.extend(self._close_rescue_candidate())
        return events

    def current_segment(self) -> int:
        return self._segment

    def open_segment_start(self) -> float | None:
        return self._seg_start_t

    def _handle_vad_events(self, vad_events: Sequence[Any]) -> list[Event]:
        events: list[Event] = []
        for i, ve in enumerate(vad_events):
            if ve.kind == "speech_start":
                if self._cand_start is not None:
                    onset = round(ve.t * self._sample_rate)
                    if self._cand_end < onset:
                        events.extend(self._close_rescue_candidate(limit=onset))
                    self._cand_start = None
                self._seg_start_t = ve.t
                if self._edges is None:
                    self._prune_before(ve.t)
                else:
                    keep_ms = self._edges.context_ms + self._edges.reach_ms
                    self._prune_before(ve.t - keep_ms / 1000)
            elif self._seg_start_t is not None:  # speech_end closes the open segment
                if self._edges is None:
                    events.extend(self._decode_segment(self._seg_start_t, ve.t))
                    self._last_seg_end = max(self._last_seg_end, round(ve.t * self._sample_rate))
                else:
                    onsets = [e.t for e in vad_events[i + 1 :] if e.kind == "speech_start"]
                    onset = onsets[0] if onsets else self._vad.pending_onset()
                    limit = None if onset is None else round(onset * self._sample_rate)
                    events.extend(self._decode_segment(self._seg_start_t, ve.t, limit=limit))
                self._seg_start_t = None
        return events

    def _decode_segment(
        self, start_t: float, end_t: float, consume: bool = True, limit: int | None = None
    ) -> list[Event]:
        """Decode one closed VAD segment offline and build its ``final`` (+partial)."""
        start_idx = max(0, round(start_t * self._sample_rate))
        end_idx = round(end_t * self._sample_rate)
        context_idx = None
        if self._edges is not None:
            end_idx = min(end_idx, self._total_samples)
            budget = self._edges.max_decode_ms * self._sample_rate // 1000
            span = (start_idx, end_idx)
            start_idx, end_idx = self._extend_edges(start_idx, end_idx, limit)
            if end_idx - start_idx > budget:
                start_idx = max(start_idx, min(span[0], end_idx))
                end_idx = min(end_idx, start_idx + budget)
            self._last_seg_end = max(self._last_seg_end, end_idx)
            if end_idx <= start_idx:
                return []
            start_t, end_t = start_idx / self._sample_rate, end_idx / self._sample_rate
            context_idx = self._context_start(start_idx, end_idx) if self._timed else None
        decode_idx = start_idx if context_idx is None else context_idx
        buf_start = max(0, decode_idx - self._buffer_base)
        buf_end = min(len(self._buffer), max(buf_start, end_idx - self._buffer_base))
        segment_samples = self._buffer[buf_start:buf_end]
        decode_t = (self._buffer_base + buf_start) / self._sample_rate

        result = self._run_decode(segment_samples) if segment_samples else OfflineResult("")
        if self._timed is None and result.text.strip():
            self._timed = bool(result.words)
        if context_idx is not None:
            if result.words and self._edges is not None:
                cut = start_t - decode_t - self._edges.context_lead_ms / 1000
                own_s = start_t - decode_t
                kept = [
                    WordTiming(w=wt.w, s=max(wt.s, own_s), e=max(wt.e, own_s))
                    for wt in result.words
                    if wt.s >= cut
                ]
                result = OfflineResult(text=" ".join(wt.w for wt in kept), words=kept)
            elif result.text.strip():
                decode_t = start_t
                result = self._run_decode(self._buffer[start_idx - self._buffer_base : buf_end])

        if consume:
            if self._edges is None:
                self._prune_to_index(buf_end)
            else:
                context = self._edges.context_ms * self._sample_rate // 1000
                self._prune_to_index(max(start_idx, end_idx - context) - self._buffer_base)

        text = result.text.strip()
        if not text:
            # No hypothesis for this segment (e.g. non-speech that tripped the VAD):
            # emit nothing and do not consume a segment number, mirroring the
            # streaming path's empty-final suppression.
            return []

        events: list[Event] = []
        if self._emit_segment_partial:
            # R4.4: an offline engine MAY emit a single ``partial`` at segment close.
            events.append(
                Event(kind="partial", segment=self._segment, text=text, start=start_t, end=end_t)
            )
        # Word timings are relative to the first decoded sample; offset onto the
        # absolute session timeline so ``final`` word times line up with start/end.
        offset = start_t if self._edges is None else decode_t
        words = (
            [WordTiming(w=wt.w, s=wt.s + offset, e=wt.e + offset) for wt in result.words]
            if result.words
            else None
        )
        events.append(
            Event(
                kind="final",
                segment=self._segment,
                text=text,
                start=start_t,
                end=end_t,
                words=words,
            )
        )
        self._segment += 1
        self._prev_seg = (start_idx, end_idx)
        return events

    def _run_decode(self, samples: list[float]) -> OfflineResult:
        clock = DecodeClock()
        result = self._backend.decode(self._sample_rate, samples)
        log_decode_timing(
            "offline",
            clock,
            audio_seconds=len(samples) / self._sample_rate,
            first_in_session=self._decodes == 0,
            lock_wait_seconds=getattr(self._backend, "last_lock_wait_s", None),
        )
        self._decodes += 1
        return result

    def _frame_level(self, idx: int) -> float:
        lo = idx - self._buffer_base
        chunk = self._buffer[lo : lo + self._rescue_frame]
        power = sum(x * x for x in chunk) / self._rescue_frame
        return 10.0 * math.log10(power) if power > 1e-12 else _RESCUE_SILENT_DB

    def _extend_edges(self, start: int, end: int, limit: int | None) -> tuple[int, int]:
        cfg = self._edges
        if cfg is None:
            return start, end
        sr, frame = self._sample_rate, self._rescue_frame
        floor = _RESCUE_SILENT_DB if self._floor_db is None else self._floor_db
        trigger = max(floor + cfg.rise_db, cfg.min_trigger_db)
        steps = cfg.reach_ms * sr // 1000 // frame
        max_quiet = cfg.gap_ms * sr // 1000 // frame
        tail = cfg.tail_ms * sr // 1000
        lower = max(self._last_seg_end, self._buffer_base)
        upper = self._total_samples if limit is None else min(limit, self._total_samples)

        def reach(pos: int, step: int) -> int | None:
            best, quiet = None, 0
            for _ in range(steps):
                pos += step
                if pos < lower or pos + frame > upper:
                    break
                if self._frame_level(pos) >= trigger:
                    best, quiet = pos, 0
                else:
                    quiet += 1
                    if quiet > max_quiet:
                        break
            return best

        first = reach(start, -frame)
        if first is not None:
            start = first - tail
        last = reach(end - frame, frame)
        if last is not None:
            end = last + frame + tail
        start = max(start, lower)
        end = max(start, min(end, upper))
        return start, end

    def _context_start(self, start: int, end: int) -> int | None:
        cfg = self._edges
        if cfg is None or self._prev_seg is None or cfg.context_ms <= 0:
            return None
        prev_start, prev_end = self._prev_seg
        if start - prev_end > cfg.context_gap_ms * self._sample_rate // 1000:
            return None
        budget = cfg.max_decode_ms * self._sample_rate // 1000 - (end - start)
        context = min(cfg.context_ms * self._sample_rate // 1000, budget)
        lo = max(prev_start, start - context, self._buffer_base)
        return lo if lo < start else None

    def _scan_for_rescue(self) -> list[Event]:
        cfg = self._rescue
        if cfg is None and self._edges is None:
            return []
        frame = self._rescue_frame
        stop = self._total_samples
        if self._seg_start_t is not None:
            stop = min(stop, round(self._seg_start_t * self._sample_rate))
        self._energy_pos = max(self._energy_pos, self._last_seg_end, self._buffer_base)
        events: list[Event] = []
        hangover = cfg.hangover_ms * self._sample_rate // 1000 if cfg else 0
        max_len = cfg.max_ms * self._sample_rate // 1000 if cfg else 0
        while self._energy_pos + frame <= stop:
            level = self._frame_level(self._energy_pos)
            floor = level if self._floor_db is None else self._floor_db
            self._floor_db = min(floor + self._floor_rise, level)
            end = self._energy_pos + frame
            if cfg is None:
                self._energy_pos = end
                continue
            trigger = max(floor + cfg.rise_db, cfg.min_trigger_db)
            if level >= trigger:
                if self._cand_start is None:
                    self._cand_start = self._energy_pos
                self._cand_end = end
                if end - self._cand_start >= max_len:
                    events.extend(self._close_rescue_candidate())
            elif self._cand_start is not None and end - self._cand_end >= hangover:
                events.extend(self._close_rescue_candidate())
            self._energy_pos = end
        return events

    def _close_rescue_candidate(self, limit: int | None = None) -> list[Event]:
        cfg = self._rescue
        start, end = self._cand_start, self._cand_end
        self._cand_start = None
        if cfg is None or start is None:
            return []
        if end - start < cfg.min_ms * self._sample_rate // 1000:
            return []
        pad = cfg.pad_ms * self._sample_rate // 1000
        lo = max(start - pad, self._last_seg_end, self._buffer_base)
        hi = end + pad
        if limit is not None:
            hi = min(hi, limit)
        hi = min(hi, self._total_samples)
        if hi <= lo:
            return []
        start_t, end_t = lo / self._sample_rate, hi / self._sample_rate
        events = self._decode_segment(start_t, end_t, consume=False, limit=limit)
        self._last_seg_end = max(self._last_seg_end, hi)
        return events

    def _prune_before(self, t: float) -> None:
        """Drop buffered samples before absolute time ``t`` (seconds)."""
        idx = max(0, round(t * self._sample_rate))
        self._prune_to_index(idx - self._buffer_base)

    def _prune_to_index(self, buf_idx: int) -> None:
        """Drop ``_buffer[:buf_idx]`` and advance the buffer base accordingly."""
        if buf_idx <= 0:
            return
        buf_idx = min(buf_idx, len(self._buffer))
        del self._buffer[:buf_idx]
        self._buffer_base += buf_idx


# --- Config -----------------------------------------------------------------


@dataclass
class RescueConfig:
    """Decode audio the VAD skipped when its level stands clear of the channel's floor."""

    rise_db: float = 15.0
    min_trigger_db: float = -55.0
    floor_rise_db_per_frame: float = 0.01
    min_ms: int = 120
    hangover_ms: int = 300
    pad_ms: int = 250
    max_ms: int = 4000


@dataclass
class EdgeConfig:
    """Widen each segment over speech-level audio at its edges and decode it with left
    context from the segment just before it, within the warm-up decode length."""

    rise_db: float = 15.0
    min_trigger_db: float = -55.0
    reach_ms: int = 1000
    gap_ms: int = 300
    tail_ms: int = 150
    context_ms: int = 5000
    context_gap_ms: int = 500
    context_lead_ms: int = 80
    max_decode_ms: int = 20600


@dataclass
class OfflineModelConfig:
    """Paths + runtime knobs for the VAD-segmented offline transducer engine.

    Bundles the offline transducer model files (Parakeet TDT 0.6B v2 int8) with a
    nested :class:`~asr_server.vad.SileroVadConfig` for the segmentation gate, so
    the whole ``accurate`` engine is configured from one object. Defaults target
    the fallback model laid down under ``models/`` by ``scripts/download_model.sh
    --engine fallback``.
    """

    tokens: Path
    encoder: Path
    decoder: Path
    joiner: Path
    vad: SileroVadConfig
    sample_rate: int = 16000
    feature_dim: int = 80
    num_threads: int = 1
    provider: str = "cpu"
    decoding_method: str = "greedy_search"
    # NeMo TDT transducer model type for sherpa-onnx's OfflineRecognizer. # verify
    model_type: str = "nemo_transducer"
    # Emit one synthetic ``partial`` at each segment close (R4.4 permits it).
    emit_segment_partial: bool = True
    model_kind: str = MODEL_KIND_TRANSDUCER
    conv_frontend: Path | None = None
    tokenizer: Path | None = None
    encoder_data: Path | None = None
    language: str = ""
    # Qwen3-ASR decodes an utterance as one generation and the VAD does not cap
    # utterance length, so leave room for a long monologue's audio and its text.
    max_total_len: int = 4096
    max_new_tokens: int = 1024
    rescue: RescueConfig | None = field(default_factory=RescueConfig)
    edges: EdgeConfig | None = field(default_factory=EdgeConfig)
    # The transducer's sentencepiece vocabulary; set only when hotwords are
    # supported, which switches decoding to modified beam search.
    bpe_vocab: Path | None = None
    max_active_paths: int = DEFAULT_MAX_ACTIVE_PATHS
    hotwords_score: float = DEFAULT_HOTWORDS_SCORE

    @property
    def supports_hotwords(self) -> bool:
        """A transducer with its sentencepiece vocabulary can bias a session's decode."""
        return self.model_kind == MODEL_KIND_TRANSDUCER and self.bpe_vocab is not None

    @property
    def effective_decoding_method(self) -> str:
        """Modified beam search when hotwords are supported; otherwise as configured.

        Hotwords have no effect on greedy search, so a model that supports them is
        always decoded with beam search. A session that asks for no hotwords gets
        an unbiased beam search over the same model.
        """
        return "modified_beam_search" if self.supports_hotwords else self.decoding_method


def build_offline_model_config(
    *,
    model_dir: str | Path | None = None,
    sample_rate: int = 16000,
    endpointing_ms: int | None = None,
    tokens: str | Path | None = None,
    encoder: str | Path | None = None,
    decoder: str | Path | None = None,
    joiner: str | Path | None = None,
    vad_model: str | Path | None = None,
    num_threads: int | None = None,
    conv_frontend: str | Path | None = None,
    tokenizer: str | Path | None = None,
    encoder_data: str | Path | None = None,
    language: str | None = None,
    model_kind: str | None = None,
) -> OfflineModelConfig:
    """Resolve an :class:`OfflineModelConfig` from env + optional overrides (NFR5).

    Mirrors :func:`asr_server.recognizer.build_model_config` so the ``accurate``
    engine resolves its model the same way the streaming engine does — the ASR
    server and the build-time warmup share this one builder, so the snapshot is
    warmed with the exact recogniser configuration the server instantiates
    (no drift by construction).

    Per-file precedence (highest first): the explicit ``tokens`` / ``encoder`` /
    ``decoder`` / ``joiner`` / ``vad_model`` override, then the matching
    ``ASR_MODEL_*`` / ``ASR_VAD_MODEL`` env var, then ``<model_dir>/<default>``.
    ``model_dir`` falls back to ``$ASR_MODEL_DIR`` then :data:`DEFAULT_MODEL_DIR`;
    ``num_threads`` to ``$ASR_NUM_THREADS`` then ``1``. When ``endpointing_ms`` is
    given it drives the VAD's trailing-silence (``min_silence_ms``) so "they
    stopped talking" closes a segment at the wire ``Config.endpointing_ms`` (R5.2).
    """
    root = Path(model_dir) if model_dir is not None else Path(
        os.environ.get("ASR_MODEL_DIR", DEFAULT_MODEL_DIR)
    )
    kind = model_kind or os.environ.get(_MODEL_KIND_ENV, MODEL_KIND_TRANSDUCER)
    if kind not in MODEL_KINDS:
        raise ValueError(f"unknown ASR model kind {kind!r}; expected one of {MODEL_KINDS}")
    overrides = {
        "tokens": tokens,
        "encoder": encoder,
        "decoder": decoder,
        "joiner": joiner,
        "conv_frontend": conv_frontend,
        "tokenizer": tokenizer,
        "encoder_data": encoder_data,
    }

    resolved: dict[str, Path] = {}
    for key, env_key, filename in _MODEL_FILES + _QWEN3_FILES + _COHERE_FILES:
        override = overrides[key]
        if override is not None:
            resolved[key] = Path(override)
        else:
            env_value = os.environ.get(env_key)
            resolved[key] = Path(env_value) if env_value else root / filename

    if vad_model is not None:
        vad_path = Path(vad_model)
    else:
        vad_env = os.environ.get(_VAD_MODEL_ENV)
        vad_path = Path(vad_env) if vad_env else root / _VAD_MODEL_FILENAME

    if num_threads is None:
        num_threads = int(os.environ.get("ASR_NUM_THREADS", "1"))

    bpe_vocab: Path | None = None
    if kind == MODEL_KIND_TRANSDUCER and os.environ.get(_HOTWORDS_ENV, "1") != "0":
        bpe_env = os.environ.get(_BPE_VOCAB_ENV)
        candidate = Path(bpe_env) if bpe_env else root / _BPE_VOCAB_FILENAME
        # Optional: a bundle without the vocabulary decodes greedily, as it always has.
        bpe_vocab = candidate if candidate.is_file() else None
    hotwords_score = DEFAULT_HOTWORDS_SCORE
    if bpe_vocab is not None:
        try:
            hotwords_score = float(os.environ.get(_HOTWORDS_SCORE_ENV, str(DEFAULT_HOTWORDS_SCORE)))
        except ValueError:
            # A bad value must not stop the engine from starting.
            hotwords_score = DEFAULT_HOTWORDS_SCORE

    vad_config = SileroVadConfig(
        model=vad_path,
        sample_rate=sample_rate,
        num_threads=num_threads,
        provider="cpu",
    )
    if endpointing_ms is not None:
        vad_config.min_silence_ms = endpointing_ms

    return OfflineModelConfig(
        tokens=resolved["tokens"],
        encoder=resolved["encoder"],
        decoder=resolved["decoder"],
        joiner=resolved["joiner"],
        vad=vad_config,
        sample_rate=sample_rate,
        num_threads=num_threads,
        model_kind=kind,
        conv_frontend=resolved["conv_frontend"] if kind == MODEL_KIND_QWEN3_ASR else None,
        tokenizer=resolved["tokenizer"] if kind == MODEL_KIND_QWEN3_ASR else None,
        encoder_data=(
            resolved["encoder_data"] if kind == MODEL_KIND_COHERE_TRANSCRIBE else None
        ),
        language=(
            language if language is not None else os.environ.get(_MODEL_LANGUAGE_ENV, "")
        ),
        rescue=None if os.environ.get(_RESCUE_ENV, "1") == "0" else RescueConfig(),
        edges=None if os.environ.get(_EDGES_ENV, "1") == "0" else EdgeConfig(),
        bpe_vocab=bpe_vocab,
        hotwords_score=hotwords_score,
    )


# --- Real sherpa-onnx offline backend (lazily loaded) -----------------------


def _load_sherpa() -> Any:
    """Import ``sherpa_onnx`` lazily with a clear error if the wheel is absent."""
    try:
        import sherpa_onnx  # type: ignore[import-untyped]
    except ModuleNotFoundError as exc:  # pragma: no cover - env-dependent
        raise RuntimeError(
            "sherpa-onnx is not installed. Install the aarch64 wheel pinned in "
            "requirements.txt to construct a real offline recogniser."
        ) from exc
    return sherpa_onnx


def _load_numpy() -> Any:
    """Import ``numpy`` lazily; only the real backend needs it."""
    try:
        import numpy
    except ModuleNotFoundError as exc:  # pragma: no cover - env-dependent
        raise RuntimeError(
            "numpy is not installed. Install the aarch64 wheel pinned in "
            "requirements.txt to construct a real offline recogniser."
        ) from exc
    return numpy


_words_from_tokens = words_from_tokens


class _SherpaOfflineBackend(OfflineDecoderBackend):
    """Adapts a **shared** sherpa-onnx ``OfflineRecognizer`` to the decode surface.

    The ``OfflineRecognizer`` (heavy: ONNX sessions) is shared across every session
    the engine hands out; decodes funnel through it on a fresh per-utterance stream.
    A shared ``lock`` serialises ``decode_stream`` across concurrent sessions'
    worker threads so the shared recognizer is never driven in parallel (the
    documented concurrency guarantee, design Unchanged #4). A standalone backend
    (warmup / ``/run``) owns its recognizer and passes ``lock=None``.
    """

    def __init__(self, recognizer: Any, *, lock: Any = None, hotwords: str = "") -> None:
        self._rec = recognizer
        self._lock = lock if lock is not None else contextlib.nullcontext()
        # sherpa-onnx's per-stream hotword list: words separated by "/". Empty for
        # an unbiased decode.
        self._hotwords = hotwords
        # How long the last decode waited for another session's decode to finish;
        # reported on the timing line so a wait is not mistaken for a slow decode.
        self.last_lock_wait_s = 0.0

    def decode(self, sample_rate: int, samples: Sequence[float]) -> OfflineResult:
        np = _load_numpy()
        # Each utterance decodes on a fresh stream (offline transducers are
        # stateless across utterances). # verify sherpa OfflineRecognizer API.
        if self._hotwords:
            stream = self._rec.create_stream(self._hotwords)
        else:
            stream = self._rec.create_stream()
        stream.accept_waveform(sample_rate, np.asarray(samples, dtype=np.float32))
        waiting = time.perf_counter()
        with self._lock:
            self.last_lock_wait_s = time.perf_counter() - waiting
            self._rec.decode_stream(stream)
        result = stream.result
        text = str(getattr(result, "text", ""))
        tokens = list(getattr(result, "tokens", []) or [])
        timestamps = list(getattr(result, "timestamps", []) or [])
        return OfflineResult(text=text, words=_words_from_tokens(tokens, timestamps))


def _require_offline_model_files(config: OfflineModelConfig) -> None:
    """Fail closed with a clear error if any required model file is missing.

    Checks the offline transducer files AND the Silero VAD model up front (the
    ``accurate`` engine needs both), so a bad ``ASR_MODEL_*`` / ``ASR_VAD_MODEL``
    path or an unbuilt model dir surfaces as an actionable ``RuntimeError`` at
    build-time warmup / server startup rather than opaquely inside sherpa-onnx.
    """
    if config.model_kind == MODEL_KIND_QWEN3_ASR:
        required = {
            "conv_frontend": config.conv_frontend,
            "encoder": config.encoder,
            "decoder": config.decoder,
            "tokenizer": config.tokenizer,
            "vad": config.vad.model,
        }
    elif config.model_kind == MODEL_KIND_COHERE_TRANSCRIBE:
        required = {
            "tokens": config.tokens,
            "encoder": config.encoder,
            "encoder_data": config.encoder_data,
            "decoder": config.decoder,
            "vad": config.vad.model,
        }
    else:
        required = {
            "tokens": config.tokens,
            "encoder": config.encoder,
            "decoder": config.decoder,
            "joiner": config.joiner,
            "vad": config.vad.model,
        }
    missing = [
        f"{name} ({path})"
        for name, path in required.items()
        if path is None or not Path(path).exists()
    ]
    if missing:
        raise RuntimeError(
            "ASR model files are missing: "
            + ", ".join(missing)
            + ". Bake the offline (accurate) model + Silero VAD into the image "
            "(scripts/download_model.sh --engine fallback) or set the "
            "ASR_MODEL_* / ASR_VAD_MODEL paths to the model files."
        )


def _build_offline_recognizer(config: OfflineModelConfig) -> Any:
    """Construct the heavy sherpa-onnx ``OfflineRecognizer`` (ONNX sessions) once.

    Fails closed with a ``RuntimeError`` if ``sherpa_onnx`` is unavailable *or* any
    required model file is missing. Shared by :func:`create_sherpa_offline_backend`
    (standalone) and :func:`create_sherpa_offline_engine` (the shared engine).
    """
    sherpa = _load_sherpa()
    _require_offline_model_files(config)
    if config.model_kind == MODEL_KIND_QWEN3_ASR:
        return sherpa.OfflineRecognizer.from_qwen3_asr(
            conv_frontend=str(config.conv_frontend),
            encoder=str(config.encoder),
            decoder=str(config.decoder),
            tokenizer=str(config.tokenizer),
            num_threads=config.num_threads,
            sample_rate=config.sample_rate,
            provider=config.provider,
            max_total_len=config.max_total_len,
            max_new_tokens=config.max_new_tokens,
        )
    if config.model_kind == MODEL_KIND_COHERE_TRANSCRIBE:
        return sherpa.OfflineRecognizer.from_cohere_transcribe(
            encoder=str(config.encoder),
            decoder=str(config.decoder),
            tokens=str(config.tokens),
            num_threads=config.num_threads,
            language=config.language,
            decoding_method=config.decoding_method,
            provider=config.provider,
        )
    hotword_options: dict[str, Any] = {}
    if config.supports_hotwords:
        # No hotwords file: the recognizer is unbiased unless a session passes its
        # own words to create_stream, so only that session's decode is biased.
        hotword_options = {
            "max_active_paths": config.max_active_paths,
            "modeling_unit": "bpe",
            "bpe_vocab": str(config.bpe_vocab),
            "hotwords_score": config.hotwords_score,
        }
    return sherpa.OfflineRecognizer.from_transducer(
        tokens=str(config.tokens),
        encoder=str(config.encoder),
        decoder=str(config.decoder),
        joiner=str(config.joiner),
        num_threads=config.num_threads,
        sample_rate=config.sample_rate,
        feature_dim=config.feature_dim,
        decoding_method=config.effective_decoding_method,
        model_type=config.model_type,
        provider=config.provider,
        **hotword_options,
    )


def create_sherpa_offline_backend(config: OfflineModelConfig) -> OfflineDecoderBackend:
    """Construct a real sherpa-onnx offline transducer backend from on-disk files.

    Standalone single-session path (warmup / lifecycle ``/run``): owns its
    recognizer, no sharing, no lock. Fails closed with a ``RuntimeError`` if
    ``sherpa_onnx`` is unavailable *or* any required model file is missing.
    """
    return _SherpaOfflineBackend(_build_offline_recognizer(config))


class SherpaOfflineEngine(RecognizerEngine):
    """Shared ``accurate`` engine: one offline transducer + Silero VAD, reused.

    Built ONCE (eagerly, at server startup) via :func:`create_sherpa_offline_engine`
    so the resident warmed model is reused, never re-allocated per connection.
    Each :meth:`new_session` mints a fresh :class:`SherpaOfflineRecognizer` with its
    own :class:`~asr_server.vad.VadGate` (independent recurrent state over the shared
    Silero session) and its own PCM buffer/segment counters, so transcripts stay
    independent; decodes funnel through the shared recognizer under a lock. The
    negotiated per-session ``endpointing_ms`` is applied to that per-session gate
    (``min_silence_ms``) — no shared-engine rebuild; ``sample_rate`` is baked into
    the shared graph and validated (rejected on mismatch, design "Per-session config").
    """

    def __init__(
        self,
        offline_recognizer: Any,
        vad_session: Any,
        config: OfflineModelConfig,
    ) -> None:
        self._offline_recognizer = offline_recognizer
        self._vad_session = vad_session
        self._config = config
        # Serialises the shared offline recognizer's ``decode_stream`` across
        # concurrent sessions' worker threads (see :class:`_SherpaOfflineBackend`).
        self._lock: Any = threading.Lock()
        # Match ``SherpaOfflineRecognizer.from_model``'s idle-history sizing so a
        # per-session recogniser buffers enough to cover the padded VAD onset.
        self._max_idle_ms = (
            config.vad.min_speech_ms + config.vad.speech_pad_ms
        ) * 2 + 1000

    def new_session(self, config: SessionConfig | None = None) -> Recognizer:
        # ``sample_rate`` is baked into the shared offline ONNX graph AND the shared
        # Silero VAD session; it cannot vary per session against a shared engine, so
        # reject an incompatible negotiation rather than decoding at the wrong rate
        # (design "Per-session config" §). ``endpointing_ms`` DOES vary per session:
        # it lives only in the per-session ``VadGate`` (min_silence_ms), so apply the
        # negotiated value here — no shared-engine rebuild, no ONNX reallocation.
        min_silence_ms = self._config.vad.min_silence_ms
        if config is not None:
            if config.sample_rate != self._config.sample_rate:
                raise SessionConfigError(
                    f"accurate engine is built for sample_rate="
                    f"{self._config.sample_rate}; cannot decode a session negotiated "
                    f"at sample_rate={config.sample_rate} against the shared engine"
                )
            if config.endpointing_ms is not None:
                min_silence_ms = config.endpointing_ms

        vad_backend = make_silero_backend(
            self._vad_session, sample_rate=self._config.vad.sample_rate
        )
        vad_gate = VadGate(
            vad_backend,
            sample_rate=self._config.vad.sample_rate,
            frame_ms=self._config.vad.frame_ms,
            threshold=self._config.vad.threshold,
            neg_threshold=self._config.vad.neg_threshold,
            min_silence_ms=min_silence_ms,
            min_speech_ms=self._config.vad.min_speech_ms,
            speech_pad_ms=self._config.vad.speech_pad_ms,
            max_speech_ms=self._config.vad.max_speech_ms,
            long_speech_ms=self._config.vad.long_speech_ms,
            long_speech_silence_ms=self._config.vad.long_speech_silence_ms,
        )
        hotwords = ""
        if config is not None and config.hotwords and self.supports_hotwords:
            hotwords = "/".join(config.hotwords)
        backend = _SherpaOfflineBackend(
            self._offline_recognizer, lock=self._lock, hotwords=hotwords
        )
        return SherpaOfflineRecognizer(
            vad_gate,
            backend,
            sample_rate=self._config.sample_rate,
            emit_segment_partial=self._config.emit_segment_partial,
            max_idle_ms=self._max_idle_ms,
            rescue=self._config.rescue,
            edges=self._config.edges,
        )

    @property
    def supports_hotwords(self) -> bool:
        return self._config.supports_hotwords

    def warm_up(self, pcm: bytes) -> int:
        """Decode ``pcm`` as one utterance on the shared model, without the VAD.

        A session decodes only what its VAD gate accepts as speech, so warm-up
        audio that the gate rejects would never reach the model. This hands the
        whole clip to the offline decoder as one segment, the way the gate hands
        over its longest utterance.
        """
        samples = _pcm16_to_float32(pcm)
        if not samples:
            return 0
        backend = _SherpaOfflineBackend(self._offline_recognizer, lock=self._lock)
        clock = DecodeClock()
        backend.decode(self._config.sample_rate, samples)
        log_decode_timing(
            "offline",
            clock,
            audio_seconds=len(samples) / self._config.sample_rate,
            first_in_session=True,
            warm_up=True,
            lock_wait_seconds=backend.last_lock_wait_s,
        )
        return 1


def create_sherpa_offline_engine(config: OfflineModelConfig) -> SherpaOfflineEngine:
    """Construct the shared ``accurate`` engine — the heavy model, built ONCE.

    Called eagerly at server startup so the resident warmed transducer + VAD are
    reused across all sessions, never re-allocated per connection. Fails closed
    with a ``RuntimeError`` (missing wheel / model files) so startup fails loudly
    rather than a session dying silently mid-connection.
    """
    offline_recognizer = _build_offline_recognizer(config)
    vad_session = create_silero_session(config.vad)
    return SherpaOfflineEngine(offline_recognizer, vad_session, config)
