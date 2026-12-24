# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the ASR image-source packager (no AWS calls).

This custom resource is the mechanism that makes the model a CloudFormation
parameter, so its two contracts matter: an unverifiable model must NEVER reach an
image build, and the published key must change when (and only when) the selection
changes, because that is what makes CloudFormation rebuild the image.
"""

from __future__ import annotations

import io
import json
import re
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent))

with mock.patch("boto3.client"):
    import index  # noqa: E402

CATALOG = {
    "version": 2,
    "defaultBundleId": "bundle-a",
    "bundles": [
        {
            "id": "bundle-a",
            "status": "vetted",
            "modelId": "model-a",
            "speakerModelId": "spk-a",
            "segmentationModelId": "none",
            "speakerThreshold": 0.4,
            "minSegmentMs": 2500,
            "baselineMemoryMiB": 8192,
            "redistributable": False,
            "licenceSummary": "Example License + CC-BY-4.0",
        },
        {
            "id": "bundle-no-speaker",
            "status": "vetted",
            "modelId": "model-a",
            "speakerModelId": "none",
            "segmentationModelId": "none",
            "minSegmentMs": 2500,
            "baselineMemoryMiB": 8192,
        },
        {
            "id": "bundle-uncalibrated",
            "status": "uncalibrated",
            "modelId": "model-a",
            "speakerModelId": "spk-a",
            "segmentationModelId": "none",
            "minSegmentMs": 2500,
            "baselineMemoryMiB": 8192,
        },
        {
            "id": "bundle-offline",
            "status": "experimental",
            "modelId": "offline-model",
            "speakerModelId": "spk-a",
            "segmentationModelId": "none",
            "baselineMemoryMiB": 8192,
        },
    ],
    "models": [
        {
            "id": "model-a",
            "engine": "streaming",
            "url": "https://example.invalid/model-a.tar.bz2",
            "sha256": "a" * 64,
            "archive": "tar.bz2",
            "stripComponents": 1,
            "files": {
                "encoder": "encoder.int8.onnx",
                "decoder": "decoder.int8.onnx",
                "joiner": "joiner.int8.onnx",
                "tokens": "tokens.txt",
            },
            "license": "Example License",
            "sherpaOnnx": "1.13.4",
            "onnxruntime": "1.27.0",
        },
        {
            "id": "offline-model",
            "engine": "accurate",
            "url": "https://example.invalid/offline.tar.bz2",
            "sha256": "b" * 64,
            "files": {
                "encoder": "e.onnx",
                "decoder": "d.onnx",
                "joiner": "j.onnx",
                "tokens": "t.txt",
            },
            "sherpaOnnx": "1.13.4",
            "onnxruntime": "1.27.0",
        },
    ],
    "speakerModels": [
        {"id": "spk-a", "url": "https://example.invalid/spk.onnx", "sha256": "c" * 64, "license": "CC-BY-4.0"},
        {"id": "none", "url": "", "sha256": "", "license": "n/a"},
    ],
}


def make_source_zip(catalog: dict | None = CATALOG, with_model_env: bool = True) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("Dockerfile", "FROM scratch\n")
        zf.writestr("asr_server/ws_server.py", "# server\n")
        if catalog is not None:
            zf.writestr("catalog.json", json.dumps(catalog))
        if with_model_env:
            zf.writestr("model.env", "ASR_MODEL_ID=stale\n")
    return buffer.getvalue()


def members(zip_bytes: bytes) -> dict[str, str]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        return {name: zf.read(name).decode() for name in zf.namelist()}


def test_resolve_uses_the_catalog_default_when_no_bundle_is_named() -> None:
    selection = index.resolve({}, CATALOG)

    assert selection["bundle"]["id"] == "bundle-a"
    assert selection["model"]["id"] == "model-a"
    assert selection["speaker"]["id"] == "spk-a"
    assert selection["numThreads"] == 4


def test_resolve_refuses_a_catalog_entry_with_no_pinned_checksum() -> None:
    catalog = {
        **CATALOG,
        "bundles": [{**CATALOG["bundles"][0], "modelId": "unpinned"}],
        "models": [{**CATALOG["models"][0], "id": "unpinned", "sha256": ""}],
    }

    with pytest.raises(index.ResolutionError, match="no pinned SHA256"):
        index.resolve({}, catalog)


def test_resolve_refuses_a_catalog_entry_without_pinned_runtime_versions() -> None:
    catalog = {
        **CATALOG,
        "bundles": [{**CATALOG["bundles"][0], "modelId": "loose"}],
        "models": [{**CATALOG["models"][0], "id": "loose", "onnxruntime": ""}],
    }

    with pytest.raises(index.ResolutionError, match="sherpaOnnx and onnxruntime"):
        index.resolve({}, catalog)


def test_resolve_refuses_a_catalog_entry_missing_file_names() -> None:
    catalog = {
        **CATALOG,
        "bundles": [{**CATALOG["bundles"][0], "modelId": "partial"}],
        "models": [
            {**CATALOG["models"][0], "id": "partial", "files": {"encoder": "e.onnx"}},
        ],
    }

    with pytest.raises(index.ResolutionError, match="missing file names"):
        index.resolve({}, catalog)


def test_the_offline_engine_needs_a_vad_to_cut_utterances() -> None:
    """An offline model cannot stream, so without a VAD it cannot decide when an
    utterance ended - an image that could not transcribe at all."""
    with pytest.raises(index.ResolutionError, match="vadModelId"):
        index.resolve({"BundleId": "bundle-offline"}, CATALOG)


def test_a_streaming_bundle_must_not_name_a_vad() -> None:
    """The streaming engine endpoints internally and never loads one, so naming a VAD
    means the bundle was authored against the wrong engine."""
    catalog = {
        **CATALOG,
        "bundles": [{**CATALOG["bundles"][0], "vadModelId": "silero"}],
        "vadModels": [{"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64}],
    }

    with pytest.raises(index.ResolutionError, match="streaming engine endpoints internally"):
        index.resolve({"BundleId": CATALOG["bundles"][0]["id"]}, catalog)


def test_an_unknown_engine_is_refused() -> None:
    broken = json.loads(json.dumps(CATALOG))
    broken["models"][0]["engine"] = "quantum"

    with pytest.raises(index.ResolutionError, match="quantum"):
        index.resolve({"BundleId": "bundle-a"}, broken)


def test_an_offline_bundle_with_a_vad_resolves_and_bakes_it() -> None:
    catalog = {
        **CATALOG,
        "bundles": [{**b, "vadModelId": "silero"} if b["id"] == "bundle-offline" else b
                    for b in CATALOG["bundles"]],
        "vadModels": [
            {"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64,
             "archive": "onnx", "license": "MIT"}
        ],
    }

    selection = index.resolve({"BundleId": "bundle-offline"}, catalog)
    env = index.render_model_env(selection)

    assert selection["model"]["engine"] == "accurate"
    assert "ASR_VAD_MODEL_URL=https://x.invalid/v.onnx" in env
    assert f"ASR_VAD_MODEL_SHA256={'f' * 64}" in env


def test_resolve_rejects_an_unknown_bundle_id() -> None:
    with pytest.raises(index.ResolutionError, match="not in the catalog"):
        index.resolve({"BundleId": "nope"}, CATALOG)


def test_resolve_allows_a_transcription_only_image() -> None:
    selection = index.resolve({"BundleId": "bundle-no-speaker"}, CATALOG)

    assert selection["speaker"]["url"] == ""


SEGMENTATION_CATALOG = {
    **CATALOG,
    "bundles": [
        {**bundle, "segmentationModelId": "seg-a"} for bundle in CATALOG["bundles"]
    ],
    "segmentationModels": [
        {
            "id": "seg-a",
            "url": "https://example.invalid/seg.tar.bz2",
            "sha256": "e" * 64,
            "archive": "tar.bz2",
            "stripComponents": 1,
            "file": "model.onnx",
            "windowSec": 10.0,
            "license": "MIT",
        },
        {"id": "none", "url": "", "sha256": "", "archive": "none", "license": "n/a"},
    ],
}


def test_the_segmentation_model_is_resolved_and_rendered() -> None:
    rendered = index.render_model_env(index.resolve({}, SEGMENTATION_CATALOG))
    values = dict(
        line.split("=", 1) for line in rendered.splitlines() if "=" in line and not line.startswith("#")
    )

    assert values["ASR_SEGMENTATION_MODEL_ID"] == "seg-a"
    assert values["ASR_SEGMENTATION_MODEL_URL"] == "https://example.invalid/seg.tar.bz2"
    assert values["ASR_SEGMENTATION_MODEL_FILE"] == "model.onnx"
    assert values["ASR_SEGMENTATION_MODEL_WINDOW_SEC"] == "10.0"


def test_turn_detection_is_dropped_when_there_is_no_embedder_to_identify_turns() -> None:
    selection = index.resolve({"BundleId": "bundle-no-speaker"}, SEGMENTATION_CATALOG)

    assert selection["segmentation"]["url"] == ""


def test_an_older_catalog_without_segmentation_models_still_resolves() -> None:
    selection = index.resolve({}, CATALOG)

    assert selection["segmentation"]["id"] == "none"
    assert selection["segmentation"]["url"] == ""


def test_build_reports_whether_the_speaker_model_was_measured() -> None:
    """An uncalibrated pairing is what makes the transcriber withhold labels.

    Calibration is a property of the BUNDLE, not of the embedder alone: utterance
    length moves the threshold as much as the model does, so the same embedder can
    be calibrated in one pairing and not in another.
    """
    source = make_source_zip()

    with mock.patch.object(
        index.s3, "get_object", side_effect=lambda **kw: {"Body": io.BytesIO(source)}
    ), mock.patch.object(index.s3, "put_object"):
        properties = {
            "SourceLocation": "artifacts-bucket/prefix/src.zip",
            "DestBucket": "stack-bucket",
        }
        _, measured = index.build(properties)
        _, unmeasured = index.build({**properties, "BundleId": "bundle-uncalibrated"})

    assert measured["SpeakerThreshold"] == "0.4"
    names = {b["id"]: b.get("name", "") for b in CATALOG["bundles"]}
    assert measured["BundleName"] == names[measured["BundleId"]]
    # Blank, not a guess: a wrong threshold fragments or merges speakers, which is
    # worse than the channel labels the transcriber falls back to.
    assert unmeasured["SpeakerThreshold"] == ""


def test_render_model_env_carries_every_value_the_build_reads() -> None:
    rendered = index.render_model_env(index.resolve({}, CATALOG))
    values = dict(
        line.split("=", 1) for line in rendered.splitlines() if "=" in line and not line.startswith("#")
    )

    assert values["ASR_MODEL_ID"] == "model-a"
    assert values["ASR_MODEL_SHA256"] == "a" * 64
    assert values["ASR_MODEL_ENCODER_FILE"] == "encoder.int8.onnx"
    assert values["ASR_SPEAKER_MODEL_URL"] == "https://example.invalid/spk.onnx"
    assert values["SHERPA_ONNX_VERSION"] == "1.13.4"
    assert values["ONNXRUNTIME_VERSION"] == "1.27.0"


def test_rewrite_zip_replaces_model_env_and_keeps_everything_else() -> None:
    rewritten = index.rewrite_zip(make_source_zip(), "ASR_MODEL_ID=fresh\n")
    contents = members(rewritten)

    assert contents["model.env"] == "ASR_MODEL_ID=fresh\n"
    assert contents["Dockerfile"] == "FROM scratch\n"
    assert contents["asr_server/ws_server.py"] == "# server\n"
    # Exactly one model.env, not two.
    with zipfile.ZipFile(io.BytesIO(rewritten)) as zf:
        assert zf.namelist().count("model.env") == 1


def test_rewrite_zip_refuses_a_source_without_a_catalog() -> None:
    with pytest.raises(index.ResolutionError, match="catalog.json is missing"):
        index.rewrite_zip(make_source_zip(catalog=None), "x=1\n")


def test_build_publishes_a_key_derived_from_the_selection() -> None:
    source = make_source_zip()
    uploads: list[dict] = []

    def fake_get_object(Bucket: str, Key: str) -> dict:  # noqa: N803 - boto3 kwargs
        return {"Body": io.BytesIO(source)}

    with mock.patch.object(index.s3, "get_object", side_effect=fake_get_object), mock.patch.object(
        index.s3, "put_object", side_effect=lambda **kw: uploads.append(kw)
    ):
        properties = {
            "SourceLocation": "artifacts-bucket/prefix/asr-microvm-src-abc.zip",
            "DestBucket": "stack-bucket",
            "DestPrefix": "image-source",
        }
        first_key, data = index.build(properties)
        second_key, _ = index.build(properties)
        changed_key, changed_data = index.build(
            {**properties, "BundleId": "bundle-no-speaker"}
        )

    assert first_key.startswith("image-source/asr-microvm-src-")
    assert first_key.endswith(".zip")
    # Same selection, same key: no needless image rebuild.
    assert second_key == first_key
    # Different selection, different key: CodeArtifact.Uri changes and the image
    # is rebuilt.
    assert changed_key != first_key

    assert data["SourceUri"] == f"s3://stack-bucket/{first_key}"
    assert data["SourceLocation"] == f"stack-bucket/{first_key}"
    assert data["ModelId"] == "model-a"
    assert data["DiarizationAvailable"] == "true"
    assert changed_data["DiarizationAvailable"] == "false"
    assert uploads[0]["Bucket"] == "stack-bucket"
    assert "model.env" in members(uploads[0]["Body"])


def _build_key(source: bytes, source_location: str) -> str:
    with mock.patch.object(
        index.s3, "get_object", return_value={"Body": io.BytesIO(source)}
    ), mock.patch.object(index.s3, "put_object"):
        key, _ = index.build({"SourceLocation": source_location, "DestBucket": "stack-bucket"})
    return key


def test_the_key_follows_the_image_files_not_the_published_key() -> None:
    """A publish under a new solution version, with the same files, keeps the image."""
    source = make_source_zip()
    first = _build_key(source, "artifacts/lma/0.4.1/lma-asr-microvm-stack/asr-microvm-src-a.zip")
    second = _build_key(source, "artifacts/lma/0.4.2/lma-asr-microvm-stack/asr-microvm-src-b.zip")

    assert second == first


def test_the_key_ignores_zip_timestamps() -> None:
    def zipped(date_time: tuple) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            for name, text in members(make_source_zip()).items():
                zf.writestr(zipfile.ZipInfo(name, date_time=date_time), text)
        return buffer.getvalue()

    older = _build_key(zipped((2026, 1, 1, 0, 0, 0)), "artifacts/src.zip")
    newer = _build_key(zipped((2026, 11, 30, 12, 0, 0)), "artifacts/src.zip")

    assert newer == older


def test_the_key_follows_only_the_executable_bits_of_file_modes() -> None:
    def zipped(mode: int) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            for name, text in members(make_source_zip()).items():
                info = zipfile.ZipInfo(name)
                info.external_attr = mode << 16
                zf.writestr(info, text)
        return buffer.getvalue()

    key_644 = _build_key(zipped(0o644), "artifacts/src.zip")
    assert _build_key(zipped(0o664), "artifacts/src.zip") == key_644
    assert _build_key(zipped(0o755), "artifacts/src.zip") != key_644


def test_a_change_to_an_image_file_moves_the_key() -> None:
    source = make_source_zip()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, text in members(source).items():
            if name == "asr_server/ws_server.py":
                text += "# changed\n"
            zf.writestr(name, text)

    assert _build_key(buffer.getvalue(), "artifacts/src.zip") != _build_key(
        source, "artifacts/src.zip"
    )


def test_a_memory_disagreement_with_the_stack_fails_loudly() -> None:
    """The template carries its own copy of the bundle's memory.

    MinimumMemoryInMiB needs a CloudFormation-typed number and a Mapping cannot be
    keyed on a value a custom resource resolved, so the figure is duplicated. If the
    two ever drift the MicroVM would be sized for one bundle and its inference
    threaded for another, which is exactly the kind of mismatch that shows up as
    unexplained slowness rather than an error.
    """
    with pytest.raises(index.ResolutionError, match="template.yaml"):
        index.resolve({"BundleId": "bundle-a", "BaselineMemoryMiB": "16384"}, CATALOG)


def test_a_matching_memory_is_accepted() -> None:
    selection = index.resolve({"BundleId": "bundle-a", "BaselineMemoryMiB": "8192"}, CATALOG)

    assert selection["memoryMiB"] == 8192


@pytest.mark.parametrize(("memory", "threads"), [(2048, 1), (4096, 2), (8192, 4)])
def test_threads_track_the_two_gib_per_vcpu_ratio(memory: int, threads: int) -> None:
    # Only sizes the base image actually supports: 8192 is the ceiling, so a case for
    # 16384 would assert a thread count for a MicroVM that cannot be created.
    assert memory in index._SUPPORTED_MEMORY_MIB
    assert index._threads_for(memory) == threads


def test_a_calibrated_bundle_bakes_its_operating_point() -> None:
    """The whole point of bundles: no stack parameter needed to get it right.

    The CloudFormation default used to be 0.2 while the catalog's measured value for
    the default embedder was 0.4, and nothing reconciled them — the deployment ran
    at 0.2 and merged two speakers on a live meeting.
    """
    env = index.render_model_env(index.resolve({"BundleId": "bundle-a"}, CATALOG))

    assert "ASR_SPEAKER_THRESHOLD=0.4" in env
    assert "ASR_MIN_SEGMENT_MS=2500" in env
    assert "ASR_BUNDLE_ID=bundle-a" in env


def test_an_uncalibrated_bundle_bakes_a_blank_threshold() -> None:
    env = index.render_model_env(index.resolve({"BundleId": "bundle-uncalibrated"}, CATALOG))
    values = dict(
        line.split("=", 1)
        for line in env.splitlines()
        if "=" in line and not line.startswith("#")
    )

    assert values["ASR_SPEAKER_THRESHOLD"] == ""


def test_build_rejects_a_malformed_source_location() -> None:
    with pytest.raises(index.ResolutionError, match="bucket/key"):
        index.build({"SourceLocation": "just-a-bucket", "DestBucket": "b"})


_DELETE_EVENT = {
    "RequestType": "Delete",
    "PhysicalResourceId": "image-source/asr-microvm-src-abc.zip",
    "ResourceProperties": {"DestBucket": "stack-bucket"},
    "StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/s/1",
    "RequestId": "r",
    "LogicalResourceId": "l",
    "ResponseURL": "https://example.invalid/cfn",
}
_PAGE = {
    "Versions": [
        {"Key": "image-source/asr-microvm-src-abc.zip", "VersionId": "v1"},
        {"Key": "image-source/asr-microvm-src-old.zip", "VersionId": "v2"},
    ],
    "DeleteMarkers": [{"Key": "image-source/asr-microvm-src-old.zip", "VersionId": "m1"}],
}


def _paginator(pages):
    return mock.Mock(paginate=mock.Mock(return_value=pages))


def test_a_stack_delete_empties_every_version_and_delete_marker() -> None:
    # Live: 28 rebuilds left 28 zips and 28 delete markers in the versioned bucket,
    # and the stack delete failed on "bucket is not empty".
    paginator = _paginator([_PAGE])
    with mock.patch.object(
        index.cloudformation,
        "describe_stacks",
        return_value={"Stacks": [{"StackStatus": "DELETE_IN_PROGRESS"}]},
    ), mock.patch.object(index.s3, "get_paginator", return_value=paginator), mock.patch.object(
        index.s3, "delete_objects"
    ) as delete, mock.patch.object(index.cfn_response, "send") as send:
        index.lambda_handler(_DELETE_EVENT, mock.Mock(log_stream_name="stream"))

    paginator.paginate.assert_called_once_with(Bucket="stack-bucket")
    deleted = delete.call_args.kwargs["Delete"]["Objects"]
    assert {(o["Key"], o["VersionId"]) for o in deleted} == {
        ("image-source/asr-microvm-src-abc.zip", "v1"),
        ("image-source/asr-microvm-src-old.zip", "v2"),
        ("image-source/asr-microvm-src-old.zip", "m1"),
    }
    assert send.call_args[0][2] == index.cfn_response.SUCCESS


def test_a_replacement_during_an_update_removes_only_its_own_key() -> None:
    paginator = _paginator([{"Versions": [_PAGE["Versions"][0]]}])
    with mock.patch.object(
        index.cloudformation,
        "describe_stacks",
        return_value={"Stacks": [{"StackStatus": "UPDATE_IN_PROGRESS"}]},
    ), mock.patch.object(index.s3, "get_paginator", return_value=paginator), mock.patch.object(
        index.s3, "delete_objects"
    ) as delete, mock.patch.object(index.cfn_response, "send") as send:
        index.lambda_handler(_DELETE_EVENT, mock.Mock(log_stream_name="stream"))

    paginator.paginate.assert_called_once_with(
        Bucket="stack-bucket", Prefix="image-source/asr-microvm-src-abc.zip"
    )
    assert delete.call_args.kwargs["Delete"]["Objects"] == [
        {"Key": "image-source/asr-microvm-src-abc.zip", "VersionId": "v1"}
    ]
    assert send.call_args[0][2] == index.cfn_response.SUCCESS


def test_a_failing_cleanup_never_blocks_the_delete() -> None:
    with mock.patch.object(
        index.cloudformation, "describe_stacks", side_effect=RuntimeError("denied")
    ), mock.patch.object(
        index.s3, "get_paginator", side_effect=RuntimeError("s3 down")
    ), mock.patch.object(index.cfn_response, "send") as send:
        index.lambda_handler(_DELETE_EVENT, mock.Mock(log_stream_name="stream"))

    assert send.call_args[0][2] == index.cfn_response.SUCCESS


def test_the_shipped_catalog_resolves_with_the_stack_defaults() -> None:
    """Guards the catalog that actually ships, not just the fixture above.

    A malformed or under-specified entry here would only surface as a failed image
    build minutes into a deployment.
    """
    catalog = json.loads((Path(__file__).parents[2] / "source" / "catalog.json").read_text())

    default = index.resolve({}, catalog)
    assert default["bundle"]["id"] == catalog["defaultBundleId"]
    assert default["model"]["id"] == default["bundle"]["modelId"]
    assert default["speaker"]["id"] == default["bundle"]["speakerModelId"]

    rendered = index.render_model_env(default)
    for key in (
        # An archive pins one URL and checksum; a model pinned file by file, one per file.
        *_model_source_keys(default["model"]),
        "ASR_MODEL_ENCODER_FILE",
        "ASR_MODEL_DECODER_FILE",
        "ASR_MODEL_JOINER_FILE",
        "ASR_MODEL_TOKENS_FILE",
        "SHERPA_ONNX_VERSION",
        "ONNXRUNTIME_VERSION",
    ):
        line = next(one for one in rendered.splitlines() if one.startswith(f"{key}="))
        assert line.split("=", 1)[1], f"{key} is empty in the shipped catalog"

    # Every shipped bundle, not just the default, must resolve and render. A bundle
    # naming a model id that does not exist would only surface as a failed image
    # build minutes into a deployment.
    for bundle in catalog["bundles"]:
        index.render_model_env(index.resolve({"BundleId": bundle["id"]}, catalog))


def test_every_shipped_bundle_is_selectable_from_the_template() -> None:
    """The catalog and the template's AllowedValues must agree.

    A bundle present in one but not the other is either unselectable or a deploy-time
    parameter-validation failure, and neither shows up until someone tries it.
    """
    catalog = json.loads(
        (Path(__file__).resolve().parents[2] / "source" / "catalog.json").read_text()
    )
    template = (Path(__file__).resolve().parents[2] / "template.yaml").read_text()

    block = template.split("  AsrModelBundle:", 1)[1].split("Description:", 1)[0]
    allowed = {
        line.strip().removeprefix("- ")
        for line in block.splitlines()
        if line.strip().startswith("- ")
    }

    assert allowed == {bundle["id"] for bundle in catalog["bundles"]}
    assert catalog["defaultBundleId"] in allowed


def test_the_template_memory_mapping_matches_every_bundle() -> None:
    """Guards the duplication that MinimumMemoryInMiB forces.

    The resolver refuses a mismatch at deploy time; this catches it at commit time.
    """
    root = Path(__file__).resolve().parents[2]
    catalog = json.loads((root / "source" / "catalog.json").read_text())
    template = (root / "template.yaml").read_text()

    mapping = template.split("  BundleMemory:", 1)[1].split("\nResources:", 1)[0]
    mapped = {
        name: int(mib)
        for name, mib in re.findall(r"^\s{4}([\w.+-]+):\n\s{6}MiB:\s*(\d+)", mapping, re.M)
    }

    assert mapped == {
        bundle["id"]: bundle.get("baselineMemoryMiB", 8192) for bundle in catalog["bundles"]
    }


def test_the_shipped_source_zip_layout_survives_the_rewrite() -> None:
    """The real image build context, rewritten, still has what the build reads."""
    source_dir = Path(__file__).parents[2] / "source"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name in ("Dockerfile", "catalog.json", "model.env", "scripts/fetch_model.py"):
            zf.write(source_dir / name, name)

    rewritten = index.rewrite_zip(buffer.getvalue(), "ASR_MODEL_ID=fresh\n")
    contents = members(rewritten)

    # CreateMicrovmImage needs the Dockerfile at the zip ROOT.
    assert "Dockerfile" in contents
    assert contents["model.env"] == "ASR_MODEL_ID=fresh\n"
    assert "scripts/fetch_model.py" in contents


def test_a_failed_build_reports_failed_to_cloudformation() -> None:
    event = {
        "RequestType": "Create",
        "ResourceProperties": {"SourceLocation": "bad", "DestBucket": "b"},
        "StackId": "s",
        "RequestId": "r",
        "LogicalResourceId": "l",
        "ResponseURL": "https://example.invalid/cfn",
    }
    with mock.patch.object(index.cfn_response, "send") as send:
        index.lambda_handler(event, mock.Mock(log_stream_name="stream"))

    assert send.call_args[0][2] == index.cfn_response.FAILED


def test_every_shipped_bundle_asks_for_a_memory_size_the_service_supports() -> None:
    """CreateMicrovmImage rejects anything outside its list, minutes into an update.

    A bundle shipped at 16384 MiB because the parameter it replaced offered that value;
    the base image does not, so the stack update failed at AsrMicrovmImage after the
    image source had already been republished.
    """
    catalog = json.loads(
        (Path(__file__).resolve().parents[2] / "source" / "catalog.json").read_text()
    )

    unsupported = {
        bundle["id"]: bundle["baselineMemoryMiB"]
        for bundle in catalog["bundles"]
        if bundle.get("baselineMemoryMiB", 8192) not in index._SUPPORTED_MEMORY_MIB
    }
    assert unsupported == {}


def test_an_unsupported_memory_size_is_refused_before_the_image_build() -> None:
    catalog = {**CATALOG, "bundles": [{**CATALOG["bundles"][0], "baselineMemoryMiB": 16384}]}

    with pytest.raises(index.ResolutionError, match="does not support"):
        index.resolve({"BundleId": CATALOG["bundles"][0]["id"]}, catalog)


def test_every_supported_memory_size_maps_to_a_thread_count() -> None:
    for memory in index._SUPPORTED_MEMORY_MIB:
        assert index._threads_for(memory) >= 1


def test_model_env_sets_the_variable_the_runtime_actually_reads() -> None:
    """The runtime selects its engine from $ASR_ENGINE, not $ASR_MODEL_ENGINE.

    Writing only the descriptive name meant an offline bundle still warmed the
    streaming recognizer, and the image build died loading offline weights with
    "'window_size' does not exist in the metadata". The offline engine could never
    have worked, and the failure arrived as an unexplained "did not stabilize".
    """
    catalog = {
        **CATALOG,
        "bundles": [{**b, "vadModelId": "silero"} if b["id"] == "bundle-offline" else b
                    for b in CATALOG["bundles"]],
        "vadModels": [
            {"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64,
             "archive": "onnx", "license": "MIT"}
        ],
    }

    env = index.render_model_env(index.resolve({"BundleId": "bundle-offline"}, catalog))
    values = dict(
        line.split("=", 1)
        for line in env.splitlines()
        if "=" in line and not line.startswith("#")
    )

    assert values["ASR_ENGINE"] == "accurate"
    assert values["ASR_MODEL_ENGINE"] == "accurate"


def test_a_streaming_bundle_sets_the_streaming_engine() -> None:
    env = index.render_model_env(index.resolve({"BundleId": "bundle-a"}, CATALOG))

    assert "ASR_ENGINE=streaming" in env


def test_every_shipped_bundle_names_the_engine_its_model_uses() -> None:
    """Guards the pairing across the whole shipped catalog, not just a fixture."""
    catalog = json.loads(
        (Path(__file__).resolve().parents[2] / "source" / "catalog.json").read_text()
    )

    for bundle in catalog["bundles"]:
        selection = index.resolve({"BundleId": bundle["id"]}, catalog)
        engine = selection["model"].get("engine", "streaming")
        rendered = index.render_model_env(selection)
        assert f"ASR_MODEL_ENGINE={engine}" in rendered
        expected = "two_pass" if bundle.get("previewModelId") else engine
        assert f"ASR_ENGINE={expected}\n" in rendered + "\n"


def _catalog_with_qwen(engine: str = "accurate") -> dict:
    catalog = json.loads(json.dumps(CATALOG))
    catalog["models"].append(
        {
            **catalog["models"][1],
            "id": "qwen",
            "engine": engine,
            "modelKind": "qwen3_asr",
            "files": {
                "conv_frontend": "conv_frontend.onnx",
                "encoder": "encoder.int8.onnx",
                "decoder": "decoder.int8.onnx",
                "tokenizer": "tokenizer",
            },
        }
    )
    offline = next(b for b in catalog["bundles"] if b["id"] == "bundle-offline")
    catalog["bundles"].append(
        {**offline, "id": "bundle-qwen", "modelId": "qwen", "vadModelId": "silero"}
    )
    catalog["vadModels"] = [
        {"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64}
    ]
    return catalog


def test_a_qwen3_asr_model_declares_its_own_file_set() -> None:
    selection = index.resolve({"BundleId": "bundle-qwen"}, _catalog_with_qwen())
    rendered = index.render_model_env(selection)
    values = dict(
        line.split("=", 1)
        for line in rendered.splitlines()
        if "=" in line and not line.startswith("#")
    )

    assert values["ASR_MODEL_KIND"] == "qwen3_asr"
    assert values["ASR_MODEL_CONV_FRONTEND_FILE"] == "conv_frontend.onnx"
    assert values["ASR_MODEL_TOKENIZER_FILE"] == "tokenizer"
    assert values["ASR_MODEL_JOINER_FILE"] == ""
    assert values["ASR_MODEL_TOKENS_FILE"] == ""


def test_a_qwen3_asr_model_needs_its_tokenizer_and_cannot_stream() -> None:
    incomplete = _catalog_with_qwen()
    del incomplete["models"][-1]["files"]["tokenizer"]
    with pytest.raises(index.ResolutionError, match="missing file names"):
        index.resolve({"BundleId": "bundle-qwen"}, incomplete)

    with pytest.raises(index.ResolutionError, match="cannot stream"):
        index.resolve({"BundleId": "bundle-qwen"}, _catalog_with_qwen(engine="streaming"))


def _catalog_with_cohere(engine: str = "accurate") -> dict:
    catalog = json.loads(json.dumps(CATALOG))
    catalog["models"].append(
        {
            **catalog["models"][1],
            "id": "cohere",
            "engine": engine,
            "modelKind": "cohere_transcribe",
            "decodeLanguage": "en",
            "files": {
                "encoder": "encoder.int8.onnx",
                "encoder_data": "encoder.int8.onnx.data",
                "decoder": "decoder.int8.onnx",
                "tokens": "tokens.txt",
            },
        }
    )
    offline = next(b for b in catalog["bundles"] if b["id"] == "bundle-offline")
    catalog["bundles"].append(
        {**offline, "id": "bundle-cohere", "modelId": "cohere", "vadModelId": "silero"}
    )
    catalog["vadModels"] = [
        {"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64}
    ]
    return catalog


def test_a_cohere_transcribe_model_declares_its_data_file_and_language() -> None:
    selection = index.resolve({"BundleId": "bundle-cohere"}, _catalog_with_cohere())
    rendered = index.render_model_env(selection)
    values = dict(
        line.split("=", 1)
        for line in rendered.splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert values["ASR_MODEL_KIND"] == "cohere_transcribe"
    assert values["ASR_MODEL_ENCODER_DATA_FILE"] == "encoder.int8.onnx.data"
    assert values["ASR_MODEL_LANGUAGE"] == "en"
    assert values["ASR_MODEL_JOINER_FILE"] == ""


def test_a_cohere_transcribe_model_needs_its_data_file_and_cannot_stream() -> None:
    incomplete = _catalog_with_cohere()
    del incomplete["models"][-1]["files"]["encoder_data"]
    with pytest.raises(index.ResolutionError, match="missing file names"):
        index.resolve({"BundleId": "bundle-cohere"}, incomplete)
    with pytest.raises(index.ResolutionError, match="cannot stream"):
        index.resolve({"BundleId": "bundle-cohere"}, _catalog_with_cohere(engine="streaming"))


def _catalog_with_preview(main_engine: str = "accurate", preview_engine: str = "streaming") -> dict:
    catalog = json.loads(json.dumps(CATALOG))
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["engine"] = main_engine
    preview_model = next(m for m in catalog["models"] if m["id"] == "model-a")
    preview_model["engine"] = preview_engine
    offline = next(b for b in catalog["bundles"] if b["id"] == "bundle-offline")
    offline["vadModelId"] = "silero"
    catalog["bundles"].append(
        {
            **offline,
            "id": "bundle-two-pass",
            "previewModelId": "model-a",
            "vadModelId": "none" if main_engine == "streaming" else "silero",
        }
    )
    catalog["vadModels"] = [
        {"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64}
    ]
    return catalog


def test_a_two_pass_bundle_selects_the_two_pass_engine_and_names_its_preview() -> None:
    selection = index.resolve({"BundleId": "bundle-two-pass"}, _catalog_with_preview())
    rendered = index.render_model_env(selection)
    values = dict(
        line.split("=", 1)
        for line in rendered.splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert values["ASR_ENGINE"] == "two_pass"
    assert values["ASR_MODEL_ENGINE"] == "accurate"
    assert values["ASR_PREVIEW_MODEL_ID"] == "model-a"
    assert values["ASR_PREVIEW_MODEL_ENCODER_FILE"] == "encoder.int8.onnx"
    assert values["ASR_PREVIEW_MODEL_SHA256"] == "a" * 64


def test_a_bundle_without_a_preview_renders_empty_preview_entries() -> None:
    selection = index.resolve({"BundleId": "bundle-offline"}, _catalog_with_preview())
    rendered = index.render_model_env(selection)
    values = dict(
        line.split("=", 1)
        for line in rendered.splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert values["ASR_ENGINE"] == "accurate"
    assert values["ASR_PREVIEW_MODEL_ID"] == ""
    assert values["ASR_PREVIEW_MODEL_URL"] == ""


def test_a_preview_needs_an_offline_authority_and_a_streaming_transducer() -> None:
    with pytest.raises(index.ResolutionError, match="only an offline"):
        index.resolve({"BundleId": "bundle-two-pass"}, _catalog_with_preview(main_engine="streaming"))
    with pytest.raises(index.ResolutionError, match="streaming transducer"):
        index.resolve({"BundleId": "bundle-two-pass"}, _catalog_with_preview(preview_engine="accurate"))


def _catalog_with_diarizer(
    engine: str = "accurate", speaker: str = "none", kind: str = "sortformer"
) -> dict:
    catalog = json.loads(json.dumps(CATALOG))
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["engine"] = engine
    offline = next(b for b in catalog["bundles"] if b["id"] == "bundle-offline")
    offline["vadModelId"] = "silero"
    catalog["bundles"].append(
        {
            **offline,
            "id": "bundle-sortformer",
            "speakerModelId": speaker,
            "diarizerModelId": "sortformer",
            "vadModelId": "none" if engine == "streaming" else "silero",
        }
    )
    catalog["vadModels"] = [
        {"id": "silero", "url": "https://x.invalid/v.onnx", "sha256": "f" * 64}
    ]
    catalog["diarizerModels"] = [
        {
            "id": "sortformer",
            "kind": kind,
            "license": "OpenMDW-1.1",
            "files": {
                "model": {
                    "path": "onnx/model.onnx",
                    "url": "https://x.invalid/m.onnx",
                    "sha256": "d" * 64,
                },
                "data": {
                    "path": "onnx/model.onnx_data",
                    "url": "https://x.invalid/m.data",
                    "sha256": "e" * 64,
                },
            },
        }
    ]
    return catalog


def _env_values(selection: dict) -> dict:
    return dict(
        line.split("=", 1)
        for line in index.render_model_env(selection).splitlines()
        if "=" in line and not line.startswith("#")
    )


def test_a_diarizer_bundle_bakes_both_pinned_files_and_its_kind() -> None:
    values = _env_values(index.resolve({"BundleId": "bundle-sortformer"}, _catalog_with_diarizer()))
    assert values["ASR_DIARIZER_KIND"] == "sortformer"
    assert values["ASR_DIARIZER_MODEL_FILE"] == "onnx/model.onnx"
    assert values["ASR_DIARIZER_DATA_SHA256"] == "e" * 64
    assert values["ASR_SPEAKER_MODEL_URL"] == ""


def test_a_bundle_without_a_diarizer_renders_empty_diarizer_entries() -> None:
    values = _env_values(index.resolve({"BundleId": "bundle-offline"}, _catalog_with_diarizer()))
    assert values["ASR_DIARIZER_KIND"] == ""
    assert values["ASR_DIARIZER_MODEL_URL"] == ""


def test_a_diarizer_needs_an_offline_model_no_speaker_model_and_a_known_kind() -> None:
    with pytest.raises(index.ResolutionError, match="offline"):
        index.resolve(
            {"BundleId": "bundle-sortformer"}, _catalog_with_diarizer(engine="streaming")
        )
    with pytest.raises(index.ResolutionError, match="one or the other"):
        index.resolve(
            {"BundleId": "bundle-sortformer"}, _catalog_with_diarizer(speaker="spk-a")
        )
    with pytest.raises(index.ResolutionError, match="supports 'sortformer'"):
        index.resolve(
            {"BundleId": "bundle-sortformer"}, _catalog_with_diarizer(kind="pyannote")
        )


def test_a_diarizer_file_without_a_checksum_is_refused() -> None:
    catalog = _catalog_with_diarizer()
    del catalog["diarizerModels"][0]["files"]["data"]["sha256"]
    with pytest.raises(index.ResolutionError, match="data file is missing"):
        index.resolve({"BundleId": "bundle-sortformer"}, catalog)


def test_a_diarizer_bundle_reports_speaker_labels_as_available() -> None:
    source = make_source_zip(_catalog_with_diarizer())
    with mock.patch.object(
        index.s3, "get_object", side_effect=lambda **kw: {"Body": io.BytesIO(source)}
    ), mock.patch.object(index.s3, "put_object"):
        properties = {"SourceLocation": "artifacts/src.zip", "DestBucket": "stack-bucket"}
        _, sortformer = index.build({**properties, "BundleId": "bundle-sortformer"})
        _, plain = index.build({**properties, "BundleId": "bundle-no-speaker"})

    assert sortformer["DiarizationAvailable"] == "true"
    assert sortformer["DiarizerModelId"] == "sortformer"
    assert plain["DiarizationAvailable"] == "false"


def test_a_preview_pinned_to_another_runtime_is_refused() -> None:
    catalog = _catalog_with_preview()
    preview = next(m for m in catalog["models"] if m["id"] == "model-a")
    preview["onnxruntime"] = "9.9.9"
    with pytest.raises(index.ResolutionError, match="pins onnxruntime"):
        index.resolve({"BundleId": "bundle-two-pass"}, catalog)


def test_a_two_pass_bundle_reports_the_two_pass_engine() -> None:
    source = make_source_zip(_catalog_with_preview())
    with mock.patch.object(
        index.s3, "get_object", side_effect=lambda **kw: {"Body": io.BytesIO(source)}
    ), mock.patch.object(index.s3, "put_object"):
        properties = {"SourceLocation": "artifacts/src.zip", "DestBucket": "stack-bucket"}
        _, two_pass = index.build({**properties, "BundleId": "bundle-two-pass"})
        _, offline = index.build({**properties, "BundleId": "bundle-offline"})

    assert two_pass["AsrEngine"] == "two_pass"
    assert offline["AsrEngine"] == "accurate"


def _model_source_keys(model: dict) -> tuple[str, ...]:
    """The model.env keys that must be non-empty for ``model``'s weights to be pinned."""
    if model.get("archive") == index.FILES_ARCHIVE:
        return tuple(
            f"ASR_MODEL_{part}_{field}"
            for part in ("ENCODER", "DECODER", "JOINER", "TOKENS")
            for field in ("URL", "SHA256")
        )
    return ("ASR_MODEL_URL", "ASR_MODEL_SHA256")


