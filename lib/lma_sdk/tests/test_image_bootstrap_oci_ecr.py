# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The OCI-layout-to-ECR copier the ImageBootstrap custom resource runs."""

import ast
import json
from pathlib import Path

import pytest
from lma_sdk._core.image_bootstrap import oci_ecr

from tests.image_fakes import (
    ACCOUNT,
    REGION,
    REPO_URI,
    FakeEcr,
    FakeS3,
    image_blobs,
    publish_to_s3,
    sha,
    write_dir_layout,
)

PACKAGE = Path(oci_ecr.__file__).parent


def _copier(fake, root, **options):
    return oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION),
        oci_ecr.DirSource(str(root)),
        ecr_client=fake,
        **options,
    )


def _layout(tmp_path):
    images = {"transcriber": image_blobs("transcriber"), "vp": image_blobs("vp")}
    records = write_dir_layout(tmp_path / "layout", images)
    return tmp_path / "layout", images, records


@pytest.mark.parametrize("name", ["oci_ecr.py", "components.py", "handler.py"])
def test_inlined_sources_import_only_the_standard_library_and_boto(name):
    """The inline Lambda has only the runtime's own packages to import."""
    tree = ast.parse((PACKAGE / name).read_text(encoding="utf-8"))
    text = (PACKAGE / name).read_text(encoding="utf-8")
    begin = text.find("# lma-inline: begin")
    end = text.find("# lma-inline: end")
    allowed = {"boto3", "botocore"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            roots = [(node.module or "").split(".")[0]]
        else:
            continue
        for root in roots:
            if root == "lma_sdk":
                offset = sum(len(line) + 1 for line in text.splitlines()[: node.lineno - 1])
                assert begin < offset < end, f"{name}: lma_sdk import outside the marker block"
                continue
            import sys

            assert root in allowed or root in sys.stdlib_module_names, f"{name} imports {root}"


def test_first_copy_uploads_every_blob_once_and_puts_both_images(tmp_path):
    root, images, records = _layout(tmp_path)
    fake = FakeEcr()

    result = _copier(fake, root, workers=4).copy(records)

    assert result.complete and result.verify.ok
    # The shared layer is uploaded once: 2 configs + 2 own layers + 1 shared.
    assert result.blobs_uploaded == 5
    assert fake.calls.count("complete") == 5
    assert set(fake.images) == {sha(m) for m, _ in images.values()}
    for digest, (_, tags) in fake.images.items():
        assert tags == {oci_ecr.content_tag(digest)}


def test_a_second_copy_makes_only_the_check_list_and_verify_calls(tmp_path):
    root, _, records = _layout(tmp_path)
    fake = FakeEcr()
    _copier(fake, root).copy(records)
    fake.calls.clear()

    result = _copier(fake, root).copy(records)

    assert result.blobs_uploaded == 0 and result.images_present == 2
    assert sorted(set(fake.calls)) == ["check", "describe", "list"]


def test_a_blob_whose_bytes_do_not_match_is_never_completed(tmp_path):
    root, images, records = _layout(tmp_path)
    manifest, _blobs = images["vp"]
    own_layer = json.loads(manifest)["layers"][1]["digest"]
    path = root / "blobs" / "sha256" / own_layer[7:]
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    path.write_bytes(bytes(data))
    fake = FakeEcr()

    with pytest.raises(oci_ecr.DigestMismatchError):
        _copier(fake, root, workers=1).copy(records)

    assert own_layer not in fake.blobs
    assert fake.calls.count("put") == 0


def test_the_deadline_defers_every_unstarted_blob_and_puts_nothing(tmp_path):
    root, _, records = _layout(tmp_path)
    fake = FakeEcr()

    result = _copier(fake, root, deadline=lambda: 10.0).copy(records)

    assert not result.complete
    assert len(result.remaining_blobs) == 5
    assert "put" not in fake.calls


def test_s3_source_reads_the_content_addressed_list_and_ranged_parts():
    s3 = FakeS3()
    images = {"transcriber": image_blobs("transcriber")}
    key, hexdigest, records = publish_to_s3(s3, "bucket", "lma/0.5.0/images", images)
    prefix, name = oci_ecr.split_manifest_key(key)
    source = oci_ecr.S3Source("bucket", prefix, s3_client=s3, manifest_name=name)

    loaded = oci_ecr.load_images_manifest(source, hexdigest)
    result = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), source, ecr_client=FakeEcr()
    ).copy(loaded)

    assert loaded == records
    assert result.complete
    assert any(call[0] == "get" for call in s3.calls)


def test_a_list_whose_bytes_do_not_match_its_name_is_refused():
    s3 = FakeS3()
    key, _, _ = publish_to_s3(s3, "bucket", "p/images", {"a": image_blobs("a")})
    data, meta = s3.objects[("bucket", key)]
    s3.objects[("bucket", key)] = (data + b" ", meta)
    prefix, name = oci_ecr.split_manifest_key(key)

    with pytest.raises(oci_ecr.DigestMismatchError):
        oci_ecr.load_images_manifest(
            oci_ecr.S3Source("bucket", prefix, s3_client=s3, manifest_name=name)
        )


def test_garbage_collection_keeps_the_keep_set_and_foreign_tagged_images():
    fake = FakeEcr()
    current, blobs_c = image_blobs("current")
    previous, blobs_p = image_blobs("previous")
    stale, blobs_s = image_blobs("stale")
    foreign, blobs_f = image_blobs("foreign")
    fake.seed_image(current, blobs_c, [oci_ecr.content_tag(sha(current))])
    fake.seed_image(previous, blobs_p, [oci_ecr.content_tag(sha(previous))])
    fake.seed_image(stale, blobs_s, [oci_ecr.content_tag(sha(stale))])
    fake.seed_image(foreign, blobs_f, ["0.4.2"])
    copier = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.LayoutSource(), ecr_client=fake
    )

    result = oci_ecr.garbage_collect(copier, {sha(current), sha(previous)})

    assert result.deleted == [sha(stale)]
    assert result.kept_foreign == [sha(foreign)]
    assert set(fake.images) == {sha(current), sha(previous), sha(foreign)}


def test_garbage_collection_refuses_an_empty_keep_set():
    copier = oci_ecr.Copier(
        oci_ecr.parse_repository_uri(REPO_URI, REGION), oci_ecr.LayoutSource(), ecr_client=FakeEcr()
    )
    with pytest.raises(ValueError):
        oci_ecr.garbage_collect(copier, set())


@pytest.mark.parametrize(
    "uri",
    [
        "https://123456789012.dkr.ecr.us-west-2.amazonaws.com/repo",
        "123456789012.dkr.ecr.us-west-2.amazonaws.com/repo:latest",
        "example.com/repo",
    ],
)
def test_repository_uris_that_are_not_bare_ecr_uris_are_refused(uri):
    with pytest.raises(oci_ecr.RepositoryUriError):
        oci_ecr.parse_repository_uri(uri)


def test_a_repository_in_another_region_is_refused():
    with pytest.raises(oci_ecr.RepositoryUriError):
        oci_ecr.parse_repository_uri(REPO_URI, "us-east-1")


def test_lambda_image_host_must_be_the_standard_one():
    ref = oci_ecr.parse_repository_uri(REPO_URI, REGION)
    oci_ecr.require_lambda_image_host(ref, REGION, "amazonaws.com")
    with pytest.raises(oci_ecr.RepositoryUriError):
        oci_ecr.require_lambda_image_host(ref, REGION, "amazonaws.com.cn")
    assert ref.account == ACCOUNT
