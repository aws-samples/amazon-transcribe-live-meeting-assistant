# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the VAD-segmented offline recognizer.

The ``accurate`` engine is an **offline** transducer run **VAD-segmented** so it
emits **one ``final`` per utterance** (R4.4), plus — because R4.4 permits it — a
single synthetic ``partial`` at each segment close. Because the runtime fails closed
(no model weights, no ``sherpa_onnx`` / ``onnxruntime`` / ``numpy`` wheels), these
tests drive :class:`SherpaOfflineRecognizer` through a real
:class:`~asr_server.vad.VadGate` backed by a scripted VAD backend (reused from the
VAD tests) plus a scripted :class:`OfflineDecoderBackend` — no weights needed, the
interface is identical to the real sherpa-onnx offline recogniser.
"""

from __future__ import annotations

import struct
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from asr_server import offline_recognizer
from asr_server.offline_recognizer import (
    EdgeConfig,
    OfflineDecoderBackend,
    OfflineModelConfig,
    OfflineResult,
    RescueConfig,
    SherpaOfflineEngine,
    SherpaOfflineRecognizer,
    _require_offline_model_files,
    build_offline_model_config,
    create_sherpa_offline_backend,
)
from asr_server.recognizer import (
    Event,
    Recognizer,
    SessionConfig,
    SessionConfigError,
    WordTiming,
)
from asr_server.vad import SileroVadConfig, VadGate

# Reuse the scripted fake VAD backend the VAD tests exercise.
from tests.test_vad import ScriptedVadBackend

SAMPLE_RATE = 16000
FRAME_MS = 32
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 512 samples / 1024 bytes


# --- Scripted fake offline backend ------------------------------------------


class ScriptedOfflineBackend(OfflineDecoderBackend):
    """A fake :class:`OfflineDecoderBackend` returning pre-scripted decodes.

    ``results`` is consumed one :class:`OfflineResult` per :meth:`decode` call.
    Once exhausted an empty result sticks. Records every call's sample payload so
    a test can assert the exact samples a VAD segment handed to the decoder.
    """

    def __init__(self, results: Sequence[OfflineResult]) -> None:
        self._results = list(results)
        self._idx = -1
        self.calls: list[list[float]] = []
        self.sample_rates: list[int] = []

    def decode(self, sample_rate: int, samples: Sequence[float]) -> OfflineResult:
        self.calls.append(list(samples))
        self.sample_rates.append(sample_rate)
        self._idx += 1
        if self._idx < len(self._results):
            return self._results[self._idx]
        return OfflineResult(text="")


def _protocol_conformance_check() -> OfflineDecoderBackend:
    return ScriptedOfflineBackend([])


# --- Helpers ----------------------------------------------------------------


def _frames(pcm_frames: int, fill: int = 1234) -> bytes:
    """A whole number of frames of constant PCM (fill lets a test tag segments)."""
    n = FRAME_SAMPLES * pcm_frames
    return struct.pack("<" + "h" * n, *([fill] * n))


def _gate(probs: Sequence[float], **kwargs: object) -> VadGate:
    """A real VadGate driven by a scripted backend (32 ms frames)."""
    return VadGate(
        ScriptedVadBackend(probs),
        sample_rate=SAMPLE_RATE,
        frame_ms=FRAME_MS,
        **kwargs,  # type: ignore[arg-type]
    )


def always_speech_gate() -> VadGate:
    """A gate that reports speech every frame (segments close only on flush).

    ``min_speech_ms=0`` confirms the segment on the first frame so even a short
    synthetic warmup tone produces one segment to decode.
    """
    return _gate([0.9], min_speech_ms=0, min_silence_ms=0, speech_pad_ms=0)


def _clean_gate(probs: Sequence[float]) -> VadGate:
    """A gate with zeroed rules/padding so segment spans map to exact frames."""
    return _gate(probs, min_speech_ms=0, min_silence_ms=0, speech_pad_ms=0)


# --- Interface --------------------------------------------------------------


def test_is_recognizer_subclass() -> None:
    assert issubclass(SherpaOfflineRecognizer, Recognizer)


def test_scripted_offline_backend_satisfies_interface() -> None:
    backend = _protocol_conformance_check()
    assert isinstance(backend, OfflineDecoderBackend)


def test_invalid_sample_rate_rejected() -> None:
    with pytest.raises(ValueError, match="sample_rate"):
        SherpaOfflineRecognizer(always_speech_gate(), ScriptedOfflineBackend([]), sample_rate=0)


# --- Core: final-per-utterance (R4.4) ---------------------------------------


def test_final_per_utterance_with_synthetic_partial() -> None:
    """Core acceptance: two VAD segments → two finals, each preceded by a partial.

    speech/silence/speech/silence over four 32 ms frames closes two utterances;
    each is decoded offline and emitted as a monotonic ``final`` (R4.4), with the
    permitted single synthetic ``partial`` at segment close carrying the same text.
    """
    gate = _clean_gate([0.9, 0.0, 0.9, 0.0])
    backend = ScriptedOfflineBackend(
        [OfflineResult(text="first utterance"), OfflineResult(text="second utterance")]
    )
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    events: list[Event] = []
    for i in range(4):
        events.extend(rec.accept_pcm(_frames(1, fill=100 + i)))

    assert [(e.kind, e.segment, e.text) for e in events] == [
        ("partial", 0, "first utterance"),
        ("final", 0, "first utterance"),
        ("partial", 1, "second utterance"),
        ("final", 1, "second utterance"),
    ]
    # The synthetic partial closes with its segment, so it carries the segment's end.
    assert [e.end for e in events if e.kind == "partial"] == [
        e.end for e in events if e.kind == "final"
    ]
    # Two utterances decoded offline, each exactly one 512-sample frame.
    assert len(backend.calls) == 2
    assert all(len(c) == FRAME_SAMPLES for c in backend.calls)
    assert backend.sample_rates == [SAMPLE_RATE, SAMPLE_RATE]


def test_final_start_end_span_the_segment() -> None:
    """The ``final`` start/end match the VAD segment span (real audio, end > start)."""
    gate = _clean_gate([0.9, 0.0])
    backend = ScriptedOfflineBackend([OfflineResult(text="hello")])
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    events: list[Event] = []
    for _ in range(2):
        events.extend(rec.accept_pcm(_frames(1)))

    final = next(e for e in events if e.kind == "final")
    frame_s = FRAME_MS / 1000.0
    assert final.start is not None and final.end is not None
    assert final.start == pytest.approx(0.0, abs=1e-6)
    assert final.end == pytest.approx(frame_s, abs=1e-6)  # closes at the 2nd frame's start
    assert final.end > final.start


def test_close_utterances_report_the_audio_each_decode_was_given() -> None:
    """With the offline VAD's 300 ms pad, a row spans exactly the samples decoded for it.

    The second utterance starts 128 ms after the first closes, well inside the pad,
    so its row must start where the first ended (the audio it was given), and its
    segment-relative word times must be offset from there.
    """
    probs = [0.9] * 10 + [0.0] * 4 + [0.9] * 10 + [0.0] * 4
    gate = _gate(probs, min_speech_ms=100, min_silence_ms=100, speech_pad_ms=300)
    backend = ScriptedOfflineBackend(
        [
            OfflineResult(text="a", words=[WordTiming(w="a", s=0.0, e=0.1)]),
            OfflineResult(text="b", words=[WordTiming(w="b", s=0.0, e=0.1)]),
        ]
    )
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    events: list[Event] = []
    for _ in range(len(probs)):
        events.extend(rec.accept_pcm(_frames(1)))

    finals = [e for e in events if e.kind == "final"]
    assert len(finals) == 2
    assert finals[1].start == pytest.approx(finals[0].end, abs=1e-6)
    for final, samples in zip(finals, backend.calls, strict=True):
        assert final.end - final.start == pytest.approx(len(samples) / SAMPLE_RATE, abs=1e-6)
        assert final.words is not None
        assert final.words[0].s == pytest.approx(final.start, abs=1e-6)


def test_emit_segment_partial_false_suppresses_partial() -> None:
    """With ``emit_segment_partial=False`` only the ``final`` is emitted (still R4.4)."""
    gate = _clean_gate([0.9, 0.0])
    backend = ScriptedOfflineBackend([OfflineResult(text="only final")])
    rec = SherpaOfflineRecognizer(
        gate, backend, sample_rate=SAMPLE_RATE, emit_segment_partial=False
    )

    events: list[Event] = []
    for _ in range(2):
        events.extend(rec.accept_pcm(_frames(1)))

    assert [e.kind for e in events] == ["final"]
    assert events[0].text == "only final"


def test_silence_produces_no_events() -> None:
    """Silence yields no VAD segment, so neither partial nor final (R5.1)."""
    gate = _clean_gate([0.0, 0.0, 0.0])
    backend = ScriptedOfflineBackend([OfflineResult(text="should-not-decode")])
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    events: list[Event] = []
    for _ in range(3):
        events.extend(rec.accept_pcm(_frames(1)))
    assert events == []
    assert backend.calls == []  # decoder never invoked on silence


def test_flush_finalizes_open_segment() -> None:
    """Speech still open at end-of-audio is decoded on flush (utterance not dropped)."""
    gate = always_speech_gate()
    backend = ScriptedOfflineBackend([OfflineResult(text="trailing words")])
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    n_frames = 3
    accept_events: list[Event] = []
    for _ in range(n_frames):
        accept_events.extend(rec.accept_pcm(_frames(1)))
    assert accept_events == []  # segment still open, nothing decoded yet

    flush_events = rec.flush()
    finals = [e for e in flush_events if e.kind == "final"]
    assert len(finals) == 1
    assert finals[0].text == "trailing words"
    assert finals[0].segment == 0
    # Flush closes at the last processed sample: end == total audio consumed.
    assert finals[0].end == pytest.approx(n_frames * FRAME_MS / 1000.0, abs=1e-6)
    assert len(backend.calls) == 1
    assert len(backend.calls[0]) == n_frames * FRAME_SAMPLES


def test_empty_decode_is_suppressed_and_consumes_no_segment() -> None:
    """A segment the decoder returns empty for emits nothing and skips no segment.

    Mirrors the streaming path's empty-final suppression: a non-speech blip that
    tripped the VAD but decodes to "" must not emit an empty final nor burn a
    segment number, so the next real utterance is segment 0.
    """
    gate = _clean_gate([0.9, 0.0, 0.9, 0.0])
    backend = ScriptedOfflineBackend(
        [OfflineResult(text="   "), OfflineResult(text="real words")]
    )
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    events: list[Event] = []
    for _ in range(4):
        events.extend(rec.accept_pcm(_frames(1)))

    # First (empty) segment produced nothing; the real one is segment 0.
    assert [(e.kind, e.segment, e.text) for e in events] == [
        ("partial", 0, "real words"),
        ("final", 0, "real words"),
    ]
    assert len(backend.calls) == 2  # decoder was still called for both segments


def test_correct_samples_handed_to_decoder() -> None:
    """The decoder receives exactly the segment's own samples, not the whole buffer."""
    gate = _clean_gate([0.9, 0.0, 0.9, 0.0])
    backend = ScriptedOfflineBackend(
        [OfflineResult(text="a"), OfflineResult(text="b")]
    )
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    # Distinct fill per frame so the extracted segment samples are identifiable.
    fills = [111, 0, 333, 0]
    for i in range(4):
        rec.accept_pcm(_frames(1, fill=fills[i]))

    assert len(backend.calls) == 2
    # Segment 1 = frame 0 (fill 111); segment 2 = frame 2 (fill 333).
    assert backend.calls[0][0] == pytest.approx(111 / 32768.0, abs=1e-6)
    assert backend.calls[1][0] == pytest.approx(333 / 32768.0, abs=1e-6)
    assert all(len(c) == FRAME_SAMPLES for c in backend.calls)


