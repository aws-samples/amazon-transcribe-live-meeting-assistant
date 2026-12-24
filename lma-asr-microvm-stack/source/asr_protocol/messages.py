# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Pydantic v2 models for every WebSocket wire message in ``design.md`` §5.

Both the ASR server (inside the MicroVM) and the control-plane router import
these models so the wire contract cannot drift. Each message carries a ``type``
discriminator; :data:`ClientMessage` and :data:`ServerMessage` are tagged
unions so an inbound frame can be parsed into the correct model by ``type``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, PositiveInt, StringConstraints, TypeAdapter

# --- Client -> server ------------------------------------------------------


class EnrolledVoiceConfig(BaseModel):
    """One known voice the session should recognise from the first word.

    Sent only by a deployment with voice enrollment turned on, and only for
    people who consented to it. ``label`` is the name to put in the transcript,
    and ``vector`` is their stored voiceprint, which must match the dimension of
    the session's own embedding model.
    """

    label: str = Field(min_length=1, max_length=64)
    vector: list[float] = Field(min_length=1)
    # How many observations the seed counts as, anchoring the identity so one
    # mis-assigned utterance cannot move it as far as the whole enrollment did.
    weight: PositiveInt = 8


#: One word or short phrase to bias a session's final text towards: letters, digits,
#: spaces, apostrophes and hyphens only, so it cannot carry sherpa-onnx's own hotword
#: syntax ("/" between words, ":" before a score) or a line break.
Hotword = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=40, pattern=r"^(?:[^\W_]|[' -])+$"
    ),
]


class Config(BaseModel):
    """Session config: query params AND/OR the optional first text frame (R2)."""

    type: Literal["config"] = "config"
    # "asr" streams transcripts. "embed" is a calibration mode: each binary frame
    # is one complete utterance and the reply is its speaker embedding, nothing
    # else. It exists because only this process has the embedding model, while the
    # statistics that turn embeddings into an operating point belong outside it.
    mode: Literal["asr", "embed"] = "asr"
    sample_rate: PositiveInt = 16000
    # Only 16-bit signed LE PCM is supported (R2.2); reject everything else.
    encoding: Literal["pcm_s16le"] = "pcm_s16le"
    # Only mono is supported for now (R2.2); a stereo stream would be silently
    # mis-decoded as mono, so reject channels != 1 rather than accept-and-garble.
    channels: Literal[1] = 1
    language: str = "en"
    interim_results: bool = True
    latency_mode: Literal["interactive", "balanced", "accurate"] = "balanced"
    endpointing_ms: int = 1200
    punctuate: bool = True
    word_timestamps: bool = True
    # Speaker diarization ("who spoke"). Requested per session, but only honoured
    # when the server was built with a speaker-embedding model ($ASR_DIARIZE); the
    # ``ready`` echo reports the EFFECTIVE value, so a client can tell whether it
    # actually got speaker labels rather than assuming it did.
    diarize: bool = False
    # Cap on distinct speakers (0 = discover as many as appear). Set it when the
    # conversation size is known, e.g. 2 for a two-party call.
    max_speakers: int = 0
    # Cosine similarity above which two utterances are treated as one speaker.
    # Higher splits more eagerly; lower merges more eagerly. The right value is
    # specific to the PAIRING of speaker model and utterance-length floor, so it is
    # negotiated per session rather than fixed at build time.
    #
    # ``None`` means "use the server's configured value", which is the operating
    # point calibrated for the model bundle the image was built with. It must NOT
    # default to a number: a concrete default would silently override that
    # calibrated value for every client that simply does not send the field.
    speaker_threshold: float | None = None
    # Shortest utterance worth embedding; a shorter one inherits the current
    # speaker instead of minting an identity from an unreliable embedding.
    # ``None`` means "use the server's configured value".
    min_segment_ms: int | None = None
    # Withhold the first embedding that matches nobody until a second one agrees
    # with it. ``None`` means "use the server's configured value".
    require_corroboration: bool | None = None
    # Voices to recognise by name from the first word. Capped so a malformed or
    # hostile config cannot make session setup unbounded work; a meeting with
    # more enrolled attendees than this is better served by the transcript miner.
    enrolled_voices: list[EnrolledVoiceConfig] = Field(default_factory=list, max_length=32)
    # Split one endpointed utterance into a row per speaker turn, retroactively at
    # the end of the utterance.
    split_on_speaker_change: bool | None = None
    # Close a row as soon as a speaker change is confirmed, without waiting for
    # endpointing silence, so a speaker change rather than a pause is what separates
    # rows. ``None`` for all three means "use the server's configured value".
    live_turn_cut: bool | None = None
    turn_cut_interval_ms: int | None = None
    # Close a row after this much unbroken speech even with no boundary found, so a
    # monologue does not sit as one unlabelled row. 0 disables the bound.
    max_open_segment_ms: int | None = None
    # Label partials with the voice under the most recent audio of the open
    # segment, where the bundle's diarizer labels audio as it arrives (Sortformer).
    # Off by default: it runs the diarizer more often while someone is speaking.
    # Honoured only with ``diarize``; other diarizers send partials unlabelled.
    partial_speakers: bool = False
    # Words to bias this session's final text towards (contextual biasing), for a
    # session that listens for a known phrase, such as replies addressed to "LMA".
    # Honoured only by a bundle that supports it (a transducer shipped with its
    # sentencepiece vocabulary); the ``ready`` echo reports an empty list otherwise.
    # The server sets the bias strength; the streaming preview is never biased.
    hotwords: list[Hotword] = Field(default_factory=list, max_length=8)


