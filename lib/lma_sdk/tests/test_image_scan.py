# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The publish's check that an image holds none of its deploy-time components."""

import base64
import copy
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


# --- The components in other forms: npm's cache, tarballs, renamed packages --------

ZOOM = next(c for c in SPEC["components"] if c.get("path", "").endswith("@zoom/meetingsdk"))


def _zoom_cache_path(integrity=ZOOM["integrity"]):
    hexdigest = base64.b64decode(integrity.split("-", 1)[1]).hex()
    return f"root/.npm/_cacache/content-v2/sha512/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest[4:]}"


def _index_entry(url, integrity):
    body = json.dumps({"key": f"make-fetch-happen:request-cache:{url}", "integrity": integrity, "time": 1})
    return f"{hashlib.sha1(body.encode()).hexdigest()}\t{body}\n".encode()


def _spec_with_zoom_content(content):
    """The real spec, with the Zoom SDK's pins set to those of ``content``."""
    spec = copy.deepcopy(SPEC)
    zoom = next(c for c in spec["components"] if c["name"] == ZOOM["name"])
    zoom["sha256"] = hashlib.sha256(content).hexdigest()
    zoom["size"] = len(content)
    zoom["integrity"] = "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode()
    return spec


def test_the_image_the_publish_built_before_the_npm_cache_was_removed_is_refused(tmp_path):
    """npm ci left its download cache in /root/.npm, with the SDK tarballs in it."""
    index = "root/.npm/_cacache/index-v5/81/42/04296e733e7c44bf17680588bfd4a13e78d26d45d6a2b913d86ed96e3846"
    npm_layer = _layer(
        [
            ("srv/node_modules/@azure/communication-react/package.json", b'{"name": "@azure/communication-react"}'),
            (index, _index_entry(ZOOM["url"], ZOOM["integrity"])),
            (_zoom_cache_path(), b"the tarball"),
            ("root/.npm/_logs/debug-0.log", b"npm ci"),
        ]
    )
    top = _layout(tmp_path, _layer(BASE_DIRS), npm_layer)

    with pytest.raises(image_scan.ImageScanError, match="2 entries") as raised:
        image_scan.check_image(tmp_path, top, SPEC)

    assert "npm's cached copy of @zoom/meetingsdk" in str(raised.value)
    assert "an npm cache index entry for @zoom/meetingsdk" in str(raised.value)