def _files_pinned(name: str, digit: str) -> dict:
    return {"path": name, "url": f"https://x.invalid/rev/{name}", "sha256": digit * 64}


def _catalog_with_files_model(preview_files: bool = False) -> dict:
    """The offline model pinned file by file, as a host serving fixed revisions allows."""
    catalog = _catalog_with_preview()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    for key in ("url", "sha256"):
        main.pop(key)
    main["archive"] = "files"
    main["files"] = {
        "encoder": _files_pinned("e.onnx", "1"),
        "decoder": _files_pinned("d.onnx", "2"),
        "joiner": _files_pinned("j.onnx", "3"),
        "tokens": _files_pinned("t.txt", "4"),
    }
    main["warmWav"] = {"url": "https://x.invalid/rev/0.wav", "sha256": "5" * 64}
    if preview_files:
        preview = next(m for m in catalog["models"] if m["id"] == "model-a")
        for key in ("url", "sha256"):
            preview.pop(key)
        preview["archive"] = "files"
        preview["files"] = {
            key: _files_pinned(name, "6") for key, name in preview["files"].items()
        }
    return catalog


def test_a_model_pinned_file_by_file_renders_one_url_and_checksum_per_file() -> None:
    values = _env_values(index.resolve({"BundleId": "bundle-offline"}, _catalog_with_files_model()))

    assert values["ASR_MODEL_ARCHIVE"] == "files"
    assert values["ASR_MODEL_URL"] == ""
    # The in-archive names still reach the image, so the runtime layout is unchanged.
    assert values["ASR_MODEL_ENCODER_FILE"] == "e.onnx"
    assert values["ASR_MODEL_TOKENS_FILE"] == "t.txt"
    assert values["ASR_MODEL_ENCODER_URL"] == "https://x.invalid/rev/e.onnx"
    assert values["ASR_MODEL_JOINER_SHA256"] == "3" * 64
    assert values["ASR_MODEL_WARM_WAV_SHA256"] == "5" * 64


