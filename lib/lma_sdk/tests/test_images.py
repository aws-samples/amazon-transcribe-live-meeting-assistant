# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Publish-time image builds: the OCI layout, the cache, the upload and the stamping."""

import io
import json
import tarfile
from pathlib import Path

import pytest
from lma_sdk._core import images

from tests.image_fakes import FakeS3, image_blobs, sha

INDEX = "application/vnd.oci.image.index.v1+json"


def _oci_tar(path: Path, name: str, as_index: bool = False, platforms=("amd64",)) -> str:
    """Write an exported-image tarball; return the digest of its amd64 manifest."""
    members = {}
    manifests = []
    for arch in platforms:
        manifest, blobs = image_blobs(f"{name}-{arch}")
        members.update(blobs)
        manifests.append(
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": sha(manifest),
                "size": len(manifest),
                "platform": {"architecture": arch, "os": "linux"},
            }
        )
    if as_index:
        index_blob = json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": manifests}).encode()
        members[sha(index_blob)] = index_blob
        top = [{"mediaType": INDEX, "digest": sha(index_blob), "size": len(index_blob)}]
    else:
        top = manifests[:1]
    index_json = json.dumps({"schemaVersion": 2, "manifests": top}).encode()
    with tarfile.open(path, "w") as archive:
        def add(name_in_tar, data):
            info = tarfile.TarInfo(name_in_tar)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

        add("oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        add("index.json", index_json)
        for digest, data in members.items():
            add(f"blobs/sha256/{digest[7:]}", data)
    return next((m["digest"] for m in manifests if m["platform"]["architecture"] == "amd64"), "")


def _context(tmp_path, text="FROM scratch\n"):
    context = tmp_path / "ctx"
    (context / "src").mkdir(parents=True)
    (context / "Dockerfile").write_text(text)
    (context / "src" / "app.js").write_text("console.log(1)\n")
    return context


class FakeBuilder:
    """Stands in for docker: answers buildx commands and writes the OCI tarball."""

    def __init__(self, builder_exists=True):
        self.commands = []
        self.builder_exists = builder_exists
        self.fail_build = False

    def __call__(self, argv):
        self.commands.append(list(argv))
        if argv[:3] == ["docker", "buildx", "inspect"] and "--bootstrap" not in argv:
            return (0 if self.builder_exists else 1), ""
        if argv[:3] == ["docker", "buildx", "create"]:
            self.builder_exists = True
            return 0, "created"
        if argv[:3] == ["docker", "buildx", "build"]:
            if self.fail_build:
                return 1, "step 1\nERROR: failed to solve"
            dest = next(a for a in argv if a.startswith("type=oci,dest=")).split("dest=", 1)[1]
            dest = dest.split(",", 1)[0]
            _oci_tar(Path(dest), "built-" + str(len(self.commands)))
            return 0, "done"
        return 0, ""

    def builds(self):
        return [c for c in self.commands if c[:3] == ["docker", "buildx", "build"]]


def test_store_imports_a_single_manifest_tarball(tmp_path):
    digest = _oci_tar(tmp_path / "x.tar", "x")
    store = images.Store(tmp_path / "oci")
    store.init()

    manifest = store.import_oci_tar(tmp_path / "x.tar", "linux/amd64")

    assert manifest.digest == digest
    assert store.complete(digest)
    assert (tmp_path / "oci" / "oci-layout").is_file()


def test_store_picks_the_platform_manifest_from_an_index(tmp_path):
    digest = _oci_tar(tmp_path / "x.tar", "x", as_index=True, platforms=("amd64", "arm64"))
    store = images.Store(tmp_path / "oci")
    store.init()

    assert store.import_oci_tar(tmp_path / "x.tar", "linux/amd64").digest == digest


def test_store_refuses_an_index_without_the_platform(tmp_path):
    _oci_tar(tmp_path / "x.tar", "x", as_index=True, platforms=("arm64",))
    store = images.Store(tmp_path / "oci")
    store.init()

    with pytest.raises(images.ImageBuildError):
        store.import_oci_tar(tmp_path / "x.tar", "linux/amd64")


def test_store_refuses_a_blob_that_does_not_hash_to_its_name(tmp_path):
    store = images.Store(tmp_path / "oci")
    store.init()
    with pytest.raises(images.ImageBuildError):
        store.put("sha256:" + "0" * 64, io.BytesIO(b"other"))


def test_cache_key_follows_the_sources_but_not_their_location(tmp_path):
    context = _context(tmp_path)
    spec = images.ImageSpec("t", context, "linux/amd64")
    key = images.cache_key(spec)

    moved = tmp_path / "elsewhere"
    context.rename(moved)
    assert images.cache_key(images.ImageSpec("t", moved, "linux/amd64")) == key

    (moved / "node_modules").mkdir()
    (moved / "node_modules" / "x.js").write_text("ignored")
    assert images.cache_key(images.ImageSpec("t", moved, "linux/amd64")) == key

    (moved / "src" / "app.js").write_text("console.log(2)\n")
    assert images.cache_key(images.ImageSpec("t", moved, "linux/amd64")) != key
    assert images.cache_key(images.ImageSpec("t", moved, "linux/arm64")) != images.cache_key(
        images.ImageSpec("t", moved, "linux/amd64")
    )
    assert images.cache_key(images.ImageSpec("t", moved, "linux/amd64", build_args={"A": "1"})) != (
        images.cache_key(images.ImageSpec("t", moved, "linux/amd64"))
    )


def test_build_images_builds_once_then_reuses_the_cache(tmp_path):
    context = _context(tmp_path)
    spec = images.ImageSpec("websocket-transcriber", context, "linux/amd64", stacks=("transcriber",))
    builder = FakeBuilder(builder_exists=False)
    layout = tmp_path / "layout"

    first = images.build_images([spec], layout, runner=builder, log=lambda _l: None)
    second = images.build_images([spec], layout, runner=builder, log=lambda _l: None)

    assert len(builder.builds()) == 1
    assert ["docker", "buildx", "create", "--name", "lma-publish", "--driver", "docker-container"] in builder.commands
    assert first == second
    record = first["websocket-transcriber"]
    assert record["platform"] == "linux/amd64" and record["stacks"] == ["transcriber"]
    assert images.Store(layout / "oci").complete(record["digest"])
    command = builder.builds()[0]
    assert command[command.index("--platform") + 1] == "linux/amd64"
    assert "--provenance=false" in command and "--sbom=false" in command
    assert any(a.startswith("type=oci,dest=") and a.endswith("rewrite-timestamp=true") for a in command)
    assert "--no-cache" not in command
    # The exported tarball is not left behind.
    assert not list(layout.glob("lma-image-*"))


@pytest.mark.parametrize("workers", [1, 4])
def test_images_with_the_same_sources_are_built_once(tmp_path, workers):
    """Several functions can share one code directory: one build serves them all,
    and no two builds race to write the same cache record."""
    context = _context(tmp_path)
    specs = [
        images.ImageSpec(name, context, "linux/arm64", stacks=("ai",))
        for name in ("ApiDispatcherFunction", "TranscriberBackendApiFunction", "VirtualParticipantBackendApiFunction")
    ]
    other = images.ImageSpec("other", _context(tmp_path / "o", "FROM scratch\nLABEL x=1\n"), "linux/arm64")
    builder = FakeBuilder()
    layout = tmp_path / "layout"

    records = images.build_images([*specs, other], layout, runner=builder, log=lambda _l: None, workers=workers)

    assert len(builder.builds()) == 2
    assert list(records) == [s.key for s in specs] + ["other"]
    digests = {records[s.key]["digest"] for s in specs}
    assert len(digests) == 1 and records["other"]["digest"] not in digests
    assert [records[s.key]["key"] for s in specs] == [s.key for s in specs]
    assert not list((layout / "cache").glob(".*.tmp"))


def test_no_cache_rebuilds_with_pull(tmp_path):
    context = _context(tmp_path)
    spec = images.ImageSpec("vp", context, "linux/amd64", build_args={"BUILD_SOURCE": "publish"})
    builder = FakeBuilder()
    images.build_images([spec], tmp_path / "layout", runner=builder, log=lambda _l: None)

    images.build_images([spec], tmp_path / "layout", runner=builder, no_cache=True, log=lambda _l: None)

    assert len(builder.builds()) == 2
    command = builder.builds()[1]
    assert "--pull" in command and "--no-cache" in command
    assert "BUILD_SOURCE=publish" in command


def test_a_cache_record_whose_blobs_are_gone_is_rebuilt(tmp_path):
    context = _context(tmp_path)
    spec = images.ImageSpec("vp", context, "linux/amd64")
    builder = FakeBuilder()
    layout = tmp_path / "layout"
    record = images.build_images([spec], layout, runner=builder, log=lambda _l: None)["vp"]
    images.Store(layout / "oci").blob_path(record["digest"]).unlink()

    images.build_images([spec], layout, runner=builder, log=lambda _l: None)

    assert len(builder.builds()) == 2


def test_a_failed_build_names_the_image_and_the_end_of_its_output(tmp_path):
    builder = FakeBuilder()
    builder.fail_build = True

    with pytest.raises(images.ImageBuildError, match="vp.*\n.*failed to solve|failed to solve"):
        images.build_images(
            [images.ImageSpec("vp", _context(tmp_path), "linux/amd64")],
            tmp_path / "layout",
            runner=builder,
            log=lambda _l: None,
        )


def _built_layout(tmp_path):
    builder = FakeBuilder()
    layout = tmp_path / "layout"
    records = images.build_images(
        [images.ImageSpec("websocket-transcriber", _context(tmp_path), "linux/amd64")],
        layout,
        runner=builder,
        log=lambda _l: None,
    )
    return layout, list(records.values())


def test_write_image_list_is_deterministic(tmp_path):
    layout, records = _built_layout(tmp_path)

    path, digest = images.write_image_list(layout, records, "transcriber")
    again, digest_again = images.write_image_list(layout, list(reversed(records)), "transcriber")

    assert path == again == layout / "lists" / "transcriber.json"
    assert digest == digest_again
    document = json.loads(path.read_text())
    assert document["schemaVersion"] == 1 and document["images"] == records


def test_upload_puts_the_blobs_then_the_list_and_skips_what_is_present(tmp_path):
    layout, records = _built_layout(tmp_path)
    path, digest = images.write_image_list(layout, records, "transcriber")
    s3 = FakeS3()

    result = images.upload_layout(s3, "bucket", "lma/0.5.0/images", layout, records, path, digest)

    assert result.manifest_key == f"lma/0.5.0/images/manifests/sha256-{digest}.json"
    assert result.blobs_uploaded == result.blobs_total == 4  # manifest, config, two layers
    writes = [key for op, key in s3.calls if op in ("upload", "put")]
    assert writes[-1] == result.manifest_key
    assert s3.objects[("bucket", result.manifest_key)][1] == {"sha256": digest}
    for record in records:
        assert ("bucket", f"lma/0.5.0/images/blobs/sha256/{record['digest'][7:]}") in s3.objects

    s3.calls.clear()
    again = images.upload_layout(s3, "bucket", "lma/0.5.0/images", layout, records, path, digest)

    assert again.blobs_uploaded == 0 and not again.manifest_uploaded
    assert not [op for op, _ in s3.calls if op in ("upload", "put")]


def test_upload_refuses_a_list_that_does_not_match_its_hash(tmp_path):
    layout, records = _built_layout(tmp_path)
    path, _ = images.write_image_list(layout, records, "transcriber")
    with pytest.raises(images.ImageBuildError):
        images.upload_layout(FakeS3(), "b", "p/images", layout, records, path, "0" * 64)


def test_stamping_replaces_the_digest_tokens_and_refuses_unknown_keys():
    digest = "sha256:" + "a" * 64
    text = "Image: !Sub '${Repo}@<IMAGE_DIGEST:websocket-transcriber>'\n"

    stamped, used = images.stamp_image_digests(text, {"websocket-transcriber": digest})

    assert stamped == f"Image: !Sub '${{Repo}}@{digest}'\n"
    assert used == {"websocket-transcriber"}
    with pytest.raises(images.ImageBuildError, match="virtual-participant"):
        images.stamp_image_digests("<IMAGE_DIGEST:virtual-participant>", {"websocket-transcriber": digest})


def test_unresolved_tokens_are_refused():
    assert images.unresolved_tokens("a <IMAGE_DIGEST:x> b <IMAGES_MANIFEST_KEY_TOKEN> c ${Sub}") == [
        "<IMAGES_MANIFEST_KEY_TOKEN>",
        "<IMAGE_DIGEST:x>",
    ]
    with pytest.raises(images.UnresolvedTokenError):
        images.refuse_unresolved_tokens("<IMAGE_BOOTSTRAP_CODE_TOKEN>", "template.yaml")
    images.refuse_unresolved_tokens("no tokens here", "template.yaml")


def test_check_buildx_reports_a_missing_docker(monkeypatch):
    monkeypatch.setattr(images.shutil, "which", lambda _name: None)
    assert "Docker" in images.check_buildx()


# --------------------------------------------------------------------------- #
# Base images in the cache key
# --------------------------------------------------------------------------- #

TRANSCRIBER_LIKE = """\
# syntax=docker/dockerfile:1
ARG NODE_VERSION=22
FROM public.ecr.aws/docker/library/node:${NODE_VERSION}-bookworm AS builder
RUN echo build \\
    && echo more
FROM --platform=linux/amd64 public.ecr.aws/docker/library/debian:bookworm-slim AS ffmpeg-build
FROM builder AS again
FROM scratch
FROM public.ecr.aws/docker/library/node:${NODE_VERSION}-slim AS runtime
COPY --from=builder /app /app
"""


def test_parse_base_images_skips_stages_and_scratch_and_substitutes_args():
    assert images.parse_base_images(TRANSCRIBER_LIKE) == [
        "public.ecr.aws/docker/library/node:22-bookworm",
        "public.ecr.aws/docker/library/debian:bookworm-slim",
        "public.ecr.aws/docker/library/node:22-slim",
    ]
    assert images.parse_base_images(TRANSCRIBER_LIKE, {"NODE_VERSION": "24"})[0].endswith("node:24-bookworm")
    assert images.parse_base_images("FROM python:3.12@sha256:" + "a" * 64 + "\n") == ["python:3.12@sha256:" + "a" * 64]


class _Response:
    def __init__(self, headers=None, body=b""):
        self.headers = headers or {}
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_resolve_base_image_follows_an_anonymous_token_challenge():
    import urllib.error

    digest = "sha256:" + "b" * 64
    seen = []

    def opener(request, timeout):
        seen.append((request.get_method(), request.full_url, request.headers.get("Authorization")))
        if "token" in request.full_url:
            return _Response(body=b'{"token": "anon"}')
        if request.headers.get("Authorization") != "Bearer anon":
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized",
                {"WWW-Authenticate": 'Bearer realm="https://public.ecr.aws/token/",service="public.ecr.aws",scope="aws"'},
                None,
            )
        return _Response(headers={"Docker-Content-Digest": digest})

    assert images.resolve_base_image("public.ecr.aws/docker/library/node:22-slim", opener=opener) == digest
    assert seen[0][1] == "https://public.ecr.aws/v2/docker/library/node/manifests/22-slim"
    assert seen[-1] == ("HEAD", seen[0][1], "Bearer anon")


