# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Per-session hotwords (contextual biasing) on the offline transducer engine.

A bundle whose transducer ships its sentencepiece vocabulary (``bpe.vocab``) is
decoded with modified beam search, and a session that sends ``hotwords`` in its
config has its final text biased towards them; every other session on the same
engine is decoded unbiased. No weights are needed: sherpa-onnx is replaced by a
recording fake.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from asr_protocol import Config
from asr_server import offline_recognizer
from asr_server.offline_recognizer import (
    DEFAULT_HOTWORDS_SCORE,
    OfflineModelConfig,
    SherpaOfflineEngine,
    build_offline_model_config,
)
from asr_server.recognizer import SessionConfig
from asr_server.two_pass import TwoPassEngine
from asr_server.vad import SileroVadConfig
from asr_server.ws_server import AsrSession
from pydantic import ValidationError

from tests.test_ws_server import FakeConnection, ScriptedEngine, ScriptedRecognizer

SAMPLE_RATE = 16000

_ENV = (
    "ASR_MODEL_DIR",
    "ASR_MODEL_TOKENS",
    "ASR_MODEL_ENCODER",
    "ASR_MODEL_DECODER",
    "ASR_MODEL_JOINER",
    "ASR_MODEL_KIND",
    "ASR_MODEL_BPE_VOCAB",
    "ASR_HOTWORDS",
    "ASR_HOTWORDS_SCORE",
    "ASR_VAD_MODEL",
    "ASR_NUM_THREADS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _model_dir(tmp_path: Path, *, bpe: bool) -> Path:
    for name in ("tokens.txt", "encoder.onnx", "decoder.onnx", "joiner.onnx", "silero_vad.onnx"):
        (tmp_path / name).write_bytes(b"x")
    if bpe:
        (tmp_path / "bpe.vocab").write_text("<unk>\t0.0\n", encoding="utf-8")
    return tmp_path


class _FakeStream:
    def __init__(self, hotwords: str | None) -> None:
        self.hotwords = hotwords
        self.result = type("R", (), {"text": "LMA, I consent.", "tokens": [], "timestamps": []})()

    def accept_waveform(self, sample_rate: int, samples: object) -> None:
        del sample_rate, samples


class _FakeRecognizer:
    """Records how each stream was created: ``None`` for create_stream() with no words."""

    def __init__(self) -> None:
        self.streams: list[str | None] = []

    def create_stream(self, hotwords: str | None = None) -> _FakeStream:
        self.streams.append(hotwords)
        return _FakeStream(hotwords)

    def decode_stream(self, stream: _FakeStream) -> None:
        del stream


def _engine(*, bpe_vocab: Path | None) -> tuple[SherpaOfflineEngine, _FakeRecognizer]:
    config = OfflineModelConfig(
        tokens=Path("tokens.txt"),
        encoder=Path("encoder.onnx"),
        decoder=Path("decoder.onnx"),
        joiner=Path("joiner.onnx"),
        vad=SileroVadConfig(model=Path("silero_vad.onnx")),
        bpe_vocab=bpe_vocab,
    )
    recognizer = _FakeRecognizer()
    return SherpaOfflineEngine(recognizer, object(), config), recognizer


def _decode_once(engine: SherpaOfflineEngine, config: SessionConfig | None) -> None:
    session = engine.new_session(config)
    session._backend.decode(SAMPLE_RATE, [0.0] * 160)


# --- Model configuration ----------------------------------------------------


def test_a_transducer_with_its_bpe_vocabulary_supports_hotwords_with_beam_search(
    tmp_path: Path,
) -> None:
    config = build_offline_model_config(model_dir=_model_dir(tmp_path, bpe=True))
    assert config.bpe_vocab == tmp_path / "bpe.vocab"
    assert config.supports_hotwords
    assert config.effective_decoding_method == "modified_beam_search"
    assert config.hotwords_score == DEFAULT_HOTWORDS_SCORE == 1.5


def test_a_transducer_without_a_bpe_vocabulary_keeps_greedy_decoding(tmp_path: Path) -> None:
    config = build_offline_model_config(model_dir=_model_dir(tmp_path, bpe=False))
    assert config.bpe_vocab is None
    assert not config.supports_hotwords
    assert config.effective_decoding_method == "greedy_search"


def test_hotword_support_can_be_turned_off_with_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASR_HOTWORDS", "0")
    config = build_offline_model_config(model_dir=_model_dir(tmp_path, bpe=True))
    assert not config.supports_hotwords
    assert config.effective_decoding_method == "greedy_search"


def test_an_unreadable_hotword_score_falls_back_to_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASR_HOTWORDS_SCORE", "high")
    config = build_offline_model_config(model_dir=_model_dir(tmp_path, bpe=True))
    assert config.hotwords_score == DEFAULT_HOTWORDS_SCORE


def test_a_non_transducer_model_never_supports_hotwords(tmp_path: Path) -> None:
    _model_dir(tmp_path, bpe=True)
    config = build_offline_model_config(model_dir=tmp_path, model_kind="cohere_transcribe")
    assert not config.supports_hotwords


def test_the_recognizer_is_built_for_per_stream_hotwords_without_a_hotwords_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, object] = {}

    class _Recognizer:
        @staticmethod
        def from_transducer(**kwargs: object) -> str:
            calls.update(kwargs)
            return "transducer"

    monkeypatch.setattr(
        offline_recognizer,
        "_load_sherpa",
        lambda: type("S", (), {"OfflineRecognizer": _Recognizer}),
    )
    monkeypatch.setenv("ASR_HOTWORDS_SCORE", "1.25")
    config = build_offline_model_config(model_dir=_model_dir(tmp_path, bpe=True))
    assert offline_recognizer._build_offline_recognizer(config) == "transducer"
    assert calls["decoding_method"] == "modified_beam_search"
    assert calls["modeling_unit"] == "bpe"
    assert calls["bpe_vocab"] == str(tmp_path / "bpe.vocab")
    assert calls["max_active_paths"] == 4
    assert calls["hotwords_score"] == 1.25
    # No file: a stream created without words is not biased.
    assert "hotwords_file" not in calls


