# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The publish's check that an image holds none of its deploy-time components."""

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from lma_sdk._core import image_scan
from lma_sdk._core import publish as publish_module
from lma_sdk.exceptions import LMAPublishError

REPO = Path(__file__).resolve().parents[3]
SPEC = json.loads((REPO / "lma-virtual-participant-stack" / "deploy-time-components.json").read_text())


def _layer(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as out:
        for name, data, *owner in entries:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                info.uid = info.gid = owner[0] if owner else 1000
                info.mode = 0o755
                out.addfile(info)
            else:
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _status(*packages, state="install ok installed"):
    return "".join(f"Package: {p}\nStatus: {state}\nVersion: 1\n\n" for p in packages).encode()


STATUS = ("var/lib/dpkg/status", _status("libc6", "pulseaudio", "libasound2-plugins"))
BASE_DIRS = [("opt", None, 0), ("opt/cloakbrowser", None), ("srv", None), ("srv/node_modules", None),
             ("srv/node_modules/@zoom", None), ("srv/node_modules/@azure", None),
             ("srv/node_modules/@azure/communication-react", None),
             ("var", None, 0), ("var/lib", None, 0), ("var/lib/dpkg", None, 0), STATUS]


def _layout(tmp_path, *layers, soci=True, arch="amd64"):
    blobs = tmp_path / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def put(data):
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        (blobs / digest[7:]).write_bytes(data)
        return digest

    descriptors = [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": put(data),
                    "size": len(data)} for data in layers]
    config = json.dumps({"architecture": arch}).encode()
    manifest = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                           "config": {"digest": put(config), "size": len(config)},
                           "layers": descriptors}).encode()
    top = put(manifest)
    if soci:
        soci_manifest = json.dumps({"layers": [{"digest": put(b"ztoc"), "size": 4}]}).encode()
        index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                            "manifests": [{"digest": top}, {"digest": put(soci_manifest),
                                          "artifactType": "application/vnd.amazon.soci.index.v2+json"}]}).encode()
        top = put(index)
    return top


def test_an_image_without_the_components_passes(tmp_path):
    top = _layout(tmp_path, _layer(BASE_DIRS + [("srv/node_modules/@azure/communication-react/index.js", b"x")]))

    result = image_scan.check_image(tmp_path, top, SPEC)

    assert result.layers == 1 and not result.matches