def test_resolve_base_image_maps_docker_hub_names_and_keeps_pinned_digests():
    urls = []

    def opener(request, timeout):
        urls.append(request.full_url)
        return _Response(headers={"Docker-Content-Digest": "sha256:" + "c" * 64})

    images.resolve_base_image("alpine:3.20", opener=opener)
    assert urls == ["https://registry-1.docker.io/v2/library/alpine/manifests/3.20"]
    pinned = "sha256:" + "d" * 64
    assert images.resolve_base_image(f"node@{pinned}", opener=opener) == pinned


def test_an_unreachable_registry_stops_the_publish_with_the_image_named():
    import urllib.error

    def opener(request, timeout):
        raise urllib.error.URLError("no route")

    with pytest.raises(images.ImageBuildError, match="debian:bookworm-slim"):
        images.resolve_base_image("public.ecr.aws/docker/library/debian:bookworm-slim", opener=opener)


def test_a_new_base_image_digest_changes_the_key_and_rebuilds(tmp_path):
    context = _context(tmp_path, "FROM public.ecr.aws/docker/library/python:3.12-slim\n")
    spec = images.ImageSpec("vp", context, "linux/amd64")
    builder = FakeBuilder()
    layout = tmp_path / "layout"
    current = {"digest": "sha256:" + "1" * 64}

    def resolver(ref):
        assert ref == "public.ecr.aws/docker/library/python:3.12-slim"
        return current["digest"]

    first = images.build_images([spec], layout, runner=builder, resolver=resolver, log=lambda _l: None)
    images.build_images([spec], layout, runner=builder, resolver=resolver, log=lambda _l: None)
    assert len(builder.builds()) == 1
    assert first["vp"]["baseImages"] == {"public.ecr.aws/docker/library/python:3.12-slim": current["digest"]}

    current["digest"] = "sha256:" + "2" * 64
    images.build_images([spec], layout, runner=builder, resolver=resolver, log=lambda _l: None)
    assert len(builder.builds()) == 2
    # Every build pulls, so BuildKit uses the base the key names.
    assert all("--pull" in command for command in builder.builds())


def test_parse_base_images_reads_several_args_in_one_instruction():
    text = "ARG REG=public.ecr.aws/docker/library TAG=3.12-slim\nFROM ${REG}/python:${TAG}\n"
    assert images.parse_base_images(text) == ["public.ecr.aws/docker/library/python:3.12-slim"]