def test_an_archive_model_renders_no_per_file_entries() -> None:
    """Archive bundles keep their exact model.env, and so their image fingerprint."""
    values = _env_values(index.resolve({"BundleId": "bundle-a"}, CATALOG))

    assert values["ASR_MODEL_URL"] == "https://example.invalid/model-a.tar.bz2"
    assert "ASR_MODEL_ENCODER_URL" not in values
    assert "ASR_MODEL_WARM_WAV_URL" not in values


def test_a_preview_model_can_be_pinned_file_by_file() -> None:
    catalog = _catalog_with_files_model(preview_files=True)
    values = _env_values(index.resolve({"BundleId": "bundle-two-pass"}, catalog))

    assert values["ASR_PREVIEW_MODEL_ARCHIVE"] == "files"
    assert values["ASR_PREVIEW_MODEL_ENCODER_FILE"] == "encoder.int8.onnx"
    assert values["ASR_PREVIEW_MODEL_TOKENS_URL"] == "https://x.invalid/rev/tokens.txt"


def test_a_file_pinned_model_requires_a_checksum_for_every_file() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    del main["files"]["joiner"]["sha256"]
    with pytest.raises(index.ResolutionError, match="joiner file is missing"):
        index.resolve({"BundleId": "bundle-offline"}, catalog)


