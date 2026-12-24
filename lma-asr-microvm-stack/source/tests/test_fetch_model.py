# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the build-time model fetch (no network).

This script runs inside `docker build`, so a mistake here is only visible minutes
into a deployment as a failed image build. Two things must hold: unverified
weights can never be laid down, and the archive's own file names must be
normalised to the names the runtime resolves by default, since that is what keeps
per-model environment variables out of the image.
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import tarfile
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "fetch_model", Path(__file__).parents[1] / "scripts" / "fetch_model.py"
)
assert _SPEC is not None and _SPEC.loader is not None
fetch_model = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(fetch_model)

ENV_TEMPLATE = {
    "ASR_MODEL_ID": "test-model",
    "ASR_MODEL_URL": "https://example.invalid/model.tar.bz2",
    "ASR_MODEL_SHA256": "",  # filled in per test
    "ASR_MODEL_ARCHIVE": "tar.bz2",
    "ASR_MODEL_STRIP_COMPONENTS": "1",
    "ASR_MODEL_ENCODER_FILE": "encoder.int8.onnx",
    "ASR_MODEL_DECODER_FILE": "decoder.int8.onnx",
    "ASR_MODEL_JOINER_FILE": "joiner.int8.onnx",
    "ASR_MODEL_TOKENS_FILE": "tokens.txt",
}


def write_env(path: Path, values: dict[str, str]) -> Path:
    lines = ["# generated", ""]
    lines += [f"{key}={value}" for key, value in values.items()]
    path.write_text("\n".join(lines) + "\n")
    return path


def make_archive(tmp_path: Path, *, with_test_wav: bool = True) -> Path:
    """A tarball shaped like a real sherpa-onnx model release."""
    staging = tmp_path / "sherpa-onnx-test-model-int8"
    (staging / "test_wavs").mkdir(parents=True)
    (staging / "encoder.int8.onnx").write_bytes(b"encoder")
    (staging / "decoder.int8.onnx").write_bytes(b"decoder")
    (staging / "joiner.int8.onnx").write_bytes(b"joiner")
    # The fp32 twins a real release also ships; they must not be laid down.
    (staging / "encoder.onnx").write_bytes(b"fp32 encoder")
    (staging / "tokens.txt").write_text("a b c\n")
    (staging / "LICENSE").write_text("Example License\n")
    if with_test_wav:
        # 16 kHz mono 16-bit WAV header + a little silence.
        (staging / "test_wavs" / "0.wav").write_bytes(b"RIFF" + b"\x00" * 40)

    archive = tmp_path / "model.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(staging, arcname=staging.name)
    return archive


def test_read_env_file_parses_values_comments_and_quotes(tmp_path: Path) -> None:
    path = tmp_path / "model.env"
    path.write_text(
        '# a comment\n\nASR_MODEL_ID=abc\nASR_MODEL_LICENSE="Example License"\n'
        "ASR_SPEAKER_MODEL_URL=\nnot a pair\n"
    )

    values = fetch_model.read_env_file(path)

    assert values["ASR_MODEL_ID"] == "abc"
    assert values["ASR_MODEL_LICENSE"] == "Example License"
    assert values["ASR_SPEAKER_MODEL_URL"] == ""
    assert "not a pair" not in values


def test_fetch_verified_refuses_an_unpinned_checksum(tmp_path: Path) -> None:
    with pytest.raises(fetch_model.ModelFetchError, match="no SHA256 pinned"):
        fetch_model.fetch_verified(
            "https://example.invalid/x.tar.bz2", "", tmp_path / "out", "asr model"
        )


def test_fetch_verified_refuses_a_missing_url(tmp_path: Path) -> None:
    with pytest.raises(fetch_model.ModelFetchError, match="no URL configured"):
        fetch_model.fetch_verified("", "a" * 64, tmp_path / "out", "asr model")


def test_fetch_verified_refuses_a_mismatched_checksum(tmp_path: Path) -> None:
    target = tmp_path / "out"
    with mock.patch.object(fetch_model, "download", return_value="b" * 64), pytest.raises(
        fetch_model.ModelFetchError, match="SHA256 mismatch"
    ):
        fetch_model.fetch_verified(
            "https://example.invalid/x.tar.bz2", "a" * 64, target, "asr model"
        )


