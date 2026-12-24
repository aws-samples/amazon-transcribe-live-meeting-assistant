# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""SOCI-enabled images: built at publish as an image index, copied to ECR with what it lists."""

import io
import json
import tarfile
from pathlib import Path

import pytest
from lma_sdk._core import images
from lma_sdk._core.image_bootstrap import oci_ecr

from tests.image_fakes import OCI_INDEX, REGION, REPO_URI, FakeEcr, image_blobs, sha, soci_index_image
from tests.test_images import FakeBuilder, _context


def _index_tar(path: Path, name: str) -> str:
    index, blobs = soci_index_image(name)
    with tarfile.open(path, "w") as archive:

        def add(member, data):
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

        add("oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        add("index.json", json.dumps({"schemaVersion": 2, "manifests": [
            {"mediaType": OCI_INDEX, "digest": sha(index), "size": len(index)}]}).encode())
        for digest, data in blobs.items():
            add(f"blobs/sha256/{digest[7:]}", data)
    return sha(index)


def test_the_store_keeps_an_index_and_everything_it_lists(tmp_path):
    digest = _index_tar(tmp_path / "x.tar", "vp")
    store = images.Store(tmp_path / "oci")
    store.init()

    manifest = store.import_oci_index_tar(tmp_path / "x.tar")

    assert manifest.digest == digest and manifest.media_type == OCI_INDEX
    assert len(manifest.children) == 2
    assert store.complete(digest)
    blobs = manifest.blobs()
    assert blobs[0] == digest and len(blobs) == len(set(blobs))
    # Every blob of the image and of its SOCI index is listed for upload.
    assert set(images.layout_blobs(tmp_path, [{"key": "vp", "digest": digest}])) == set(blobs)


class SociBuilder(FakeBuilder):
    """FakeBuilder that also answers ``soci convert`` by writing an index tarball."""

    def __call__(self, argv):
        if len(argv) > 1 and argv[1] == "convert":
            self.commands.append(list(argv))
            _index_tar(Path(argv[-1]), "converted-" + str(len(self.commands)))
            return 0, "layer -> ztoc"
        return super().__call__(argv)


def test_a_soci_image_is_converted_after_its_build_and_cached_as_an_index(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "soci_command", lambda _dir, _run: ["/opt/soci"])
    spec = images.ImageSpec("virtual-participant", _context(tmp_path), "linux/amd64", soci=True)
    builder = SociBuilder()
    layout = tmp_path / "layout"

    first = images.build_images([spec], layout, runner=builder, log=lambda _l: None)
    second = images.build_images([spec], layout, runner=builder, log=lambda _l: None)

    converts = [c for c in builder.commands if c[:2] == ["/opt/soci", "convert"]]
    assert len(converts) == 1 and "--standalone" in converts[0]
    assert first == second
    assert first["virtual-participant"]["mediaType"] == OCI_INDEX
    plain = images.ImageSpec("virtual-participant", spec.context, "linux/amd64")
    assert images.cache_key(plain) != images.cache_key(spec)


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_soci_download_refuses_a_download_with_another_checksum(tmp_path):
    with pytest.raises(images.ImageBuildError, match="SHA-256"):
        images.soci_download(tmp_path, "amd64", opener=lambda _request, timeout: _Response(b"not the release"))
    assert not list(tmp_path.iterdir())