def test_a_file_pinned_model_rejects_a_bare_file_name() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["files"]["tokens"] = "t.txt"
    with pytest.raises(index.ResolutionError, match="path, url and sha256"):
        index.resolve({"BundleId": "bundle-offline"}, catalog)


def test_a_file_pinned_warm_wav_requires_a_checksum() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["warmWav"] = {"url": "https://x.invalid/rev/0.wav"}
    with pytest.raises(index.ResolutionError, match="warmWav"):
        index.resolve({"BundleId": "bundle-offline"}, catalog)


def test_a_file_pinned_preview_requires_a_checksum_for_every_file() -> None:
    catalog = _catalog_with_files_model(preview_files=True)
    preview = next(m for m in catalog["models"] if m["id"] == "model-a")
    preview["files"]["decoder"]["sha256"] = ""
    with pytest.raises(index.ResolutionError, match="decoder file is missing"):
        index.resolve({"BundleId": "bundle-two-pass"}, catalog)


def test_a_qwen3_asr_model_must_come_from_an_archive() -> None:
    catalog = _catalog_with_qwen()
    qwen = next(m for m in catalog["models"] if m["id"] == "qwen")
    for key in ("url", "sha256"):
        qwen.pop(key, None)
    qwen["archive"] = "files"
    qwen["files"] = {key: _files_pinned(name, "7") for key, name in qwen["files"].items()}
    with pytest.raises(index.ResolutionError, match="tokenizer directory"):
        index.resolve({"BundleId": "bundle-qwen"}, catalog)