def test_word_timings_offset_to_absolute_timeline() -> None:
    """Segment-relative word timings are offset onto the absolute session timeline."""
    # Segment 2 begins at t = 2 frames; its (0-based) word times must be shifted.
    gate = _clean_gate([0.9, 0.0, 0.9, 0.0])
    seg2_words = [WordTiming(w="hello", s=0.0, e=0.01), WordTiming(w="world", s=0.01, e=0.02)]
    backend = ScriptedOfflineBackend(
        [OfflineResult(text="first"), OfflineResult(text="hello world", words=seg2_words)]
    )
    rec = SherpaOfflineRecognizer(gate, backend, sample_rate=SAMPLE_RATE)

    events: list[Event] = []
    for _ in range(4):
        events.extend(rec.accept_pcm(_frames(1)))

    seg2_final = [e for e in events if e.kind == "final" and e.segment == 1][0]
    seg_start = 2 * FRAME_MS / 1000.0  # 0.064
    assert seg2_final.words is not None
    assert seg2_final.words[0] == WordTiming(w="hello", s=seg_start, e=seg_start + 0.01)
    assert seg2_final.words[1] == WordTiming(w="world", s=seg_start + 0.01, e=seg_start + 0.02)


# --- PCM handling -----------------------------------------------------------


def test_odd_length_pcm_rejected() -> None:
    rec = SherpaOfflineRecognizer(always_speech_gate(), ScriptedOfflineBackend([]))
    with pytest.raises(ValueError, match="even"):
        rec.accept_pcm(b"\x00\x00\x00")