def test_a_transient_http_error_is_retried_rather_than_failing_the_build(tmp_path: Path) -> None:
    """A 503 from the release host used to cost a CloudFormation rollback.

    The download runs inside `docker build`, so one unlucky response failed the
    image, the nested stack, and the whole stack update — several minutes in.
    """
    attempts: list[int] = []
    delays: list[float] = []

    def flaky(url: str, target: Path) -> str:
        attempts.append(len(attempts) + 1)
        if len(attempts) < 3:
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)  # type: ignore[arg-type]
        return "a" * 64

    with mock.patch.object(fetch_model, "download", side_effect=flaky):
        digest = fetch_model.download_with_retries(
            "https://example.invalid/m.tar.bz2", tmp_path / "out", "asr model", sleep=delays.append
        )

    assert digest == "a" * 64
    assert len(attempts) == 3
    # Backing off rather than hammering a host that is already saying "not now".
    assert delays == [5.0, 10.0]


def test_a_404_is_not_retried_because_the_url_is_simply_wrong(tmp_path: Path) -> None:
    calls: list[int] = []

    def missing(url: str, target: Path) -> str:
        calls.append(1)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    with mock.patch.object(fetch_model, "download", side_effect=missing), pytest.raises(
        fetch_model.ModelFetchError, match="HTTP 404"
    ):
        fetch_model.download_with_retries(
            "https://example.invalid/m.tar.bz2", tmp_path / "out", "asr model", sleep=lambda _: None
        )

    assert len(calls) == 1


def test_a_truncated_download_is_retried_and_reported_if_it_never_completes(
    tmp_path: Path,
) -> None:
    # A cut connection raises IncompleteRead, which is not an OSError, so without
    # this it escaped as a traceback instead of a readable build failure.
    def truncated(url: str, target: Path) -> str:
        raise http.client.IncompleteRead(b"partial")

    with mock.patch.object(fetch_model, "download", side_effect=truncated), pytest.raises(
        fetch_model.ModelFetchError, match="download failed after 2 attempt"
    ):
        fetch_model.download_with_retries(
            "https://example.invalid/m.tar.bz2",
            tmp_path / "out",
            "asr model",
            attempts=2,
            sleep=lambda _: None,
        )


def test_run_lays_out_the_canonical_file_names(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env", {**ENV_TEMPLATE, "ASR_MODEL_SHA256": digest}
    )
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        target.write_bytes(archive.read_bytes())
        return digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        code = fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)])

    assert code == 0
    # The runtime resolves <model dir>/encoder.onnx by default, so the int8
    # export has to arrive under that name and no ASR_MODEL_* path is needed.
    assert (dest / "encoder.onnx").read_bytes() == b"encoder"
    assert (dest / "decoder.onnx").read_bytes() == b"decoder"
    assert (dest / "joiner.onnx").read_bytes() == b"joiner"
    assert (dest / "tokens.txt").read_text() == "a b c\n"
    assert (dest / "LICENSE").read_text() == "Example License\n"
    assert (dest / "test_wavs" / "warm.wav").is_file()
    # Nothing left behind, and the unused fp32 twin was not kept.
    assert not (dest / "_staging").exists()
    assert not (dest / "encoder.int8.onnx").exists()


def test_run_downloads_the_speaker_model_when_one_is_selected(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    model_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    speaker_bytes = b"speaker weights"
    speaker_digest = hashlib.sha256(speaker_bytes).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {
            **ENV_TEMPLATE,
            "ASR_MODEL_SHA256": model_digest,
            "ASR_SPEAKER_MODEL_ID": "spk",
            "ASR_SPEAKER_MODEL_URL": "https://example.invalid/spk.onnx",
            "ASR_SPEAKER_MODEL_SHA256": speaker_digest,
        },
    )
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        if url.endswith(".onnx"):
            target.write_bytes(speaker_bytes)
            return speaker_digest
        target.write_bytes(archive.read_bytes())
        return model_digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    # diarization.py resolves this exact filename by default.
    assert (dest / "speaker_embedding.onnx").read_bytes() == speaker_bytes