def test_every_shipped_file_pinned_model_names_a_fixed_revision() -> None:
    """A per-file pin is only stable if the URL names a commit, not a branch."""
    catalog = json.loads((Path(__file__).parents[2] / "source" / "catalog.json").read_text())
    pinned = [m for m in catalog["models"] if m.get("archive") == index.FILES_ARCHIVE]
    assert pinned, "expected at least one model pinned file by file"
    for model in pinned:
        sources = [*model["files"].values(), *([model["warmWav"]] if "warmWav" in model else [])]
        for source in sources:
            assert re.search(r"/resolve/[0-9a-f]{40}/", source["url"]), source["url"]
            assert re.fullmatch(r"[0-9a-f]{64}", source["sha256"]), source


def _shipped_catalog() -> dict:
    return json.loads((Path(__file__).parents[2] / "source" / "catalog.json").read_text())


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ({"languages": ["en", "es-ES", "FR"]}, ["en", "es", "fr"]),
        # One baked language is the only one decoded, whatever else the model covers.
        ({"languages": ["en", "fr", "de"], "decodeLanguage": "fr"}, ["fr"]),
        ({"languages": ["multilingual"]}, None),
        ({}, None),
    ],
)
def test_a_models_languages_are_its_listed_base_languages(model: dict, expected) -> None:
    assert index.model_languages(model) == expected