def test_empty_pcm_chunk_is_noop() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="x")])
    rec = SherpaOfflineRecognizer(always_speech_gate(), backend)
    assert rec.accept_pcm(b"") == []
    assert backend.calls == []


# --- Config resolution (NFR5) -----------------------------------------------


def _clear_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ASR_MODEL_DIR",
        "ASR_MODEL_TOKENS",
        "ASR_MODEL_ENCODER",
        "ASR_MODEL_DECODER",
        "ASR_MODEL_JOINER",
        "ASR_MODEL_KIND",
        "ASR_MODEL_CONV_FRONTEND",
        "ASR_MODEL_TOKENIZER",
        "ASR_VAD_MODEL",
        "ASR_VAD_RESCUE",
        "ASR_VAD_EDGES",
        "ASR_NUM_THREADS",
    ):
        monkeypatch.delenv(var, raising=False)


def test_build_offline_config_derives_files_from_model_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    cfg = build_offline_model_config(model_dir="/opt/models", num_threads=2)
    assert cfg.tokens == Path("/opt/models/tokens.txt")
    assert cfg.encoder == Path("/opt/models/encoder.onnx")
    assert cfg.decoder == Path("/opt/models/decoder.onnx")
    assert cfg.joiner == Path("/opt/models/joiner.onnx")
    assert cfg.vad.model == Path("/opt/models/silero_vad.onnx")
    assert cfg.num_threads == 2
    assert cfg.vad.num_threads == 2


def test_build_offline_config_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setenv("ASR_MODEL_ENCODER", "/custom/enc.int8.onnx")
    monkeypatch.setenv("ASR_VAD_MODEL", "/custom/vad.onnx")
    cfg = build_offline_model_config(model_dir="/opt/models")
    assert cfg.encoder == Path("/custom/enc.int8.onnx")
    assert cfg.vad.model == Path("/custom/vad.onnx")
    # Non-overridden files still derive from the model dir.
    assert cfg.tokens == Path("/opt/models/tokens.txt")


def test_build_offline_config_cli_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setenv("ASR_VAD_MODEL", "/from/env.onnx")
    cfg = build_offline_model_config(model_dir="/opt/models", vad_model="/from/cli.onnx")
    assert cfg.vad.model == Path("/from/cli.onnx")


def test_build_offline_config_num_threads_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    assert build_offline_model_config(model_dir="/opt/models").num_threads == 1
    monkeypatch.setenv("ASR_NUM_THREADS", "4")
    assert build_offline_model_config(model_dir="/opt/models").num_threads == 4