def make_segmentation_archive(tmp_path: Path) -> Path:
    staging = tmp_path / "sherpa-onnx-pyannote-segmentation-3-0"
    staging.mkdir(parents=True)
    (staging / "model.onnx").write_bytes(b"segmentation weights")
    (staging / "model.int8.onnx").write_bytes(b"quantized twin")
    (staging / "LICENSE").write_text("MIT License\n")

    archive = tmp_path / "segmentation.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(staging, arcname=staging.name)
    return archive


def test_run_lays_out_the_segmentation_model_and_its_licence(tmp_path: Path) -> None:
    model_archive = make_archive(tmp_path)
    model_digest = hashlib.sha256(model_archive.read_bytes()).hexdigest()
    speaker_bytes = b"speaker weights"
    speaker_digest = hashlib.sha256(speaker_bytes).hexdigest()
    seg_archive = make_segmentation_archive(tmp_path)
    seg_digest = hashlib.sha256(seg_archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {
            **ENV_TEMPLATE,
            "ASR_MODEL_SHA256": model_digest,
            "ASR_SPEAKER_MODEL_ID": "spk",
            "ASR_SPEAKER_MODEL_URL": "https://example.invalid/spk.onnx",
            "ASR_SPEAKER_MODEL_SHA256": speaker_digest,
            "ASR_SEGMENTATION_MODEL_ID": "pyannote-segmentation-3-0",
            "ASR_SEGMENTATION_MODEL_URL": "https://example.invalid/seg.tar.bz2",
            "ASR_SEGMENTATION_MODEL_SHA256": seg_digest,
            "ASR_SEGMENTATION_MODEL_ARCHIVE": "tar.bz2",
            "ASR_SEGMENTATION_MODEL_FILE": "model.onnx",
        },
    )
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        if url.endswith("spk.onnx"):
            target.write_bytes(speaker_bytes)
            return speaker_digest
        if url.endswith("seg.tar.bz2"):
            target.write_bytes(seg_archive.read_bytes())
            return seg_digest
        target.write_bytes(model_archive.read_bytes())
        return model_digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "segmentation.onnx").read_bytes() == b"segmentation weights"
    # pyannote's weights are MIT but access-gated upstream; the mirror ships the
    # licence, so it has to land in the image next to them.
    assert (dest / "LICENSE.segmentation").read_text() == "MIT License\n"
    # The ASR model's own files are untouched by the second extraction.
    assert (dest / "encoder.onnx").read_bytes() == b"encoder"
    assert not (dest / "_staging").exists()
    assert not (dest / "model.int8.onnx").exists()


def test_run_reports_a_segmentation_archive_missing_its_model(tmp_path: Path) -> None:
    model_archive = make_archive(tmp_path)
    model_digest = hashlib.sha256(model_archive.read_bytes()).hexdigest()
    seg_archive = make_segmentation_archive(tmp_path)
    seg_digest = hashlib.sha256(seg_archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {
            **ENV_TEMPLATE,
            "ASR_MODEL_SHA256": model_digest,
            "ASR_SPEAKER_MODEL_URL": "https://example.invalid/spk.onnx",
            "ASR_SPEAKER_MODEL_SHA256": "f" * 64,
            "ASR_SEGMENTATION_MODEL_URL": "https://example.invalid/seg.tar.bz2",
            "ASR_SEGMENTATION_MODEL_SHA256": seg_digest,
            "ASR_SEGMENTATION_MODEL_FILE": "not-there.onnx",
        },
    )

    def fake_download(url: str, target: Path) -> str:
        if url.endswith("spk.onnx"):
            target.write_bytes(b"speaker weights")
            return "f" * 64
        if url.endswith("seg.tar.bz2"):
            target.write_bytes(seg_archive.read_bytes())
            return seg_digest
        target.write_bytes(model_archive.read_bytes())
        return model_digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "out")]) == 1


