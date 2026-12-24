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
    monkeypatch.setattr(images, "soci_tool", lambda _dir: Path("/opt/soci"))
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


def test_soci_tool_refuses_a_download_with_another_checksum(tmp_path, monkeypatch):
    monkeypatch.setattr(images.host_platform, "system", lambda: "Linux")
    monkeypatch.setattr(images.host_platform, "machine", lambda: "x86_64")

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    with pytest.raises(images.ImageBuildError, match="SHA-256"):
        images.soci_tool(tmp_path, opener=lambda _request, timeout: Response(b"not the release"))
    assert not list(tmp_path.iterdir())


def test_soci_tool_refuses_a_host_it_cannot_run_on(tmp_path, monkeypatch):
    monkeypatch.setattr(images.host_platform, "system", lambda: "Darwin")
    with pytest.raises(images.ImageBuildError, match="Linux"):
        images.soci_tool(tmp_path)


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