def test_a_two_pass_bundles_languages_are_those_both_models_transcribe() -> None:
    final = {"languages": ["en", "es", "el", "mt"]}
    preview = {"languages": ["en", "es", "ja"]}
    assert index.bundle_languages({"model": final, "preview": preview}) == ["en", "es"]
    assert index.bundle_languages({"model": final, "preview": None}) == ["el", "en", "es", "mt"]


def test_a_model_without_a_language_list_makes_the_bundle_english_only() -> None:
    final = {"languages": ["en", "es"]}
    multilingual = {"languages": ["multilingual"]}
    assert index.bundle_languages({"model": final, "preview": multilingual}) == ["en"]
    assert index.bundle_languages({"model": multilingual}) == ["en"]


def test_build_reports_the_bundles_languages() -> None:
    catalog = json.loads(json.dumps(CATALOG))
    catalog["models"][0]["languages"] = ["fr", "en"]
    zipped = make_source_zip(catalog)
    with mock.patch.object(
        index.s3, "get_object", return_value={"Body": io.BytesIO(zipped)}
    ), mock.patch.object(index.s3, "put_object"):
        _, data = index.build({"SourceLocation": "bucket/key.zip", "DestBucket": "dest"})
    assert data["Languages"] == "en,fr"


def test_the_default_bundle_reports_the_languages_both_its_models_list() -> None:
    selection = index.resolve({}, _shipped_catalog())
    languages = index.bundle_languages(selection)
    assert languages == sorted(
        set(selection["model"]["languages"]) & set(selection["preview"]["languages"])
    )
    for code in ("en", "es", "fr", "de", "it", "pt", "nl"):
        assert code in languages
    # Parakeet v3 lists Greek; the Nemotron 3.5 preview does not, so the bundle does not.
    assert "el" not in languages
    assert "ja" not in languages