def test_soci_runs_natively_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(images.host_platform, "system", lambda: "Linux")
    monkeypatch.setattr(images.host_platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(images, "soci_download", lambda d, arch, opener=None: Path(d) / f"soci-{arch}")
    assert images.soci_command(tmp_path / "tools", lambda argv: (1, "")) == [str((tmp_path / "tools").resolve() / "soci-arm64")]


def test_soci_runs_in_a_container_on_another_host(tmp_path, monkeypatch):
    monkeypatch.setattr(images.host_platform, "system", lambda: "Darwin")
    monkeypatch.setattr(images, "soci_download", lambda d, arch, opener=None: Path(d) / f"soci-{arch}")
    command = images.soci_command(tmp_path / "tools", lambda argv: (0, "arm64\n"))
    assert command[:3] == ["docker", "run", "--rm"] and images.SOCI_RUNNER_IMAGE in command
    assert command[-1].endswith("soci-arm64")
    # The layout directory is mounted at its own resolved path, and the build's
    # scratch files (and the tool) are under it.
    root = str(tmp_path.resolve())
    assert f"{root}:{root}" in command and command[-1].startswith(root)


def test_soci_on_windows_points_at_wsl_or_the_remote_builder(tmp_path, monkeypatch):
    monkeypatch.setattr(images.host_platform, "system", lambda: "Windows")
    with pytest.raises(images.ImageBuildError, match="WSL"):
        images.soci_command(tmp_path / "tools", lambda argv: (0, "amd64"))


def test_soci_without_linux_or_docker_points_at_the_remote_builder(tmp_path, monkeypatch):
    monkeypatch.setattr(images.host_platform, "system", lambda: "Darwin")
    with pytest.raises(images.ImageBuildError, match="--image-builder remote"):
        images.soci_command(tmp_path / "tools", lambda argv: (1, "Cannot connect"))


def test_an_image_the_remote_builder_already_indexed_is_not_converted_again(tmp_path, monkeypatch):
    monkeypatch.setattr(images, "soci_command", lambda *_a: pytest.fail("converted twice"))

    def tar_builder(spec, path, no_cache):
        _index_tar(path, "remote")

    spec = images.ImageSpec("virtual-participant", _context(tmp_path), "linux/amd64", soci=True)
    records = images.build_images([spec], tmp_path / "layout", tar_builder=tar_builder, log=lambda _l: None)
    assert records["virtual-participant"]["mediaType"] == OCI_INDEX


def test_the_remote_build_adds_the_soci_index_for_a_soci_image(tmp_path):
    from lma_sdk._core import remote_image_builder as remote

    spec = images.ImageSpec("virtual-participant", _context(tmp_path), "linux/amd64", soci=True)
    script = remote.run_script(spec, False)
    assert images.SOCI_TARBALL_SHA256["amd64"] in script
    assert "soci convert --standalone --format oci-archive" in script
    assert "soci" not in remote.run_script(images.ImageSpec("t", spec.context, "linux/amd64"), False).replace(
        "SOURCE_DATE_EPOCH", ""
    ).lower().split("docker buildx build", 1)[1]


@pytest.mark.skipif(
    not __import__("os").environ.get("LMA_TEST_REAL_SOCI"),
    reason="set LMA_TEST_REAL_SOCI=1 to download soci and convert a real image (Linux, network)",
)
def test_the_real_soci_release_converts_an_image_this_store_imports(tmp_path):
    import gzip
    import hashlib

    def digest(data):
        return "sha256:" + hashlib.sha256(data).hexdigest()

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as layer_tar:
        content = b"real layer content\n" * 4000
        info = tarfile.TarInfo("srv/file.txt")
        info.size = len(content)
        layer_tar.addfile(info, io.BytesIO(content))
    layer = gzip.compress(raw.getvalue(), mtime=0)
    config = json.dumps({"architecture": "amd64", "os": "linux",
                         "rootfs": {"type": "layers", "diff_ids": [digest(raw.getvalue())]}}).encode()
    manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                      "digest": digest(config), "size": len(config)},
                           "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                                       "digest": digest(layer), "size": len(layer)}]}).encode()
    with tarfile.open(tmp_path / "plain.tar", "w") as archive:
        for name, data in [("oci-layout", b'{"imageLayoutVersion":"1.0.0"}'),
                           ("index.json", json.dumps({"schemaVersion": 2, "manifests": [
                               {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": digest(manifest),
                                "size": len(manifest), "platform": {"architecture": "amd64", "os": "linux"}}]}).encode()),
                           *[(f"blobs/sha256/{digest(d)[7:]}", d) for d in (layer, config, manifest)]]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    run = images._default_runner(lambda _l: None)
    command = images.soci_command(tmp_path / "tools", run)
    images.soci_convert(command, tmp_path / "plain.tar", tmp_path / "soci.tar", run, min_layer_size=0)
    import os
    import shutil

    if os.environ.get("LMA_WRITE_SOCI_FIXTURE"):
        shutil.copy(tmp_path / "soci.tar", Path(__file__).parent / "fixtures" / "soci-0.16.1-index.tar")
    assert images.is_soci_index_tar(tmp_path / "soci.tar")
    store = images.Store(tmp_path / "oci")
    store.init()
    manifest = store.import_oci_index_tar(tmp_path / "soci.tar")
    assert len(manifest.children) == 2


def test_garbage_collection_deletes_an_old_index_before_what_it_lists(tmp_path):
    index, record = _index_layout(tmp_path / "layout", "old")
    fake = FakeEcr()
    copier = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.DirSource(str(tmp_path / "layout")), ecr_client=fake
    )
    copier.copy([record])
    current, blobs = image_blobs("current")
    fake.seed_image(current, blobs, [oci_ecr.content_tag(sha(current))])
    deleted_order = []
    original = fake.batch_delete_image

    def recording(**kw):
        deleted_order.append([i["imageDigest"] for i in kw["imageIds"]])
        return original(**kw)

    fake.batch_delete_image = recording
    result = oci_ecr.garbage_collect(copier, {sha(current)})

    assert len(result.deleted) == 3
    assert deleted_order[0] == [sha(index)]