class Eos(BaseModel):
    """End-of-stream signal: flush, finalize, then ``termination`` (R6.3)."""

    type: Literal["eos"] = "eos"


# --- Server -> client ------------------------------------------------------


class Ready(BaseModel):
    """Handshake ack echoing the effective (defaults-applied) config (R2.3)."""

    type: Literal["ready"] = "ready"
    effective_config: Config
    session_id: str


class Partial(BaseModel):
    """Evolving interim transcript for a segment (R4.1).

    ``speaker`` is ``None`` unless the client asked for ``partial_speakers`` on a
    bundle whose diarizer labels audio as it arrives (Sortformer). Then it is the
    **provisional** label of the voice under the most recent labelled audio of
    this segment (about the last second), read from the same frames the final's
    labels come from, and ``None`` until enough of the segment is labelled. It
    never comes from an earlier segment. The following ``final`` carries the
    authoritative label, and may split the row where the voice changes.
    """

    type: Literal["partial"] = "partial"
    segment: int
    text: str
    start: float
    # Audio time decoded so far. A client that sorts rows by end time needs a live
    # row's end to grow, or it sits pinned at the utterance start.
    end: float | None = None
    speaker: str | None = None


class Word(BaseModel):
    """Per-word timing carried on a ``final`` when ``word_timestamps`` is set."""

    w: str
    s: float
    e: float


class Final(BaseModel):
    """Finalized transcript for a segment at an utterance boundary (R4.2).

    ``speaker`` carries the diarized speaker label (e.g. ``"spk_0"``) when
    diarization is enabled, else ``None``. It is derived from the SAME audio
    samples and segment boundaries as this transcript, so the label cannot drift
    away from the text the way a separately-run diariser's turns would.

    ``language`` is the base ISO 639-1 code (e.g. ``"es"``, no region) of the
    language the segment's text is in, identified by the server from that text
    among the languages the deployed bundle transcribes; ``None`` when the bundle
    has one language, the row is too short to tell, or the server is not confident.
    Only finals carry it. Optional, so a client that predates it ignores it.
    """

    type: Literal["final"] = "final"
    segment: int
    text: str
    start: float
    end: float
    words: list[Word] = Field(default_factory=list)
    speaker: str | None = None
    language: str | None = None


class Embedding(BaseModel):
    """One speaker embedding, in reply to a binary frame in ``embed`` mode.

    ``index`` counts frames in arrival order so a caller can match embeddings to
    the segments it sent without a request id.
    """

    type: Literal["embedding"] = "embedding"
    index: int
    dim: int
    vector: list[float]


class Termination(BaseModel):
    """End-of-session summary sent just before close (R6.3).

    ``audio_seconds`` is the audio the engine processed. ``dropped_seconds`` is
    audio that was received but dropped because the engine fell behind; row times
    already include it (they track the audio received), so ``audio_seconds +
    dropped_seconds`` is the audio received. Clients that predate the field ignore it.
    """

    type: Literal["termination"] = "termination"
    audio_seconds: float
    segments: int
    dropped_seconds: float = 0.0


class Error(BaseModel):
    """Structured error; ``fatal`` errors precede a close (design §10)."""

    type: Literal["error"] = "error"
    code: str
    message: str
    fatal: bool = True


class Warning(BaseModel):
    """Non-fatal advisory, e.g. the 8-hour-ceiling warning (design §10)."""

    type: Literal["warning"] = "warning"
    code: str
    message: str


# --- Tagged unions + parse helpers -----------------------------------------

ClientMessage = Annotated[Config | Eos, Field(discriminator="type")]
ServerMessage = Annotated[
    Ready | Partial | Final | Embedding | Termination | Error | Warning,
    Field(discriminator="type"),
]

_CLIENT_ADAPTER: TypeAdapter[ClientMessage] = TypeAdapter(ClientMessage)
_SERVER_ADAPTER: TypeAdapter[ServerMessage] = TypeAdapter(ServerMessage)


def parse_client_message(data: str | bytes) -> ClientMessage:
    """Parse a raw client->server text frame into its model by ``type``."""
    return _CLIENT_ADAPTER.validate_json(data)


def parse_server_message(data: str | bytes) -> ServerMessage:
    """Parse a raw server->client text frame into its model by ``type``."""
    return _SERVER_ADAPTER.validate_json(data)


__all__ = [
    "Config",
    "Eos",
    "Ready",
    "Partial",
    "Word",
    "Final",
    "Embedding",
    "Termination",
    "Error",
    "Warning",
    "ClientMessage",
    "ServerMessage",
    "parse_client_message",
    "parse_server_message",
]