def test_the_image_is_given_the_same_language_list_the_stack_reports() -> None:
    """The ASR server names a row's language only from this list (asr_server/language.py)."""
    selection = index.resolve({}, _shipped_catalog())
    rendered = index.render_model_env(selection)
    lines = [line for line in rendered.splitlines() if line.startswith("ASR_BUNDLE_LANGUAGES=")]
    assert lines == [f"ASR_BUNDLE_LANGUAGES={','.join(index.bundle_languages(selection))}"]


def test_a_one_language_bundle_bakes_a_one_language_list() -> None:
    rendered = index.render_model_env(index.resolve({"BundleId": "bundle-a"}, CATALOG))
    assert "ASR_BUNDLE_LANGUAGES=en" in rendered.splitlines()


def test_a_file_pinned_transducer_may_carry_an_encoder_weights_file() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["files"]["encoder_data"] = _files_pinned("encoder.weights", "8")
    values = _env_values(index.resolve({"BundleId": "bundle-offline"}, catalog))

    assert values["ASR_MODEL_ENCODER_DATA_FILE"] == "encoder.weights"
    assert values["ASR_MODEL_ENCODER_DATA_URL"] == "https://x.invalid/rev/encoder.weights"
    assert values["ASR_MODEL_ENCODER_DATA_SHA256"] == "8" * 64