def test_run_builds_a_transcription_only_image_without_a_speaker_model(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {**ENV_TEMPLATE, "ASR_MODEL_SHA256": digest, "ASR_SPEAKER_MODEL_URL": ""},
    )
    dest = tmp_path / "opt-models"

    with mock.patch.object(
        fetch_model,
        "download",
        side_effect=lambda url, target: (target.write_bytes(archive.read_bytes()), digest)[1],
    ):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert not (dest / "speaker_embedding.onnx").exists()


def test_run_fails_when_a_named_file_is_not_in_the_archive(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {**ENV_TEMPLATE, "ASR_MODEL_SHA256": digest, "ASR_MODEL_ENCODER_FILE": "nope.onnx"},
    )

    with mock.patch.object(
        fetch_model,
        "download",
        side_effect=lambda url, target: (target.write_bytes(archive.read_bytes()), digest)[1],
    ):
        code = fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")])

    assert code == 1


def test_run_fails_on_an_incomplete_env_file(tmp_path: Path) -> None:
    env_path = write_env(tmp_path / "model.env", {"ASR_MODEL_URL": "https://example.invalid/x"})

    assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")]) == 1


def test_run_fails_on_a_missing_env_file(tmp_path: Path) -> None:
    missing = str(tmp_path / "absent.env")
    assert fetch_model.run(["--env-file", missing, "--dest", str(tmp_path)]) == 1


def test_extract_rejects_an_unsupported_archive_type(tmp_path: Path) -> None:
    with pytest.raises(fetch_model.ModelFetchError, match="unsupported archive type"):
        fetch_model.extract(tmp_path / "x", "zip", 1, tmp_path)


def test_run_places_the_vad_model_for_the_offline_engine(tmp_path: Path) -> None:
    """The offline engine cannot stream, so it needs the VAD baked in beside the model.

    The streaming engine endpoints internally and must NOT carry the extra weights,
    which is the other half of this (see the test below).
    """
    model_archive = make_archive(tmp_path)
    model_digest = hashlib.sha256(model_archive.read_bytes()).hexdigest()
    vad_bytes = b"silero weights"
    vad_digest = hashlib.sha256(vad_bytes).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {
            **ENV_TEMPLATE,
            "ASR_MODEL_SHA256": model_digest,
            "ASR_MODEL_ENGINE": "accurate",
            "ASR_VAD_MODEL_ID": "silero-vad-v5",
            "ASR_VAD_MODEL_URL": "https://example.invalid/silero_vad.onnx",
            "ASR_VAD_MODEL_SHA256": vad_digest,
        },
    )
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        if url.endswith("silero_vad.onnx"):
            target.write_bytes(vad_bytes)
            return vad_digest
        target.write_bytes(model_archive.read_bytes())
        return model_digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    # The filename the offline recognizer resolves by default.
    assert (dest / "silero_vad.onnx").read_bytes() == vad_bytes
    assert (dest / "encoder.onnx").read_bytes() == b"encoder"


def test_run_omits_the_vad_model_when_none_is_selected(tmp_path: Path) -> None:
    model_archive = make_archive(tmp_path)
    model_digest = hashlib.sha256(model_archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env", {**ENV_TEMPLATE, "ASR_MODEL_SHA256": model_digest}
    )
    dest = tmp_path / "opt-models"

    with mock.patch.object(
        fetch_model,
        "download",
        side_effect=lambda url, target: (
            target.write_bytes(model_archive.read_bytes()),
            model_digest,
        )[1],
    ):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert not (dest / "silero_vad.onnx").exists()


def test_a_corrupt_vad_download_fails_the_build(tmp_path: Path) -> None:
    """Unverified weights are never baked into an image, VAD included."""
    model_archive = make_archive(tmp_path)
    model_digest = hashlib.sha256(model_archive.read_bytes()).hexdigest()
    env_path = write_env(
        tmp_path / "model.env",
        {
            **ENV_TEMPLATE,
            "ASR_MODEL_SHA256": model_digest,
            "ASR_MODEL_ENGINE": "accurate",
            "ASR_VAD_MODEL_ID": "silero-vad-v5",
            "ASR_VAD_MODEL_URL": "https://example.invalid/silero_vad.onnx",
            "ASR_VAD_MODEL_SHA256": "0" * 64,
        },
    )
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        payload = b"tampered" if url.endswith("silero_vad.onnx") else model_archive.read_bytes()
        target.write_bytes(payload)
        return hashlib.sha256(payload).hexdigest()

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 1