@pytest.mark.parametrize(
    "term",
    [
        "https://registry.npmjs.org/@zoom/meetingsdk/-/meetingsdk-6.10.5.tgz",
        "https://registry.npmjs.org/@zoom%2Fmeetingsdk",
        "https://registry.npmjs.org/@azure/communication-calling-effects/-/communication-calling-effects-9.tgz",
        ZOOM["integrity"],
    ],
)
def test_an_npm_cache_index_entry_naming_a_component_is_refused(tmp_path, term):
    entry = ("home/appuser/.npm/_cacache/index-v5/aa/bb/cc", _index_entry(term, "sha512-AAAA"))
    top = _layout(tmp_path, _layer(BASE_DIRS + [entry]))

    with pytest.raises(image_scan.ImageScanError, match="an npm cache index entry"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_an_npm_cache_of_other_packages_passes(tmp_path):
    entry = (
        "root/.npm/_cacache/index-v5/aa/bb/cc",
        _index_entry("https://registry.npmjs.org/@azure/communication-react/-/communication-react-2.0.0.tgz",
                     "sha512-AAAA"),
    )
    top = _layout(tmp_path, _layer(BASE_DIRS + [entry, ("root/.npm/_cacache/content-v2/sha512/aa/bb/cc", b"x")]))

    assert not image_scan.check_image(tmp_path, top, SPEC).matches


@pytest.mark.parametrize(
    "path",
    [
        "tmp/anything.bin",
        "root/.cache/yarn/v6/npm-@zoom-meetingsdk-6.10.5/package.tgz",
        "srv/vendor/zoom.tar.gz",
    ],
)
def test_the_content_of_a_pinned_download_is_refused_under_any_name(tmp_path, path):
    content = b"the Zoom Meeting SDK tarball"
    top = _layout(tmp_path, _layer(BASE_DIRS + [(path, content), ("srv/same-size.bin", b"x" * len(content))]))

    with pytest.raises(image_scan.ImageScanError, match="1 entries") as raised:
        image_scan.check_image(tmp_path, top, _spec_with_zoom_content(content))

    assert f"{path} (the content of the @zoom/meetingsdk 6.10.5 download)" in str(raised.value)


def test_the_cache_content_path_of_a_pinned_integrity_is_refused(tmp_path):
    content = b"the Zoom Meeting SDK tarball"
    spec = _spec_with_zoom_content(content)
    zoom = next(c for c in spec["components"] if c["name"] == ZOOM["name"])
    # A different file under the same cache key: the path alone is enough.
    top = _layout(tmp_path, _layer(BASE_DIRS + [(_zoom_cache_path(zoom["integrity"]), b"other")]))

    with pytest.raises(image_scan.ImageScanError, match="npm's cached copy"):
        image_scan.check_image(tmp_path, top, spec)


@pytest.mark.parametrize(
    "path",
    [
        "tmp/meetingsdk-6.10.5.tgz",
        "srv/zoom-meetingsdk-6.10.4.tgz",
        "srv/communication-calling-effects-1.3.2.tgz",
        "tmp/cloakbrowser-linux-x64.tar.gz",
        "var/cache/apt/archives/ffmpeg_7.1.6-0+deb13u1_amd64.deb",
    ],
)
def test_a_file_named_like_a_component_download_is_refused(tmp_path, path):
    top = _layout(tmp_path, _layer(BASE_DIRS + [(path, b"x")]))

    with pytest.raises(image_scan.ImageScanError, match="named like a download"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_a_component_package_under_another_directory_name_is_refused(tmp_path):
    package = ("srv/vendor/zoomsdk/package.json", json.dumps({"name": "@zoom/meetingsdk", "version": "6.10.5"}).encode())
    top = _layout(tmp_path, _layer(BASE_DIRS + [package]))

    with pytest.raises(image_scan.ImageScanError, match=r"the package @zoom/meetingsdk"):
        image_scan.check_image(tmp_path, top, SPEC)


def test_a_package_that_depends_on_a_component_passes(tmp_path):
    package = (
        "srv/node_modules/@azure/communication-react/package.json",
        json.dumps({"name": "@azure/communication-react", "peerDependencies": {"@azure/communication-calling": "2"}})
        .encode(),
    )
    lock = ("srv/package-lock.json", b'{"packages": {"node_modules/@zoom/meetingsdk": {}}}')
    top = _layout(tmp_path, _layer(BASE_DIRS + [package, lock, ("srv/package.json", b"not json")]))

    assert not image_scan.check_image(tmp_path, top, SPEC).matches


def test_a_pass_recorded_by_an_earlier_check_version_does_not_skip_the_check(tmp_path):
    spec_path = REPO / "lma-virtual-participant-stack" / "deploy-time-components.json"
    text = spec_path.read_text(encoding="utf-8")
    top = _layout(tmp_path / "oci", _layer(BASE_DIRS + [(_zoom_cache_path(), b"x")]), soci=False)
    old = tmp_path / "scans" / f"{top.split(':')[-1]}-{hashlib.sha256(text.encode()).hexdigest()[:16]}.json"
    old.parent.mkdir()
    old.write_text("{}")

    with pytest.raises(LMAPublishError, match="npm's cached copy"):
        publish_module.check_published_without_components(tmp_path, top, spec_path, "virtual-participant")


# --- package managers ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "data"),
    [
        ("usr/bin/npm", b"#!/usr/bin/env node"),
        ("usr/local/bin/npx", b"x"),
        ("usr/local/bin/corepack", b"x"),
        ("srv/node_modules/.bin/npm", b"x"),
        ("usr/lib/node_modules/npm/package.json", json.dumps({"name": "npm", "version": "10.9.9"}).encode()),
        ("usr/local/lib/node_modules/corepack/package.json", json.dumps({"name": "corepack"}).encode()),
        ("opt/elsewhere/package.json", json.dumps({"name": "npm"}).encode()),
        ("usr/local/bin/yarn", b"x"),
        ("opt/yarn-v1.22.22/bin/yarnpkg", b"x"),
        ("usr/local/bin/pnpm", b"x"),
        ("usr/local/lib/node_modules/yarn/package.json", json.dumps({"name": "yarn"}).encode()),
    ],
)
def test_an_image_that_holds_a_package_manager_is_refused(tmp_path, path, data):
    top = _layout(tmp_path, _layer(BASE_DIRS), _layer([(path, data)]))

    with pytest.raises(image_scan.ImageScanError, match="package manager"):
        image_scan.check_image(tmp_path, top, SPEC)
    with pytest.raises(image_scan.ImageScanError, match="package manager"):
        image_scan.check_runtime_image(tmp_path, top, key="websocket-transcriber")


def test_files_that_only_mention_a_package_manager_pass(tmp_path):
    top = _layout(
        tmp_path,
        _layer(BASE_DIRS + [
            ("srv/node_modules/npm-run-path/package.json", json.dumps({"name": "npm-run-path"}).encode()),
            ("srv/docs/npm", b"not a command"),
            ("usr/bin/node", b"x"),
        ]),
    )

    assert not image_scan.check_runtime_image(tmp_path, top).matches


def test_the_publish_checks_an_image_without_components_for_package_managers(tmp_path):
    layout = tmp_path / "layout"
    top = _layout(layout / "oci", _layer([("usr/local/bin/npm", b"x")]), soci=False)

    with pytest.raises(LMAPublishError, match="package manager"):
        publish_module.check_runtime_image(layout, top, "websocket-transcriber")

    clean = _layout(tmp_path / "clean" / "oci", _layer([("usr/local/bin/node", b"x")]), soci=False)
    publish_module.check_runtime_image(tmp_path / "clean", clean, "websocket-transcriber")
    assert list((tmp_path / "clean" / "scans").glob("*-runtime-v*.json"))


def test_a_package_json_whose_name_is_not_a_string_is_not_an_error(tmp_path):
    top = _layout(tmp_path, _layer([("srv/odd/package.json", json.dumps({"name": ["npm"]}).encode())]), soci=False)

    assert not image_scan.check_runtime_image(tmp_path, top).matches


def test_a_vp_image_refused_for_a_package_manager_says_where_to_remove_it(tmp_path):
    top = _layout(tmp_path, _layer(BASE_DIRS), _layer([("usr/bin/npm", b"x")]))

    with pytest.raises(image_scan.ImageScanError, match="remove them in the step that installs them"):
        image_scan.check_image(tmp_path, top, SPEC)