def _index_layout(root: Path, name: str):
    index, blobs = soci_index_image(name)
    blob_dir = root / "blobs" / "sha256"
    blob_dir.mkdir(parents=True, exist_ok=True)
    (root / "oci-layout").write_text('{"imageLayoutVersion": "1.0.0"}')
    for digest, data in blobs.items():
        (blob_dir / digest[7:]).write_bytes(data)
    record = {"key": "virtual-participant", "digest": sha(index), "mediaType": OCI_INDEX}
    (root / "images.json").write_text(json.dumps({"schemaVersion": 1, "images": [record]}))
    return index, record


def test_the_copier_puts_the_listed_manifests_before_the_index(tmp_path):
    index, record = _index_layout(tmp_path / "layout", "vp")
    fake = FakeEcr()
    copier = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.DirSource(str(tmp_path / "layout")), ecr_client=fake
    )

    result = copier.copy([record])

    children = [m["digest"] for m in json.loads(index)["manifests"]]
    assert result.complete and result.images_put == 3
    assert set(fake.images) == {sha(index), *children}
    assert all(oci_ecr.content_tag(d) in fake.images[d][1] for d in fake.images)
    assert result.verify.ok
    # A second copy finds everything in place.
    assert copier.copy([record]).images_put == 0


def test_the_copier_refuses_an_index_inside_an_index(tmp_path):
    index, record = _index_layout(tmp_path / "layout", "vp")
    outer = json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
        {"mediaType": OCI_INDEX, "digest": sha(index), "size": len(index)}]}).encode()
    (tmp_path / "layout" / "blobs" / "sha256" / sha(outer)[7:]).write_bytes(outer)
    copier = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.DirSource(str(tmp_path / "layout")), ecr_client=FakeEcr()
    )
    with pytest.raises(oci_ecr.LayoutError, match="inside an image index"):
        copier.copy([{"key": "vp", "digest": sha(outer), "mediaType": OCI_INDEX}])


def test_garbage_collection_keeps_what_a_kept_index_lists(tmp_path):
    index, record = _index_layout(tmp_path / "layout", "vp")
    fake = FakeEcr()
    copier = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.DirSource(str(tmp_path / "layout")), ecr_client=fake
    )
    copier.copy([record])
    stale, stale_blobs = image_blobs("stale")
    fake.seed_image(stale, stale_blobs, [oci_ecr.content_tag(sha(stale))])

    result = oci_ecr.garbage_collect(copier, {sha(index)})

    assert result.deleted == [sha(stale)]
    assert len(fake.images) == 3


def test_garbage_collection_without_indexes_reads_no_manifest(tmp_path):
    fake = FakeEcr()
    current, blobs = image_blobs("current")
    fake.seed_image(current, blobs, [oci_ecr.content_tag(sha(current))])
    fake.deny.add("get")
    copier = oci_ecr.Copier(oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.LayoutSource(), ecr_client=fake)

    assert oci_ecr.garbage_collect(copier, {sha(current)}).deleted == []
    assert "get" not in fake.calls


def test_a_tarball_soci_0_16_1_wrote_is_imported_with_the_image_first():
    """tests/fixtures/soci-0.16.1-index.tar was written by the real soci 0.16.1
    (``LMA_TEST_REAL_SOCI=1 LMA_WRITE_SOCI_FIXTURE=1``), from a one-layer image, so the
    format this code relies on is checked offline: one index in index.json, the
    image first (what Docker on the EC2 launch type picks), then the v2 SOCI index."""
    fixture = Path(__file__).parent / "fixtures" / "soci-0.16.1-index.tar"
    assert images.is_soci_index_tar(fixture)
    store = images.Store(Path(__import__("tempfile").mkdtemp()) / "oci")
    store.init()
    manifest = store.import_oci_index_tar(fixture)
    image, soci_index = manifest.children
    assert store.complete(manifest.digest)
    index = json.loads(store.read(manifest.digest))
    first, second = index["manifests"]
    assert first["digest"] == image.digest and "artifactType" not in first
    assert first["annotations"]["com.amazon.soci.index-digest"] == second["digest"]
    assert second["artifactType"] == images.SOCI_INDEX_ARTIFACT_TYPE
    assert first["platform"] == second["platform"] == {"architecture": "amd64", "os": "linux"}
    assert len(soci_index.layers) == 1