def test_run_lays_out_a_qwen3_asr_model_with_its_tokenizer_directory(tmp_path: Path) -> None:
    staging = tmp_path / "sherpa-onnx-qwen3-asr-0.6B-int8"
    (staging / "tokenizer").mkdir(parents=True)
    (staging / "tokenizer" / "tokenizer.json").write_text("{}")
    (staging / "conv_frontend.onnx").write_bytes(b"frontend")
    (staging / "encoder.int8.onnx").write_bytes(b"encoder")
    (staging / "decoder.int8.onnx").write_bytes(b"decoder")
    archive = tmp_path / "model.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(staging, arcname=staging.name)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    transducer_only = ("ASR_MODEL_JOINER_FILE", "ASR_MODEL_TOKENS_FILE")
    env = {k: v for k, v in ENV_TEMPLATE.items() if k not in transducer_only}
    env.update(
        {
            "ASR_MODEL_SHA256": digest,
            "ASR_MODEL_KIND": "qwen3_asr",
            "ASR_MODEL_CONV_FRONTEND_FILE": "conv_frontend.onnx",
            "ASR_MODEL_TOKENIZER_FILE": "tokenizer",
        }
    )
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        target.write_bytes(archive.read_bytes())
        return digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "conv_frontend.onnx").read_bytes() == b"frontend"
    assert (dest / "encoder.onnx").read_bytes() == b"encoder"
    assert (dest / "decoder.onnx").read_bytes() == b"decoder"
    assert (dest / "tokenizer" / "tokenizer.json").is_file()
    assert not (dest / "joiner.onnx").exists()


def test_an_unknown_model_kind_fails_the_build(tmp_path: Path) -> None:
    env_path = write_env(tmp_path / "model.env", {**ENV_TEMPLATE, "ASR_MODEL_KIND": "whisper"})
    assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")]) == 1


def test_run_keeps_a_cohere_encoder_data_file_under_its_archive_name(tmp_path: Path) -> None:
    staging = tmp_path / "sherpa-onnx-cohere-transcribe-14-lang-int8"
    staging.mkdir()
    (staging / "encoder.int8.onnx").write_bytes(b"encoder")
    (staging / "encoder.int8.onnx.data").write_bytes(b"weights")
    (staging / "decoder.int8.onnx").write_bytes(b"decoder")
    (staging / "tokens.txt").write_text("a\n")
    archive = tmp_path / "model.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(staging, arcname=staging.name)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    env = {k: v for k, v in ENV_TEMPLATE.items() if k != "ASR_MODEL_JOINER_FILE"}
    env.update(
        {
            "ASR_MODEL_SHA256": digest,
            "ASR_MODEL_KIND": "cohere_transcribe",
            "ASR_MODEL_ENCODER_DATA_FILE": "encoder.int8.onnx.data",
        }
    )
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        target.write_bytes(archive.read_bytes())
        return digest

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0
    assert (dest / "encoder.onnx").read_bytes() == b"encoder"
    assert (dest / "encoder.int8.onnx.data").read_bytes() == b"weights"
    assert (dest / "tokens.txt").is_file()
    assert not (dest / "joiner.onnx").exists()