def test_a_file_pinned_transducer_encoder_weights_file_requires_a_checksum() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["files"]["encoder_data"] = {"path": "encoder.weights", "url": "https://x.invalid/w"}
    with pytest.raises(index.ResolutionError, match="encoder_data file is missing"):
        index.resolve({"BundleId": "bundle-offline"}, catalog)


def test_a_file_pinned_transducer_may_carry_its_bpe_vocabulary() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["files"]["bpe_vocab"] = _files_pinned("bpe.vocab", "9")
    values = _env_values(index.resolve({"BundleId": "bundle-offline"}, catalog))

    assert values["ASR_MODEL_BPE_VOCAB_FILE"] == "bpe.vocab"
    assert values["ASR_MODEL_BPE_VOCAB_URL"] == "https://x.invalid/rev/bpe.vocab"
    assert values["ASR_MODEL_BPE_VOCAB_SHA256"] == "9" * 64


def test_a_transducer_bpe_vocabulary_requires_a_checksum() -> None:
    catalog = _catalog_with_files_model()
    main = next(m for m in catalog["models"] if m["id"] == "offline-model")
    main["files"]["bpe_vocab"] = {"path": "bpe.vocab", "url": "https://x.invalid/v"}
    with pytest.raises(index.ResolutionError, match="bpe_vocab file is missing"):
        index.resolve({"BundleId": "bundle-offline"}, catalog)


def test_the_default_bundle_bakes_the_bpe_vocabulary_its_hotwords_need() -> None:
    """The default bundle's final model is decoded with hotwords only with bpe.vocab.

    The vocabulary is pinned at the upstream revision that added it, which is later
    than the weights' revision; its 8,192 pieces match the pinned tokens.txt.
    """
    values = _env_values(index.resolve({}, _shipped_catalog()))
    assert values["ASR_MODEL_BPE_VOCAB_FILE"] == "bpe.vocab"
    assert values["ASR_MODEL_BPE_VOCAB_URL"].endswith(
        "/efc50ef64e15cfa5dbe63839e997725971181cc7/bpe.vocab"
    )
    assert values["ASR_MODEL_BPE_VOCAB_SHA256"] == (
        "41d5e71b3591642eff088151efd7acd4e750124cc0054c8ba9fa3245187a4804"
    )


def test_the_parakeet_v3_bundles_use_the_full_precision_export() -> None:
    catalog = json.loads((Path(__file__).parents[2] / "source" / "catalog.json").read_text())
    v3 = [b for b in catalog["bundles"] if b["id"].startswith("parakeet-tdt-v3")]
    assert v3
    assert {b["modelId"] for b in v3} == {"parakeet-tdt-0.6b-v3"}