def test_the_recognizer_without_a_bpe_vocabulary_is_built_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, object] = {}

    class _Recognizer:
        @staticmethod
        def from_transducer(**kwargs: object) -> str:
            calls.update(kwargs)
            return "transducer"

    monkeypatch.setattr(
        offline_recognizer,
        "_load_sherpa",
        lambda: type("S", (), {"OfflineRecognizer": _Recognizer}),
    )
    config = build_offline_model_config(model_dir=_model_dir(tmp_path, bpe=False))
    offline_recognizer._build_offline_recognizer(config)
    assert calls["decoding_method"] == "greedy_search"
    assert not {"modeling_unit", "bpe_vocab", "hotwords_score", "max_active_paths"} & calls.keys()


# --- Per-session biasing ----------------------------------------------------


def test_only_a_session_that_asks_for_hotwords_is_biased() -> None:
    engine, recognizer = _engine(bpe_vocab=Path("bpe.vocab"))
    _decode_once(engine, SessionConfig(hotwords=("LMA", "consent")))
    _decode_once(engine, SessionConfig())
    _decode_once(engine, None)
    assert recognizer.streams == ["LMA/consent", None, None]


def test_hotwords_are_ignored_by_an_engine_without_support() -> None:
    engine, recognizer = _engine(bpe_vocab=None)
    assert not engine.supports_hotwords
    _decode_once(engine, SessionConfig(hotwords=("LMA",)))
    assert recognizer.streams == [None]


def test_a_two_pass_engine_supports_hotwords_when_its_final_engine_does() -> None:
    supported, _ = _engine(bpe_vocab=Path("bpe.vocab"))
    unsupported, _ = _engine(bpe_vocab=None)
    preview = ScriptedEngine(ScriptedRecognizer())
    assert TwoPassEngine(supported, preview).supports_hotwords
    assert not TwoPassEngine(unsupported, preview).supports_hotwords


# --- Wire protocol ----------------------------------------------------------


def test_the_config_accepts_a_short_list_of_plain_words() -> None:
    assert Config(hotwords=["LMA", " consent ", "o'clock", "follow-up"]).hotwords == [
        "LMA",
        "consent",
        "o'clock",
        "follow-up",
    ]
    assert Config().hotwords == []


@pytest.mark.parametrize(
    "words",
    [
        ["LMA/consent"],  # sherpa-onnx's word separator
        ["LMA :3.0"],  # sherpa-onnx's per-word score
        ["LMA\nconsent"],
        [""],
        ["x" * 41],
        ["w"] * 9,
        ["snake_case"],
    ],
)
def test_the_config_refuses_hotwords_that_are_not_plain_words(words: list[str]) -> None:
    with pytest.raises(ValidationError):
        Config(hotwords=words)


class _HotwordEngine(ScriptedEngine):
    @property
    def supports_hotwords(self) -> bool:
        return True


async def test_requested_hotwords_reach_the_session_when_the_engine_supports_them() -> None:
    engine = _HotwordEngine(ScriptedRecognizer())
    conn = FakeConnection([json.dumps({"type": "config", "hotwords": ["LMA"]}), '{"type":"eos"}'])
    await AsrSession(conn, path="/", engine=engine).run()
    ready = next(m for m in conn.messages() if m["type"] == "ready")
    assert ready["effective_config"]["hotwords"] == ["LMA"]
    assert [config.hotwords for config in engine.session_configs] == [("LMA",)]


async def test_requested_hotwords_are_dropped_when_the_engine_cannot_use_them() -> None:
    engine = ScriptedEngine(ScriptedRecognizer())
    conn = FakeConnection([json.dumps({"type": "config", "hotwords": ["LMA"]}), '{"type":"eos"}'])
    await AsrSession(conn, path="/", engine=engine).run()
    ready = next(m for m in conn.messages() if m["type"] == "ready")
    assert ready["effective_config"]["hotwords"] == []
    assert [config.hotwords for config in engine.session_configs] == [()]