def test_run_places_a_preview_model_beside_the_authority(tmp_path: Path) -> None:
    main_archive = make_archive(tmp_path)
    staging = tmp_path / "sherpa-onnx-preview-int8"
    staging.mkdir()
    for name, payload in (
        ("encoder.int8.onnx", b"p-encoder"),
        ("decoder.int8.onnx", b"p-decoder"),
        ("joiner.int8.onnx", b"p-joiner"),
        ("tokens.txt", b"p\n"),
    ):
        (staging / name).write_bytes(payload)
    preview_archive = tmp_path / "preview.tar.bz2"
    with tarfile.open(preview_archive, "w:bz2") as tar:
        tar.add(staging, arcname=staging.name)
    digests = {
        "main": hashlib.sha256(main_archive.read_bytes()).hexdigest(),
        "preview": hashlib.sha256(preview_archive.read_bytes()).hexdigest(),
    }
    env = dict(ENV_TEMPLATE)
    env.update(
        {
            "ASR_MODEL_SHA256": digests["main"],
            "ASR_PREVIEW_MODEL_ID": "preview-model",
            "ASR_PREVIEW_MODEL_URL": "https://example.invalid/preview.tar.bz2",
            "ASR_PREVIEW_MODEL_SHA256": digests["preview"],
            "ASR_PREVIEW_MODEL_ARCHIVE": "tar.bz2",
            "ASR_PREVIEW_MODEL_STRIP_COMPONENTS": "1",
            "ASR_PREVIEW_MODEL_ENCODER_FILE": "encoder.int8.onnx",
            "ASR_PREVIEW_MODEL_DECODER_FILE": "decoder.int8.onnx",
            "ASR_PREVIEW_MODEL_JOINER_FILE": "joiner.int8.onnx",
            "ASR_PREVIEW_MODEL_TOKENS_FILE": "tokens.txt",
        }
    )
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        source = preview_archive if "preview" in url else main_archive
        target.write_bytes(source.read_bytes())
        return digests["preview" if "preview" in url else "main"]

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0
    assert (dest / "preview" / "encoder.onnx").read_bytes() == b"p-encoder"
    assert (dest / "preview" / "joiner.onnx").read_bytes() == b"p-joiner"
    assert (dest / "preview" / "tokens.txt").read_bytes() == b"p\n"
    assert (dest / "encoder.onnx").read_bytes() != b"p-encoder"
    assert not (dest / "preview" / "_staging").exists()


def test_run_places_both_diarizer_files_under_their_own_names(tmp_path: Path) -> None:
    main_archive = make_archive(tmp_path)
    payloads = {"model.onnx": b"graph", "model.onnx_data": b"weights"}
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
    digests["main"] = hashlib.sha256(main_archive.read_bytes()).hexdigest()
    env = dict(ENV_TEMPLATE)
    env.update(
        {
            "ASR_MODEL_SHA256": digests["main"],
            "ASR_DIARIZER_MODEL_ID": "sortformer",
            "ASR_DIARIZER_MODEL_URL": "https://example.invalid/r/abc/onnx/model.onnx",
            "ASR_DIARIZER_MODEL_SHA256": digests["model.onnx"],
            "ASR_DIARIZER_MODEL_FILE": "onnx/model.onnx",
            "ASR_DIARIZER_DATA_URL": "https://example.invalid/r/abc/onnx/model.onnx_data",
            "ASR_DIARIZER_DATA_SHA256": digests["model.onnx_data"],
            "ASR_DIARIZER_DATA_FILE": "onnx/model.onnx_data",
        }
    )
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        name = url.rsplit("/", 1)[-1]
        data = payloads.get(name, main_archive.read_bytes())
        target.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0
    assert (dest / "diarizer" / "model.onnx").read_bytes() == b"graph"
    assert (dest / "diarizer" / "model.onnx_data").read_bytes() == b"weights"


def test_run_refuses_a_diarizer_whose_data_file_is_not_pinned(tmp_path: Path) -> None:
    main_archive = make_archive(tmp_path)
    env = dict(ENV_TEMPLATE)
    env.update(
        {
            "ASR_MODEL_SHA256": hashlib.sha256(main_archive.read_bytes()).hexdigest(),
            "ASR_DIARIZER_MODEL_URL": "https://example.invalid/model.onnx",
            "ASR_DIARIZER_MODEL_SHA256": hashlib.sha256(b"graph").hexdigest(),
            "ASR_DIARIZER_MODEL_FILE": "model.onnx",
        }
    )
    env_path = write_env(tmp_path / "model.env", env)

    def fake_download(url: str, target: Path) -> str:
        data = b"graph" if url.endswith("model.onnx") else main_archive.read_bytes()
        target.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")]) == 1