def test_build_offline_config_keeps_short_utterances(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_model_env(monkeypatch)
    vad = build_offline_model_config(model_dir="/opt/models").vad
    assert vad.threshold == 0.35
    assert vad.min_speech_ms == 100


def test_build_offline_config_endpointing_maps_to_vad_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``endpointing_ms`` drives the VAD trailing-silence (how a pause closes a segment)."""
    _clear_model_env(monkeypatch)
    cfg = build_offline_model_config(model_dir="/opt/models", endpointing_ms=800)
    assert cfg.vad.min_silence_ms == 800


# --- Shared engine / per-session negotiated config --------------------------


def _offline_engine(
    *, sample_rate: int = SAMPLE_RATE, min_silence_ms: int = 100
) -> SherpaOfflineEngine:
    """A ``SherpaOfflineEngine`` over stand-in model/VAD objects (no weights).

    ``new_session`` builds a per-session ``VadGate`` (pure Python, backed by a
    numpy-only Silero wrapper) and a decode backend over the shared objects, but
    never invokes the ONNX graph, so plain ``object()`` stand-ins suffice to
    exercise the config-threading behaviour.
    """
    cfg = OfflineModelConfig(
        tokens=Path("tokens.txt"),
        encoder=Path("encoder.onnx"),
        decoder=Path("decoder.onnx"),
        joiner=Path("joiner.onnx"),
        vad=SileroVadConfig(model=Path("silero_vad.onnx"), min_silence_ms=min_silence_ms),
        sample_rate=sample_rate,
    )
    return SherpaOfflineEngine(object(), object(), cfg)


def test_offline_new_session_applies_negotiated_endpointing_to_vad() -> None:
    """The negotiated ``endpointing_ms`` reaches this session's VAD gate.

    For the offline engine, endpointing lives only in the per-session ``VadGate``
    (``min_silence_ms``), so it CAN vary per session against the shared engine.
    Thread a :class:`SessionConfig` with a distinct ``endpointing_ms`` and assert
    the per-session gate uses it — not the engine's build-time default.

    Teeth: under the pre-fix wiring ``new_session`` took no config, so every gate
    used the startup default (100 ms here); this assertion fails there (600 != 100)
    and passes with the fix.
    """
    engine = _offline_engine(min_silence_ms=100)
    rec = engine.new_session(SessionConfig(sample_rate=SAMPLE_RATE, endpointing_ms=600))
    assert isinstance(rec, SherpaOfflineRecognizer)
    # The per-session gate's trailing-silence reflects the negotiated 600 ms.
    assert rec._vad._min_silence_s == pytest.approx(0.6)


def test_offline_new_session_defaults_to_engine_endpointing_when_unset() -> None:
    """``endpointing_ms=None`` leaves the engine's build-time VAD silence in place."""
    engine = _offline_engine(min_silence_ms=250)
    rec = engine.new_session(SessionConfig(sample_rate=SAMPLE_RATE, endpointing_ms=None))
    assert isinstance(rec, SherpaOfflineRecognizer)
    assert rec._vad._min_silence_s == pytest.approx(0.25)
    # No config at all behaves the same (standalone / test use).
    rec2 = engine.new_session()
    assert isinstance(rec2, SherpaOfflineRecognizer)
    assert rec2._vad._min_silence_s == pytest.approx(0.25)


def test_offline_new_session_rejects_incompatible_sample_rate() -> None:
    """A sample_rate the shared graph/VAD can't honour is rejected, not ignored.

    ``sample_rate`` is baked into the shared offline ONNX graph and the shared
    Silero session, so it cannot vary per session; the engine must raise
    :class:`SessionConfigError` (→ fatal BAD_CONFIG) rather than segment/decode at
    the wrong rate.
    """
    engine = _offline_engine(sample_rate=SAMPLE_RATE)
    with pytest.raises(SessionConfigError, match="sample_rate"):
        engine.new_session(SessionConfig(sample_rate=8000))


# --- Fail-closed / lazy-import contract -------------------------------------


def test_require_offline_model_files_fails_when_missing(tmp_path: Path) -> None:
    """Missing transducer/VAD files fail with a clear, file-naming error."""
    cfg = OfflineModelConfig(
        tokens=tmp_path / "tokens.txt",
        encoder=tmp_path / "encoder.onnx",
        decoder=tmp_path / "decoder.onnx",
        joiner=tmp_path / "joiner.onnx",
        vad=SileroVadConfig(model=tmp_path / "silero_vad.onnx"),
    )
    with pytest.raises(RuntimeError, match="ASR model files are missing") as exc:
        _require_offline_model_files(cfg)
    # The Silero VAD model is checked alongside the transducer files.
    assert "vad" in str(exc.value)


def test_require_offline_model_files_passes_when_all_present(tmp_path: Path) -> None:
    for name in ("tokens.txt", "encoder.onnx", "decoder.onnx", "joiner.onnx", "silero_vad.onnx"):
        (tmp_path / name).write_bytes(b"stub")
    cfg = OfflineModelConfig(
        tokens=tmp_path / "tokens.txt",
        encoder=tmp_path / "encoder.onnx",
        decoder=tmp_path / "decoder.onnx",
        joiner=tmp_path / "joiner.onnx",
        vad=SileroVadConfig(model=tmp_path / "silero_vad.onnx"),
    )
    _require_offline_model_files(cfg)  # must not raise


def test_create_offline_backend_fails_closed_without_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the sherpa-onnx wheel, constructing a real backend fails cleanly.

    Stubs ``_load_sherpa`` to simulate the missing wheel so the fail-closed path
    ACTUALLY runs even when ``sherpa_onnx`` is installed (previously it skipped,
    leaving the offline engine's fail-closed contract unverified).
    """
    import asr_server.offline_recognizer as offline_mod

    def _missing_wheel() -> None:
        raise RuntimeError(
            "sherpa-onnx is not installed. Install the aarch64 wheel pinned in "
            "requirements.txt to construct a real offline recogniser."
        )

    monkeypatch.setattr(offline_mod, "_load_sherpa", _missing_wheel)
    cfg = OfflineModelConfig(
        tokens=tmp_path / "tokens.txt",
        encoder=tmp_path / "encoder.onnx",
        decoder=tmp_path / "decoder.onnx",
        joiner=tmp_path / "joiner.onnx",
        vad=SileroVadConfig(model=tmp_path / "silero_vad.onnx"),
    )
    with pytest.raises(RuntimeError, match="sherpa-onnx is not installed"):
        create_sherpa_offline_backend(cfg)


def test_module_import_is_dependency_free() -> None:
    """Importing the module must not require ``sherpa_onnx``, ``onnxruntime`` or ``numpy``.

    Proves the *import* itself is inert (lazy backend loading), so the module can
    be imported inside the MicroVM/tooling before the ARM inference wheels exist.
    """
    code = (
        "import sys; "
        "sys.modules['sherpa_onnx'] = None; "
        "sys.modules['onnxruntime'] = None; "
        "sys.modules['numpy'] = None; "
        "import asr_server.offline_recognizer as o; "
        "assert hasattr(o, 'SherpaOfflineRecognizer'); "
        "print('OK')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


def test_build_offline_config_for_qwen3_asr_resolves_its_own_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setenv("ASR_MODEL_KIND", "qwen3_asr")
    config = build_offline_model_config(model_dir=tmp_path)
    assert config.model_kind == "qwen3_asr"
    assert config.conv_frontend == tmp_path / "conv_frontend.onnx"
    assert config.tokenizer == tmp_path / "tokenizer"


def test_a_transducer_config_carries_no_qwen3_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    config = build_offline_model_config(model_dir=tmp_path)
    assert config.model_kind == "transducer"
    assert config.conv_frontend is None and config.tokenizer is None


def test_an_unknown_model_kind_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_model_env(monkeypatch)
    with pytest.raises(ValueError, match="whisper"):
        build_offline_model_config(model_dir=tmp_path, model_kind="whisper")


def test_qwen3_asr_requires_its_frontend_and_tokenizer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    for name in ("encoder.onnx", "decoder.onnx", "silero_vad.onnx"):
        (tmp_path / name).write_bytes(b"x")
    config = build_offline_model_config(model_dir=tmp_path, model_kind="qwen3_asr")
    with pytest.raises(RuntimeError, match="conv_frontend") as excinfo:
        _require_offline_model_files(config)
    assert "tokenizer" in str(excinfo.value)
    assert "joiner" not in str(excinfo.value)


def test_qwen3_asr_is_built_through_its_own_constructor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    for name in ("conv_frontend.onnx", "encoder.onnx", "decoder.onnx", "silero_vad.onnx"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "tokenizer").mkdir()
    calls: dict[str, object] = {}

    class _Recognizer:
        @staticmethod
        def from_qwen3_asr(**kwargs: object) -> str:
            calls.update(kwargs)
            return "qwen"

        @staticmethod
        def from_transducer(**kwargs: object) -> str:
            raise AssertionError("transducer constructor used for a Qwen3-ASR model")

    fake_sherpa = type("Sherpa", (), {"OfflineRecognizer": _Recognizer})
    monkeypatch.setattr(offline_recognizer, "_load_sherpa", lambda: fake_sherpa)
    config = build_offline_model_config(model_dir=tmp_path, model_kind="qwen3_asr", num_threads=2)
    assert offline_recognizer._build_offline_recognizer(config) == "qwen"
    assert str(calls["tokenizer"]).endswith("tokenizer")
    assert str(calls["conv_frontend"]).endswith("conv_frontend.onnx")
    assert calls["num_threads"] == 2 and calls["max_new_tokens"] == 1024


def test_offline_session_gate_caps_an_utterance_at_twenty_seconds() -> None:
    engine = _offline_engine(min_silence_ms=1200)
    rec = engine.new_session(SessionConfig(sample_rate=SAMPLE_RATE, endpointing_ms=1200))
    assert isinstance(rec, SherpaOfflineRecognizer)
    assert rec._vad._max_speech_s == pytest.approx(20.0)
    assert rec._vad._long_speech_s == pytest.approx(10.0)
    assert rec._vad._long_speech_silence_s == pytest.approx(0.3)


def test_build_offline_config_for_cohere_transcribe_resolves_its_data_file_and_language(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    monkeypatch.setenv("ASR_MODEL_KIND", "cohere_transcribe")
    monkeypatch.setenv("ASR_MODEL_LANGUAGE", "en")
    config = build_offline_model_config(model_dir=tmp_path)
    assert config.model_kind == "cohere_transcribe"
    assert config.encoder_data == tmp_path / "encoder.int8.onnx.data"
    assert config.language == "en"
    assert config.conv_frontend is None and config.tokenizer is None


def test_cohere_transcribe_requires_its_encoder_data_and_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    for name in ("encoder.onnx", "decoder.onnx", "silero_vad.onnx"):
        (tmp_path / name).write_bytes(b"x")
    config = build_offline_model_config(model_dir=tmp_path, model_kind="cohere_transcribe")
    with pytest.raises(RuntimeError, match="encoder_data") as excinfo:
        _require_offline_model_files(config)
    assert "tokens" in str(excinfo.value)
    assert "joiner" not in str(excinfo.value)


def test_cohere_transcribe_is_built_through_its_own_constructor_with_its_language(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_model_env(monkeypatch)
    for name in (
        "encoder.onnx",
        "encoder.int8.onnx.data",
        "decoder.onnx",
        "tokens.txt",
        "silero_vad.onnx",
    ):
        (tmp_path / name).write_bytes(b"x")
    calls: dict[str, object] = {}

    class _Recognizer:
        @staticmethod
        def from_cohere_transcribe(**kwargs: object) -> str:
            calls.update(kwargs)
            return "cohere"

        @staticmethod
        def from_transducer(**kwargs: object) -> str:
            raise AssertionError("transducer constructor used for a Cohere Transcribe model")

    fake_sherpa = type("Sherpa", (), {"OfflineRecognizer": _Recognizer})
    monkeypatch.setattr(offline_recognizer, "_load_sherpa", lambda: fake_sherpa)
    config = build_offline_model_config(
        model_dir=tmp_path, model_kind="cohere_transcribe", language="de", num_threads=2
    )
    assert offline_recognizer._build_offline_recognizer(config) == "cohere"
    assert calls["language"] == "de"
    assert calls["tokens"] == str(tmp_path / "tokens.txt")
    assert "joiner" not in calls


def _rescue_rec(
    backend: ScriptedOfflineBackend, rescue: RescueConfig | None = None
) -> SherpaOfflineRecognizer:
    return SherpaOfflineRecognizer(
        _clean_gate([0.0]),
        backend,
        sample_rate=SAMPLE_RATE,
        emit_segment_partial=False,
        rescue=rescue if rescue is not None else RescueConfig(),
    )


def _feed(rec: SherpaOfflineRecognizer, *chunks: tuple[int, int]) -> list[Event]:
    events: list[Event] = []
    for frames, fill in chunks:
        for _ in range(frames):
            events.extend(rec.accept_pcm(_frames(1, fill=fill)))
    return events


def test_rescue_decodes_speech_level_audio_the_vad_did_not_open() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="okay")])
    rec = _rescue_rec(backend)

    events = _feed(rec, (10, 0), (8, 3000), (15, 0))

    finals = [e for e in events if e.kind == "final"]
    assert [e.text for e in finals] == ["okay"]
    assert len(backend.calls) == 1
    assert finals[0].start <= 10 * FRAME_MS / 1000.0
    assert finals[0].end >= 18 * FRAME_MS / 1000.0


def test_rescue_ignores_a_burst_shorter_than_its_minimum() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="click")])
    rec = _rescue_rec(backend)

    events = _feed(rec, (10, 0), (2, 3000), (15, 0))

    assert events == []
    assert backend.calls == []


def test_rescue_ignores_steady_noise_at_the_channel_floor() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="noise")])
    rec = _rescue_rec(backend)

    events = _feed(rec, (200, 300))

    assert events == []
    assert backend.calls == []


def test_rescue_is_off_without_a_rescue_config() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="okay")])
    rec = SherpaOfflineRecognizer(
        _clean_gate([0.0]), backend, sample_rate=SAMPLE_RATE, emit_segment_partial=False
    )

    events = _feed(rec, (10, 0), (8, 3000), (15, 0))

    assert events == []
    assert backend.calls == []


def test_rescue_that_decodes_nothing_emits_nothing() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="")])
    rec = _rescue_rec(backend)

    events = _feed(rec, (10, 0), (8, 3000), (15, 0))

    assert events == []
    assert len(backend.calls) == 1


def test_rescue_closes_an_open_candidate_at_end_of_audio() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="bye")])
    rec = _rescue_rec(backend)

    events = _feed(rec, (10, 0), (8, 3000))
    events += rec.flush()

    assert [e.text for e in events if e.kind == "final"] == ["bye"]


def test_build_offline_config_enables_rescue_unless_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_model_env(monkeypatch)
    assert build_offline_model_config(model_dir="/opt/models").rescue == RescueConfig()
    monkeypatch.setenv("ASR_VAD_RESCUE", "0")
    assert build_offline_model_config(model_dir="/opt/models").rescue is None


def _edge_rec(backend: ScriptedOfflineBackend, probs: Sequence[float]) -> SherpaOfflineRecognizer:
    return SherpaOfflineRecognizer(
        _gate(probs, min_speech_ms=0, min_silence_ms=640, speech_pad_ms=0),
        backend,
        sample_rate=SAMPLE_RATE,
        emit_segment_partial=False,
        rescue=None,
        edges=EdgeConfig(),
    )


def _secs(frames: int) -> float:
    return frames * FRAME_MS / 1000.0


def test_edges_extend_a_segment_end_over_speech_level_audio_after_it() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="hello there")])
    rec = _edge_rec(backend, [0.0] * 10 + [0.9] * 10 + [0.0])

    events = _feed(rec, (10, 0), (10, 3000), (10, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert [e.text for e in finals] == ["hello there"]
    assert finals[0].start == pytest.approx(_secs(10))
    assert finals[0].end == pytest.approx(_secs(30) + 0.15, abs=0.021)
    assert len(backend.calls[0]) == pytest.approx((finals[0].end - finals[0].start) * SAMPLE_RATE)


def test_the_end_edge_reaches_only_audio_received_when_the_utterance_closes() -> None:
    """At the shipped VAD rules the end edge covers only audio already received.

    With ``min_silence_ms=100`` and ``speech_pad_ms=300`` the detector reports an
    utterance's end at the last frame it has processed. Fed one 32 ms frame at a
    time, as live audio arrives, the soft trailing audio after that point has not
    arrived yet, so the end is not extended. Fed as one chunk, the same audio is
    already buffered when the utterance closes and the end edge takes it in.
    """
    probs = [0.0] * 10 + [0.9] * 10 + [0.0]
    chunks = ((10, 0), (10, 3000), (10, 3000), (30, 0))

    def rec_for(backend: ScriptedOfflineBackend) -> SherpaOfflineRecognizer:
        return SherpaOfflineRecognizer(
            _gate(probs, min_speech_ms=100, min_silence_ms=100, speech_pad_ms=300),
            backend,
            sample_rate=SAMPLE_RATE,
            emit_segment_partial=False,
            rescue=None,
            edges=EdgeConfig(),
        )

    framed = rec_for(ScriptedOfflineBackend([OfflineResult(text="hello there")]))
    finals = [e for e in _feed(framed, *chunks) if e.kind == "final"]
    assert len(finals) == 1
    assert finals[0].end == pytest.approx(_secs(24))  # 4 silent frames close it

    whole = rec_for(ScriptedOfflineBackend([OfflineResult(text="hello there")]))
    pcm = b"".join(_frames(n, fill=fill) for n, fill in chunks)
    finals = [e for e in whole.accept_pcm(pcm) if e.kind == "final"]
    assert len(finals) == 1
    assert finals[0].end == pytest.approx(_secs(30) + 0.15, abs=0.021)


def test_edges_extend_a_segment_start_over_a_soft_onset_before_it() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="so anyway")])
    rec = _edge_rec(backend, [0.0] * 20 + [0.9] * 10 + [0.0])

    events = _feed(rec, (10, 0), (10, 3000), (10, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert finals[0].start == pytest.approx(_secs(10) - 0.15, abs=0.021)
    assert finals[0].end == pytest.approx(_secs(30))


def test_edges_do_not_extend_over_audio_at_the_channel_floor() -> None:
    backend = ScriptedOfflineBackend([OfflineResult(text="hello")])
    rec = _edge_rec(backend, [0.0] * 40 + [0.9] * 10 + [0.0])

    events = _feed(rec, (40, 300), (10, 3000), (40, 300))

    finals = [e for e in events if e.kind == "final"]
    assert finals[0].start == pytest.approx(_secs(40))
    assert finals[0].end == pytest.approx(_secs(50))


def test_left_context_keeps_only_words_from_the_segment_itself() -> None:
    backend = ScriptedOfflineBackend(
        [
            OfflineResult(text="first part", words=[WordTiming(w="first", s=0.0, e=0.2)]),
            OfflineResult(
                text="part second",
                words=[WordTiming(w="part", s=0.5, e=0.6), WordTiming(w="second", s=1.0, e=1.2)],
            ),
        ]
    )
    rec = _edge_rec(backend, [0.0] * 10 + [0.9] * 10 + [0.0] * 20 + [0.9] * 10 + [0.0])

    events = _feed(rec, (10, 0), (10, 3000), (20, 3000), (10, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert [e.text for e in finals] == ["first part", "second"]
    assert finals[1].start >= finals[0].end
    assert finals[1].words is not None
    assert finals[1].words[0].s == pytest.approx(_secs(10) + 1.0)
    assert len(backend.calls[1]) == pytest.approx((finals[1].end - _secs(10)) * SAMPLE_RATE)


def test_left_context_is_skipped_after_a_pause() -> None:
    backend = ScriptedOfflineBackend(
        [OfflineResult(text="one"), OfflineResult(text="two", words=[WordTiming("two", 0.0, 0.1)])]
    )
    rec = _edge_rec(backend, [0.0] * 10 + [0.9] * 10 + [0.0] * 40 + [0.9] * 10 + [0.0])

    events = _feed(rec, (10, 0), (10, 3000), (40, 0), (10, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert [e.text for e in finals] == ["one", "two"]
    assert len(backend.calls[1]) == pytest.approx(_secs(10) * SAMPLE_RATE)


def test_left_context_falls_back_to_the_segment_alone_without_word_timings() -> None:
    backend = ScriptedOfflineBackend(
        [
            OfflineResult(text="first", words=[WordTiming("first", 0.0, 0.1)]),
            OfflineResult(text="first second"),
            OfflineResult("second"),
        ]
    )
    rec = _edge_rec(backend, [0.0] * 10 + [0.9] * 10 + [0.0] * 20 + [0.9] * 10 + [0.0])

    events = _feed(rec, (10, 0), (10, 3000), (20, 3000), (10, 3000), (30, 0))

    assert [e.text for e in events if e.kind == "final"] == ["first", "second"]
    assert len(backend.calls) == 3
    assert len(backend.calls[2]) < len(backend.calls[1])


def test_build_offline_config_enables_edges_unless_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_model_env(monkeypatch)
    assert build_offline_model_config(model_dir="/opt/models").edges == EdgeConfig()
    monkeypatch.setenv("ASR_VAD_EDGES", "0")
    assert build_offline_model_config(model_dir="/opt/models").edges is None


def _edge_rec_with(
    backend: ScriptedOfflineBackend,
    probs: Sequence[float],
    *,
    rescue: RescueConfig | None = None,
    **gate: object,
) -> SherpaOfflineRecognizer:
    settings: dict[str, object] = {"min_speech_ms": 0, "min_silence_ms": 640, "speech_pad_ms": 0}
    settings.update(gate)
    return SherpaOfflineRecognizer(
        _gate(probs, **settings),
        backend,
        sample_rate=SAMPLE_RATE,
        emit_segment_partial=False,
        rescue=rescue,
        edges=EdgeConfig(),
    )


def test_left_context_spans_a_cut_in_a_long_utterance() -> None:
    backend = ScriptedOfflineBackend(
        [
            OfflineResult(text="one two", words=[WordTiming("one", 0.0, 0.1)]),
            OfflineResult(
                text="two three",
                words=[WordTiming("two", 0.2, 0.3), WordTiming("three", 0.7, 0.8)],
            ),
        ]
    )
    rec = _edge_rec_with(backend, [0.0] * 10 + [0.9] * 30 + [0.0], max_speech_ms=640)

    events = _feed(rec, (10, 0), (30, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert [e.text for e in finals][:2] == ["one two", "three"]
    assert finals[1].start == pytest.approx(finals[0].end)
    assert len(backend.calls[1]) > len(backend.calls[0])


def test_left_context_follows_a_rescued_aside() -> None:
    backend = ScriptedOfflineBackend(
        [
            OfflineResult(text="um", words=[WordTiming("um", 0.0, 0.1)]),
            OfflineResult(
                text="um right", words=[WordTiming("um", 0.0, 0.1), WordTiming("right", 1.0, 1.1)]
            ),
        ]
    )
    rec = _edge_rec_with(backend, [0.0] * 30 + [0.9] * 10 + [0.0], rescue=RescueConfig())

    events = _feed(rec, (10, 0), (8, 3000), (12, 0), (10, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert [e.text for e in finals] == ["um", "right"]
    assert finals[1].start >= finals[0].end
    assert len(backend.calls[1]) > _secs(10) * SAMPLE_RATE


def test_edges_stop_at_the_next_onset_when_one_chunk_carries_both() -> None:
    probs = [0.0] * 10 + [0.9] * 10 + [0.0] * 20 + [0.9] * 10 + [0.0]
    pcm = _frames(10, 0) + _frames(10, 3000) + _frames(20, 3000) + _frames(10, 3000)
    timed = [OfflineResult("a", [WordTiming("a", 1.0, 1.1)])] * 2

    small = _edge_rec_with(ScriptedOfflineBackend(timed), probs, min_silence_ms=320)
    stepped = _feed(small, (10, 0), (10, 3000), (20, 3000), (10, 3000), (30, 0))
    big = _edge_rec_with(ScriptedOfflineBackend(timed), probs, min_silence_ms=320)
    batched = big.accept_pcm(pcm) + _feed(big, (30, 0))

    onset = _secs(40)
    for events in (stepped, batched):
        finals = [e for e in events if e.kind == "final"]
        assert len(finals) == 2
        assert finals[0].end <= onset + 1e-9
        assert finals[1].start >= finals[0].end


def test_edges_skip_a_segment_the_previous_extension_already_covered() -> None:
    backend = ScriptedOfflineBackend([OfflineResult("a", [WordTiming("a", 0.0, 0.1)])])
    rec = _edge_rec_with(
        backend,
        [0.0] * 10 + [0.9] * 10 + [0.0] * 4 + [0.9] + [0.0],
        min_silence_ms=96,
    )
    rec._last_seg_end = round(_secs(30) * SAMPLE_RATE)

    events = rec.accept_pcm(_frames(10, 0) + _frames(20, 3000) + _frames(30, 0))

    assert [e.text for e in events if e.kind == "final"] == []
    assert backend.calls == []


def test_left_context_is_not_used_by_a_backend_without_word_timings() -> None:
    backend = ScriptedOfflineBackend([OfflineResult("one"), OfflineResult("two")])
    rec = _edge_rec(backend, [0.0] * 10 + [0.9] * 10 + [0.0] * 20 + [0.9] * 10 + [0.0])

    events = _feed(rec, (10, 0), (10, 3000), (20, 3000), (10, 3000), (30, 0))

    assert [e.text for e in events if e.kind == "final"] == ["one", "two"]
    assert len(backend.calls) == 2


def test_edges_keep_the_buffer_bounded_over_a_long_session() -> None:
    backend = ScriptedOfflineBackend([OfflineResult("x", [WordTiming("x", 0.0, 0.1)])] * 400)
    rec = _edge_rec(backend, ([0.9] * 20 + [0.0] * 30) * 200)

    peak = 0
    for _ in range(200):
        _feed(rec, (20, 3000), (30, 0))
        peak = max(peak, len(rec._buffer))

    assert peak <= SAMPLE_RATE * 8


def test_edges_stop_at_an_onset_the_vad_has_not_confirmed_yet() -> None:
    backend = ScriptedOfflineBackend(
        [
            OfflineResult("a", [WordTiming("a", 0.0, 0.1)]),
            OfflineResult("b", [WordTiming("b", 1.0, 1.1)]),
        ]
    )
    rec = _edge_rec_with(
        backend,
        [0.0] * 10 + [0.9] * 10 + [0.0] * 11 + [0.9] * 10 + [0.0],
        min_speech_ms=96,
        min_silence_ms=320,
    )

    pcm = _frames(10, 0) + _frames(10, 3000) + _frames(11, 3000) + _frames(2, 3000)
    events = rec.accept_pcm(pcm)
    events += _feed(rec, (8, 3000), (30, 0))

    finals = [e for e in events if e.kind == "final"]
    assert len(finals) == 2
    assert finals[0].end <= _secs(31) + 1e-9
    assert finals[1].start >= finals[0].end


def test_edges_and_left_context_never_decode_more_than_the_warm_up_length() -> None:
    backend = ScriptedOfflineBackend([OfflineResult("a", [WordTiming("a", 0.0, 0.1)])] * 20)
    rec = SherpaOfflineRecognizer(
        _gate(
            [0.0] * 10 + [0.9] * 60 + [0.0],
            min_speech_ms=0,
            min_silence_ms=640,
            speech_pad_ms=0,
            max_speech_ms=640,
        ),
        backend,
        sample_rate=SAMPLE_RATE,
        emit_segment_partial=False,
        rescue=None,
        edges=EdgeConfig(max_decode_ms=800),
    )

    _feed(rec, (10, 3000), (60, 3000), (30, 0))

    assert len(backend.calls) > 1
    assert max(len(call) for call in backend.calls) <= SAMPLE_RATE * 800 // 1000


def test_the_decode_cap_matches_the_warm_up_decode_length() -> None:
    from asr_server.warmup import WARM_DECODE_SECONDS

    assert EdgeConfig().max_decode_ms == round(WARM_DECODE_SECONDS * 1000)