@pytest.mark.parametrize(
    "path",
    [
        "opt/cloakbrowser/chromium-146.0.7680.177.5/chrome",
        "srv/node_modules/@zoom/meetingsdk/package.json",
        "srv/node_modules/@azure/communication-calling/dist/sdk.bundle.js",
        "srv/node_modules/@azure/communication-calling-effects/dist/sdk.bundle.js",
        "srv/node_modules/other/node_modules/@azure/communication-calling/LICENSE",
        "opt/cloakbrowser/chromium-999.0.0.0.1",
        "usr/bin/ffmpeg",
        "usr/lib/x86_64-linux-gnu/libavcodec.so.61.19.101",
        "usr/lib/x86_64-linux-gnu/libx264.so.164",
        "usr/lib/aarch64-linux-gnu/libx265.so.215",
        "opt/lma-ffmpeg/usr/bin/ffmpeg",
    ],
)
def test_a_component_in_any_layer_is_refused(tmp_path, path):
    top = _layout(tmp_path, _layer(BASE_DIRS), _layer([(path, b"x")]))

    with pytest.raises(image_scan.ImageScanError, match="published without"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_a_component_a_later_layer_deletes_is_still_refused(tmp_path):
    """The deleted file's bytes are still in the published layer."""
    top = _layout(
        tmp_path,
        _layer(BASE_DIRS + [("srv/node_modules/@zoom/meetingsdk/index.js", b"x")]),
        _layer([("srv/node_modules/@zoom/.wh.meetingsdk", b"")]),
    )

    with pytest.raises(image_scan.ImageScanError, match="1 entries"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_a_missing_parent_directory_is_refused(tmp_path):
    top = _layout(tmp_path, _layer([d for d in BASE_DIRS if d[0] != "srv/node_modules/@zoom"]))

    with pytest.raises(image_scan.ImageScanError, match="no directory srv/node_modules/@zoom"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_a_directory_whose_owner_differs_from_the_spec_is_refused(tmp_path):
    """The bootstrap's layer would change it to what the spec says."""
    dirs = [d if d[0] != "opt/cloakbrowser" else ("opt/cloakbrowser", None, 0) for d in BASE_DIRS]
    top = _layout(tmp_path, _layer(dirs))

    with pytest.raises(image_scan.ImageScanError, match="opt/cloakbrowser is 0:0"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_the_last_layer_to_list_a_directory_decides_its_owner(tmp_path):
    early = [d if d[0] != "srv" else ("srv", None, 0) for d in BASE_DIRS]
    top = _layout(tmp_path, _layer(early), _layer([("srv", None, 1000)]))

    assert image_scan.check_image(tmp_path, top, SPEC).directories["srv"][:2] == (1000, 1000)


def test_the_publish_refuses_the_image_and_records_a_pass(tmp_path):
    spec_path = REPO / "lma-virtual-participant-stack" / "deploy-time-components.json"
    # The publish's image store is the layout's oci/ directory.
    bad = tmp_path / "bad"
    bad_top = _layout(bad / "oci", _layer(BASE_DIRS + [("opt/cloakbrowser/chromium-1/chrome", b"x")]))
    with pytest.raises(LMAPublishError, match="published without"):
        publish_module.check_published_without_components(bad, bad_top, spec_path, "virtual-participant")

    good = tmp_path / "good"
    good_top = _layout(good / "oci", _layer(BASE_DIRS), soci=False)
    publish_module.check_published_without_components(good, good_top, spec_path, "virtual-participant")
    assert len(list((good / "scans").iterdir())) == 1


# --- ffmpeg's Debian packages: the image's dpkg database --------------------------


@pytest.mark.parametrize("package", ["ffmpeg", "libavcodec61", "libx264-164", "libx265-215", "libvpl2"])
def test_an_image_whose_dpkg_database_lists_a_deploy_time_package_is_refused(tmp_path, package):
    status = ("var/lib/dpkg/status", _status("libc6", package))
    top = _layout(tmp_path, _layer([d for d in BASE_DIRS if d is not STATUS] + [status]))

    with pytest.raises(image_scan.ImageScanError, match=f"dpkg database lists 1 .*{package}"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_the_top_most_dpkg_status_is_the_one_checked(tmp_path):
    early = [d for d in BASE_DIRS if d is not STATUS] + [("var/lib/dpkg/status", _status("libc6", "ffmpeg"))]
    top = _layout(tmp_path, _layer(early), _layer([STATUS]))

    result = image_scan.check_image(tmp_path, top, SPEC)

    assert result.architecture == "amd64" and b"ffmpeg" not in result.dpkg_status


def test_a_purged_package_dpkg_still_mentions_does_not_count(tmp_path):
    status = ("var/lib/dpkg/status", _status("libc6") + _status("ffmpeg", state="purge ok not-installed"))
    top = _layout(tmp_path, _layer([d for d in BASE_DIRS if d is not STATUS] + [status]))

    image_scan.check_image(tmp_path, top, SPEC)


def test_the_pins_of_the_images_own_architecture_are_checked(tmp_path):
    """libvpl2 (Intel's video library) is pinned for amd64 only."""
    status = ("var/lib/dpkg/status", _status("libc6", "libvpl2"))
    top = _layout(tmp_path, _layer([d for d in BASE_DIRS if d is not STATUS] + [status]), arch="arm64")

    assert image_scan.check_image(tmp_path, top, SPEC).architecture == "arm64"


def test_an_image_without_a_dpkg_database_is_refused(tmp_path):
    top = _layout(tmp_path, _layer([d for d in BASE_DIRS if d is not STATUS]))

    with pytest.raises(image_scan.ImageScanError, match="no dpkg status"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_installed_packages_reads_only_installed_stanzas():
    text = _status("a", "b") + _status("c", state="deinstall ok config-files")

    assert image_scan.installed_packages(text) == {"a", "b"}