FILE_PAYLOADS = {
    "encoder.int8.onnx": b"encoder",
    "decoder.int8.onnx": b"decoder",
    "joiner.int8.onnx": b"joiner",
    "tokens.txt": b"a b c\n",
    "0.wav": b"RIFF" + b"\x00" * 40,
    "encoder.weights": b"weights",
}


def files_env(prefix: str = "ASR_MODEL_", warm: bool = True) -> dict[str, str]:
    """A model pinned file by file: one URL and checksum per file, no archive."""
    env = {
        f"{prefix}ID": "test-model",
        f"{prefix}URL": "",
        f"{prefix}SHA256": "",
        f"{prefix}ARCHIVE": "files",
    }
    for part, name in (
        ("ENCODER", "encoder.int8.onnx"),
        ("DECODER", "decoder.int8.onnx"),
        ("JOINER", "joiner.int8.onnx"),
        ("TOKENS", "tokens.txt"),
    ):
        env[f"{prefix}{part}_FILE"] = name
        env[f"{prefix}{part}_URL"] = f"https://example.invalid/rev/{name}"
        env[f"{prefix}{part}_SHA256"] = hashlib.sha256(FILE_PAYLOADS[name]).hexdigest()
    if warm:
        env[f"{prefix}WARM_WAV_URL"] = "https://example.invalid/rev/test_wavs/0.wav"
        env[f"{prefix}WARM_WAV_SHA256"] = hashlib.sha256(FILE_PAYLOADS["0.wav"]).hexdigest()
    return env


def serve_files(url: str, target: Path) -> str:
    data = FILE_PAYLOADS[url.rsplit("/", 1)[-1]]
    target.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def test_run_lays_out_a_model_pinned_file_by_file_under_the_canonical_names(
    tmp_path: Path,
) -> None:
    """Same layout as an archive model, so the runtime cannot tell the two apart."""
    env_path = write_env(tmp_path / "model.env", files_env())
    dest = tmp_path / "opt-models"
    urls: list[str] = []

    def fake_download(url: str, target: Path) -> str:
        urls.append(url)
        return serve_files(url, target)

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "encoder.onnx").read_bytes() == b"encoder"
    assert (dest / "decoder.onnx").read_bytes() == b"decoder"
    assert (dest / "joiner.onnx").read_bytes() == b"joiner"
    assert (dest / "tokens.txt").read_bytes() == b"a b c\n"
    assert (dest / "test_wavs" / "warm.wav").read_bytes() == FILE_PAYLOADS["0.wav"]
    assert not (dest / "encoder.int8.onnx").exists()
    assert not any(url.endswith(".tar.bz2") for url in urls)


def test_a_model_pinned_file_by_file_needs_no_warm_wav(tmp_path: Path) -> None:
    env_path = write_env(tmp_path / "model.env", files_env(warm=False))
    dest = tmp_path / "opt-models"

    with mock.patch.object(fetch_model, "download", side_effect=serve_files):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "encoder.onnx").is_file()
    assert not (dest / "test_wavs").exists()


def test_a_file_whose_checksum_does_not_match_fails_the_build(tmp_path: Path) -> None:
    env = files_env()
    env["ASR_MODEL_ENCODER_SHA256"] = "0" * 64
    env_path = write_env(tmp_path / "model.env", env)

    with mock.patch.object(fetch_model, "download", side_effect=serve_files):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")]) == 1


def test_a_file_without_a_pinned_checksum_fails_the_build(tmp_path: Path) -> None:
    env = files_env()
    env["ASR_MODEL_TOKENS_SHA256"] = ""
    env_path = write_env(tmp_path / "model.env", env)

    with mock.patch.object(fetch_model, "download", side_effect=serve_files):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")]) == 1


def test_run_places_a_preview_model_pinned_file_by_file(tmp_path: Path) -> None:
    main_archive = make_archive(tmp_path)
    main_digest = hashlib.sha256(main_archive.read_bytes()).hexdigest()
    env = {**ENV_TEMPLATE, "ASR_MODEL_SHA256": main_digest}
    env.update(files_env(prefix="ASR_PREVIEW_MODEL_", warm=False))
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"

    def fake_download(url: str, target: Path) -> str:
        if url.endswith("model.tar.bz2"):
            target.write_bytes(main_archive.read_bytes())
            return main_digest
        return serve_files(url, target)

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "preview" / "encoder.onnx").read_bytes() == b"encoder"
    assert (dest / "preview" / "tokens.txt").read_bytes() == b"a b c\n"
    assert (dest / "test_wavs" / "warm.wav").is_file()  # the authority's, from its archive


def test_a_transducer_pinned_file_by_file_keeps_its_encoder_weights_file_name(
    tmp_path: Path,
) -> None:
    env = files_env(warm=False)
    env["ASR_MODEL_ENCODER_DATA_FILE"] = "encoder.weights"
    env["ASR_MODEL_ENCODER_DATA_URL"] = "https://example.invalid/rev/encoder.weights"
    env["ASR_MODEL_ENCODER_DATA_SHA256"] = hashlib.sha256(b"weights").hexdigest()
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"

    with mock.patch.object(fetch_model, "download", side_effect=serve_files):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "encoder.onnx").read_bytes() == b"encoder"
    assert (dest / "encoder.weights").read_bytes() == b"weights"


def test_a_transducer_pinned_file_by_file_places_its_bpe_vocabulary(tmp_path: Path) -> None:
    """bpe.vocab lands where the offline engine looks for it (asr_server.offline_recognizer)."""
    env = files_env(warm=False)
    env["ASR_MODEL_BPE_VOCAB_FILE"] = "bpe.vocab"
    env["ASR_MODEL_BPE_VOCAB_URL"] = "https://example.invalid/rev/bpe.vocab"
    env["ASR_MODEL_BPE_VOCAB_SHA256"] = hashlib.sha256(b"vocab").hexdigest()
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"
    payloads = {"bpe.vocab": b"vocab"}

    def fake_download(url: str, target: Path) -> str:
        name = url.rsplit("/", 1)[-1]
        if name in payloads:
            target.write_bytes(payloads[name])
            return hashlib.sha256(payloads[name]).hexdigest()
        return serve_files(url, target)

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert (dest / "bpe.vocab").read_bytes() == b"vocab"


def test_a_transducer_without_a_bpe_vocabulary_entry_fetches_none(tmp_path: Path) -> None:
    env = files_env(warm=False)
    env["ASR_MODEL_BPE_VOCAB_FILE"] = ""
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"
    with mock.patch.object(fetch_model, "download", side_effect=serve_files):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0
    assert not (dest / "bpe.vocab").exists()


def test_a_transducer_with_an_empty_encoder_weights_entry_fetches_no_weights_file(
    tmp_path: Path,
) -> None:
    env = files_env(warm=False)
    env["ASR_MODEL_ENCODER_DATA_FILE"] = ""
    env_path = write_env(tmp_path / "model.env", env)
    dest = tmp_path / "opt-models"
    urls: list[str] = []

    def fake_download(url: str, target: Path) -> str:
        urls.append(url)
        return serve_files(url, target)

    with mock.patch.object(fetch_model, "download", side_effect=fake_download):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(dest)]) == 0

    assert len(urls) == 4
    assert not (dest / "encoder.weights").exists()


def test_a_transducer_encoder_weights_file_must_match_its_checksum(tmp_path: Path) -> None:
    env = files_env(warm=False)
    env["ASR_MODEL_ENCODER_DATA_FILE"] = "encoder.weights"
    env["ASR_MODEL_ENCODER_DATA_URL"] = "https://example.invalid/rev/encoder.weights"
    env["ASR_MODEL_ENCODER_DATA_SHA256"] = "0" * 64
    env_path = write_env(tmp_path / "model.env", env)

    with mock.patch.object(fetch_model, "download", side_effect=serve_files):
        assert fetch_model.run(["--env-file", str(env_path), "--dest", str(tmp_path / "d")]) == 1
