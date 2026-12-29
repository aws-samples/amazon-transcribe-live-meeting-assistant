# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The third-party sources a publish ships: the spec, detection, collection and upload."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from lma_sdk._core import publish as publish_module
from lma_sdk._core.sources import __main__ as cli
from lma_sdk._core.sources import collect, detect
from lma_sdk._core.sources import spec as spec_module
from lma_sdk._core.sources.spec import (
    SourcesError,
    file_name,
    parse_spec,
    render_notice,
)
from lma_sdk.exceptions import LMAPublishError

from .test_image_scan import _layer, _layout

REPO = Path(__file__).resolve().parents[3]
REPO_SPEC = json.loads((REPO / spec_module.SPEC_FILE).read_text(encoding="utf-8"))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _package(name: str, version: str, data: bytes, groups=("lambda",), ext="tar.gz", **extra) -> dict:
    return {
        "name": name, "version": version, "ecosystem": extra.pop("ecosystem", "pypi"), "licence": "MPL-2.0",
        "groups": list(groups), "ext": ext, "sha256": _sha(data), "size": len(data),
        "downloads": [{"name": f"{name}-{version}.{ext}", "urls": [f"https://a.example/{name}-{version}",
                                                                    f"https://b.example/{name}-{version}"],
                       "sha256": _sha(data), "size": len(data)}],
        **extra,
    }


def _spec_data(*packages, **overrides) -> dict:
    data = {
        "schemaVersion": 1,
        "releaseLocation": "https://s3.us-east-1.amazonaws.com/release/artifacts/lma",
        "groups": {"lambda": {"title": "the Lambda images", "noun": "image"},
                   "web-ui": {"title": "the web UI", "detectFrom": "lockfile"}},
        "lockfiles": {},
        "detectors": copy.deepcopy(REPO_SPEC["detectors"]),
        "licenceScan": copy.deepcopy(REPO_SPEC["licenceScan"]),
        "notShipped": [],
        "packages": list(packages),
    }
    data.update(overrides)
    return data


def _spec(*packages, **overrides):
    return parse_spec(json.dumps(_spec_data(*packages, **overrides)))


# ── The spec and the notices ─────────────────────────────────


def test_the_repository_spec_parses_and_names_one_file_per_package():
    spec = spec_module.load_spec(REPO)
    names = [p.file_name for p in spec.packages]
    assert len(names) == len(set(names))
    assert all(p.sha256 and p.size > 0 for p in spec.packages)
    assert {"ffmpeg", "nodejs", "python", "certifi", "dompurify", "@novnc/novnc", "elkjs", "readline", "gdbm",
            "libxcrypt"} <= {p.name for p in spec.packages}


def test_the_checked_in_notices_lockfiles_and_build_scripts_agree_with_the_spec():
    """What CI holds a change to: a new copyleft npm runtime package in a lockfile,
    a stale SOURCES.txt, or an ffmpeg build stage whose generated script changed."""
    assert cli.offline_problems(REPO) == []


@pytest.mark.parametrize(
    "name, version, ext, expected",
    [
        ("@novnc/novnc", "1.7.0", "tgz", "novnc-novnc-1.7.0.tgz"),
        ("ffmpeg", "7:5.1.9-0+deb12u1", "tar", "ffmpeg-5.1.9-0_deb12u1.tar"),
        ("nodejs", "22.24.0", "tar.xz", "nodejs-22.24.0.tar.xz"),
        ("readline", "8.1-2.amzn2023.0.2", "src.rpm", "readline-8.1-2.amzn2023.0.2.src.rpm"),
    ],
)
def test_a_file_is_named_for_its_package_and_version(name, version, ext, expected):
    assert file_name(name, version, ext) == expected


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda d: d["packages"][0].update(sha256="nope"), "not a SHA-256"),
        (lambda d: d["packages"][0].update(groups=["nowhere"]), "unknown"),
        (lambda d: d["packages"].append(copy.deepcopy(d["packages"][0])), "listed twice"),
        (lambda d: d["packages"][0]["downloads"].append(copy.deepcopy(d["packages"][0]["downloads"][0])),
         "one download"),
        (lambda d: d["packages"][0]["downloads"][0].update(urls=["http://insecure.example/x"]), "https://"),
        (lambda d: d["notShipped"].append({"ecosystem": "npm", "name": "x", "reason": "build tool"}), "sentence"),
        (lambda d: d["detectors"].append({"ecosystem": "x", "name": "x", "path": "^x$"}), "version"),
    ],
)
def test_a_malformed_spec_is_refused(change, message):
    data = _spec_data(_package("certifi", "1.0", b"src"))
    change(data)
    with pytest.raises(SourcesError, match=message):
        parse_spec(json.dumps(data))


def test_a_notice_names_each_package_of_its_group_with_its_path_and_sha256():
    certifi = _package("certifi", "1.0", b"src", where={"lambda": "/var/task/certifi"})
    elkjs = _package("elkjs", "0.1", b"js", groups=["web-ui"], ext="tgz", ecosystem="npm")
    text = render_notice(_spec(certifi, elkjs), "lambda")
    assert "certifi 1.0" in text and "file: sources/certifi-1.0.tar.gz" in text
    assert f"SHA-256 {_sha(b'src')}" in text and "/var/task/certifi" in text
    assert "elkjs" not in text
    assert "https://s3.us-east-1.amazonaws.com/release/artifacts/lma" in text
    assert "kept indefinitely" in text


# ── Detection ────────────────────────────────────────────────

NODE = b"\x7fELF...https://nodejs.org/download/release/v22.24.0/node-v22.24.0-headers.tar.gz..."
PATCHLEVEL = b'#define PY_VERSION              "3.12.16"\n'
CERTIFI_METADATA = b"Metadata-Version: 2.1\nName: certifi\nVersion: 1.0\nLicense: MPL-2.0\n\nbody"
VENDORED = b'from .core import contents, where\n__version__ = "2024.08.30"\n'
READLINE = b'\x7fELF..{"type":"rpm","name":"readline","version":"8.1-2.amzn2023.0.2","architecture":"x86_64"}'


def _image(tmp_path, *entries_per_layer):
    layout = tmp_path / "oci"
    return layout, _layout(layout, *(_layer(list(entries)) for entries in entries_per_layer), soci=False)


def test_every_kind_of_component_is_found_in_the_image_layers(tmp_path):
    layout, digest = _image(
        tmp_path,
        [("var/lang/include/python3.12/patchlevel.h", PATCHLEVEL),
         ("var/lang/lib/libreadline.so.8.1", READLINE),
         ("var/lang/lib/python3.12/site-packages/pip/_vendor/certifi/__init__.py", VENDORED)],
        [("usr/local/bin/node", NODE),
         ("var/task/certifi-1.0.dist-info/METADATA", CERTIFI_METADATA),
         ("var/task/requests-2.0.dist-info/METADATA", b"Name: requests\nVersion: 2.0\nLicense: Apache-2.0\n\n"),
         ("srv/node_modules/dompurify/package.json",
          b'{"name": "dompurify", "version": "3.5.1", "license": "(MPL-2.0 OR Apache-2.0)"}'),
         ("usr/share/nodejs/foo/node_modules/gplpkg/package.json",
          b'{"name": "gplpkg", "version": "1", "license": "GPL-2.0"}')],
    )
    found = {(f.kind, f.name, f.version) for f in detect.scan_image(layout, digest, _spec())}
    assert found == {
        ("python", "python", "3.12.16"),
        ("amazonlinux", "readline", "8.1-2.amzn2023.0.2"),
        # pip's vendored copy says 2024.08.30; its PyPI release is 2024.8.30.
        ("pypi", "certifi", "2024.8.30"),
        ("nodejs", "nodejs", "22.24.0"),
        ("pypi", "certifi", "1.0"),
        ("npm", "dompurify", "3.5.1"),
    }


def test_a_file_a_later_layer_deletes_is_still_found(tmp_path):
    layout, digest = _image(
        tmp_path,
        [("var/task/certifi-1.0.dist-info/METADATA", CERTIFI_METADATA)],
        [("var/task/.wh.certifi-1.0.dist-info", b"")],
    )
    assert [f.name for f in detect.scan_image(layout, digest, _spec())] == ["certifi"]


def test_a_layers_findings_are_recorded_and_reused(tmp_path):
    layout, digest = _image(tmp_path, [("var/task/certifi-1.0.dist-info/METADATA", CERTIFI_METADATA)])
    cache = tmp_path / "scans"
    first = detect.scan_image(layout, digest, _spec(), cache)
    assert len(list(cache.iterdir())) == 1
    with patch.object(detect, "scan_layer", side_effect=AssertionError("read again")):
        assert detect.scan_image(layout, digest, _spec(), cache) == first


def test_a_zip_is_read_as_unpacked_in_the_task_root(tmp_path):
    path = tmp_path / "f.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("certifi-1.0.dist-info/METADATA", CERTIFI_METADATA)
        archive.writestr("index.py", "x")
    assert [(f.name, f.path) for f in detect.scan_zip(path, _spec())] == [
        ("certifi", "var/task/certifi-1.0.dist-info/METADATA")
    ]


def test_a_component_the_spec_does_not_list_for_the_group_is_a_problem():
    findings = {"fn.x86_64": [detect.Finding("certifi", "2.0", "var/task/certifi-2.0.dist-info/METADATA",
                                             "pypi", "MPL-2.0")]}
    spec = _spec(_package("certifi", "1.0", b"src"))
    (problem,) = detect.check_group(spec, "lambda", findings, complete=False)
    assert "certifi 2.0" in problem and "at 1.0 only" in problem
    # Listed for another group only.
    spec = _spec(_package("certifi", "2.0", b"src", groups=["web-ui"]))
    assert "does not list certifi for lambda" in detect.check_group(spec, "lambda", findings, False)[0]
    assert detect.check_group(_spec(_package("certifi", "2.0", b"src")), "lambda", findings, True) == []


def test_a_listed_package_no_artifact_holds_is_a_problem_when_every_artifact_was_read():
    spec = _spec(_package("certifi", "1.0", b"src"))
    assert detect.check_group(spec, "lambda", {"fn": []}, complete=False) == []
    (problem,) = detect.check_group(spec, "lambda", {"fn": []}, complete=True)
    assert "none of its 1 artifact(s) holds" in problem


def test_not_shipped_skips_a_licence_finding_with_its_reason():
    findings = {"lock": [detect.Finding("lightningcss-x", "1", "p", "npm", "MPL-2.0")]}
    reason = "the CSS build tool, which is not part of the bundle at all"
    spec = _spec(notShipped=[{"ecosystem": "npm", "name": "lightningcss*", "reason": reason}])
    assert detect.check_group(spec, "web-ui", findings, complete=True) == []


def test_a_lockfile_reports_runtime_copyleft_packages_only(tmp_path):
    lock = tmp_path / "package-lock.json"
    lock.write_text(json.dumps({"packages": {
        "": {"name": "app"},
        "node_modules/elkjs": {"version": "0.12.1", "license": "EPL-2.0 OR GPL-3.0-or-later"},
        "node_modules/axe-core": {"version": "4", "license": "MPL-2.0", "dev": True},
        "node_modules/lightningcss": {"version": "1", "license": "MPL-2.0", "devOptional": True},
        "node_modules/a/node_modules/@scope/b": {"version": "2", "license": {"type": "LGPL-3.0"}},
        "node_modules/left-pad": {"version": "1", "license": "MIT"},
    }}))
    assert sorted((f.name, f.version) for f in detect.scan_lockfile(lock)) == [("@scope/b", "2"), ("elkjs", "0.12.1")]


def test_a_new_copyleft_runtime_package_in_a_lockfile_fails_the_offline_check(tmp_path):
    """The CI gate: the repository's own check, on a copy with one more package."""
    for relative in REPO_SPEC["lockfiles"]:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads((REPO / relative).read_text(encoding="utf-8"))
        if relative == "lma-ai-stack/source/ui/package-lock.json":
            data["packages"]["node_modules/new-mpl-thing"] = {"version": "1.0.0", "license": "MPL-2.0"}
        target.write_text(json.dumps(data))
    data = copy.deepcopy(REPO_SPEC)
    for group in data["groups"].values():
        group.pop("notice", None)
    # The ffmpeg archive's build script is generated from a Dockerfile this copy lacks.
    data["packages"] = [p for p in data["packages"] if not p.get("buildFrom")]
    (tmp_path / spec_module.SPEC_FILE).write_text(json.dumps(data))
    # ...and the licence files the Lambda images copy.
    copies = {f["copy"] for p in data["packages"] for f in p.get("licenceFiles", []) if f.get("copy")}
    for relative in copies:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_bytes((REPO / relative).read_bytes())
    problems = cli.offline_problems(tmp_path)
    assert len(problems) == 1 and "new-mpl-thing 1.0.0" in problems[0]


def test_a_vendored_list_and_a_lockfile_of_one_group_are_checked_together(tmp_path):
    (tmp_path / "package-lock.json").write_text(json.dumps({"packages": {
        "node_modules/elkjs": {"version": "0.1", "license": "EPL-2.0"}}}))
    (tmp_path / "vendored.json").write_text(json.dumps([
        {"name": "DOMPurify", "version": "3.4.15", "license": "MPL-2.0 OR Apache-2.0"},
        {"name": "marked", "version": "11", "license": "MIT"}]))
    elkjs = _package("elkjs", "0.1", b"js", groups=["web-ui"], ext="tgz", ecosystem="npm")
    vendored = _package("dompurify", "3.4.15", b"dp", groups=["web-ui"], ext="tgz", ecosystem="npm")
    lockfiles = {"package-lock.json": "web-ui", "vendored.json": "web-ui"}
    assert detect.check_listings(_spec(elkjs, vendored, lockfiles=lockfiles), tmp_path) == []
    (problem,) = detect.check_listings(_spec(elkjs, lockfiles=lockfiles), tmp_path)
    assert "dompurify 3.4.15" in problem and "vendored.json" in problem


def test_the_web_ui_notice_is_the_data_its_notice_generator_reads():
    elkjs = _package("elkjs", "0.1", b"js", groups=["web-ui"], ext="tgz", ecosystem="npm")
    data = json.loads(spec_module.render_notice_json(_spec(elkjs), "web-ui"))
    assert data["releaseLocation"] == "https://s3.us-east-1.amazonaws.com/release/artifacts/lma"
    assert data["packages"] == [{"name": "elkjs", "version": "0.1", "file": "elkjs-0.1.tgz",
                                 "sha256": _sha(b"js"), "licence": "MPL-2.0"}]


def test_the_publish_refuses_an_image_with_a_component_without_a_source(tmp_path):
    (tmp_path / spec_module.SPEC_FILE).write_text(json.dumps(_spec_data()))
    _, digest = _image(tmp_path / "layout", [("var/task/certifi-1.0.dist-info/METADATA", CERTIFI_METADATA)])
    with pytest.raises(LMAPublishError, match="without a source in the release.*certifi 1.0"):
        publish_module.check_shipped_sources(tmp_path, "lambda", layout_dir=tmp_path / "layout",
                                             images={"fn.x86_64": digest})
    (tmp_path / spec_module.SPEC_FILE).write_text(json.dumps(_spec_data(_package("certifi", "1.0", b"src"))))
    found = publish_module.check_shipped_sources(tmp_path, "lambda", layout_dir=tmp_path / "layout",
                                                 images={"fn.x86_64": digest})
    assert [f.name for f in found["fn.x86_64"]] == ["certifi"]


# ── Licence files ────────────────────────────────────────────

GPL_TEXT = b"GNU GENERAL PUBLIC LICENSE\nVersion 3\n"
GDBM = b'\x7fELF..{"type":"rpm","name":"gdbm","version":"1.19-2.amzn2023.0.2","architecture":"x86_64"}'
GDBM_COPYING = "usr/share/doc/lma/gdbm/COPYING"


def _gdbm(**extra):
    licence_files = [{"path": GDBM_COPYING, "sha256": _sha(GPL_TEXT), "from": "gdbm-1.19/COPYING",
                      "copy": "notices/gdbm/COPYING"}]
    return _package("gdbm", "1.19-2.amzn2023.0.2", b"src", ext="src.rpm", ecosystem="amazonlinux",
                    licenceFiles=licence_files, **extra)


def test_an_image_that_holds_a_package_carries_its_pinned_licence_files(tmp_path):
    spec = _spec(_gdbm())
    layout, digest = _image(tmp_path, [("var/lang/lib/libgdbm.so.6.0.0", GDBM)], [(GDBM_COPYING, GPL_TEXT)])
    findings = detect.scan_image(layout, digest, spec)
    assert {(f.kind, f.name) for f in findings} == {("amazonlinux", "gdbm"), ("licence-file", "gdbm")}
    assert detect.check_group(spec, "lambda", {"fn.x86_64": findings}, complete=True) == []


def test_an_image_without_a_packages_licence_file_is_a_problem(tmp_path):
    spec = _spec(_gdbm())
    layout, digest = _image(tmp_path, [("var/lang/lib/libgdbm.so.6.0.0", GDBM)])
    findings = {"fn.x86_64": detect.scan_image(layout, digest, spec)}
    (problem,) = detect.check_group(spec, "lambda", findings, complete=True)
    assert "fn.x86_64 holds gdbm 1.19-2.amzn2023.0.2 but not its licence file /" + GDBM_COPYING in problem


def test_a_licence_file_with_other_bytes_is_a_problem(tmp_path):
    spec = _spec(_gdbm())
    layout, digest = _image(tmp_path, [("var/lang/lib/libgdbm.so.6.0.0", GDBM), (GDBM_COPYING, b"other")])
    findings = {"fn.arm64": detect.scan_image(layout, digest, spec)}
    (problem,) = detect.check_group(spec, "lambda", findings, complete=True)
    assert "does not have the SHA-256" in problem and "gdbm-1.19/COPYING" in problem


def test_a_licence_file_alone_does_not_count_as_holding_the_package(tmp_path):
    """A zip or image without the library needs no licence file, and the licence file
    does not stand in for the library in the completeness check."""
    spec = _spec(_gdbm())
    layout, digest = _image(tmp_path, [(GDBM_COPYING, GPL_TEXT)])
    findings = {"fn.x86_64": detect.scan_image(layout, digest, spec)}
    (problem,) = detect.check_group(spec, "lambda", findings, complete=True)
    assert "which none of its 1 artifact(s) holds" in problem


def test_the_publish_refuses_a_lambda_image_without_the_licence_files(tmp_path):
    (tmp_path / spec_module.SPEC_FILE).write_text(json.dumps(_spec_data(_gdbm())))
    _, digest = _image(tmp_path / "layout", [("var/lang/lib/libgdbm.so.6.0.0", GDBM)])
    with pytest.raises(LMAPublishError, match="not its licence file /usr/share/doc/lma/gdbm/COPYING"):
        publish_module.check_shipped_sources(tmp_path, "lambda", layout_dir=tmp_path / "layout",
                                             images={"fn.x86_64": digest})


def test_a_checked_in_licence_copy_that_differs_from_its_pin_fails_the_offline_check(tmp_path):
    spec = _spec(_gdbm())
    assert spec_module.stale_licence_copies(spec, tmp_path) == [
        "gdbm 1.19-2.amzn2023.0.2: notices/gdbm/COPYING is missing"
    ]
    (tmp_path / "notices" / "gdbm").mkdir(parents=True)
    (tmp_path / "notices" / "gdbm" / "COPYING").write_bytes(GPL_TEXT)
    assert spec_module.stale_licence_copies(spec, tmp_path) == []
    (tmp_path / "notices" / "gdbm" / "COPYING").write_bytes(b"edited")
    assert "does not have the SHA-256" in spec_module.stale_licence_copies(spec, tmp_path)[0]


def test_a_licence_file_path_outside_the_image_tree_is_refused():
    bad = _gdbm()
    bad["licenceFiles"][0]["copy"] = "../outside"
    with pytest.raises(SourcesError, match="without '..'"):
        parse_spec(json.dumps(_spec_data(bad)))


def test_the_repository_pins_the_base_images_licence_files_from_its_source_rpms():
    spec = spec_module.load_spec(REPO)
    pinned = {p.name: [f.path for f in p.licence_files] for p in spec.packages if p.licence_files}
    assert pinned == {
        "readline": ["usr/share/licenses/readline/COPYING"],
        "gdbm": ["usr/share/doc/lma/gdbm/COPYING"],
        "libxcrypt": [f"usr/share/doc/lma/libxcrypt/{n}" for n in ("AUTHORS", "COPYING.LIB", "LICENSING")],
    }
    for package in spec.packages:
        for item in package.licence_files:
            assert package.downloads[0].name in item.origin
    assert spec_module.stale_licence_copies(spec, REPO) == []


# ── Collection ───────────────────────────────────────────────


class FakeWeb:
    def __init__(self, files: dict):
        self.files = files
        self.calls = []

    def __call__(self, url: str, dest: Path) -> None:
        self.calls.append(url)
        if url not in self.files:
            raise SourcesError(f"{url}: HTTP Error 404")
        dest.write_bytes(self.files[url])


def test_a_source_is_checked_and_a_mirror_with_other_bytes_is_skipped(tmp_path):
    package = _package("certifi", "1.0", b"the source")
    web = FakeWeb({"https://a.example/certifi-1.0": b"tampered", "https://b.example/certifi-1.0": b"the source"})
    (pkg,) = _spec(package).packages
    path = collect.materialize(pkg, tmp_path, tmp_path / "cache", web)
    assert path.read_bytes() == b"the source"
    # Kept by its SHA-256: a second publish does not download it again.
    assert collect.materialize(pkg, tmp_path, tmp_path / "cache", FakeWeb({})) == path


def test_a_source_that_cannot_be_fetched_fails_with_every_reason(tmp_path):
    (pkg,) = _spec(_package("certifi", "1.0", b"the source")).packages
    web = FakeWeb({"https://a.example/certifi-1.0": b"tampered"})
    with pytest.raises(SourcesError, match="could not be fetched.*has SHA-256.*404"):
        collect.materialize(pkg, tmp_path, tmp_path / "cache", web)


DOCKERFILE = """\
FROM node:22 AS builder
RUN true

# a comment about the stage
FROM debian:bookworm-slim AS ffmpeg-build
RUN set -eux; \\
    apt-get -y install --no-install-recommends \\
        build-essential nasm; \\
    apt-get source ffmpeg; \\
    # a comment
    ./configure \\
        --disable-everything \\
        --enable-muxer=mp4 \\
        --disable-ffplay; \\
    make

# Now the runtime
FROM node:22-slim AS runtime
"""


def _archive_package(tmp_path, dockerfile=DOCKERFILE):
    (tmp_path / "Dockerfile").write_text(dockerfile)
    files = {"ffmpeg_1.0-1.dsc": b"dsc", "ffmpeg_1.0.orig.tar.xz": b"orig", "ffmpeg_1.0.orig.tar.xz.asc": b"sig",
             "ffmpeg_1.0-1.debian.tar.xz": b"debian"}
    entry = {
        "name": "ffmpeg", "version": "7:1.0-1", "ecosystem": "debian-source", "licence": "LGPL-2.1-or-later",
        "groups": ["lambda"], "ext": "tar", "sha256": "0" * 64, "size": 0,
        "downloads": [{"name": n, "urls": [f"https://deb.example/{n}"], "sha256": _sha(d), "size": len(d)}
                      for n, d in files.items()],
        "buildFrom": {"dockerfile": "Dockerfile", "stage": "ffmpeg-build", "generatedSha256": "0" * 64},
    }
    web = FakeWeb({f"https://deb.example/{n}": d for n, d in files.items()})
    return entry, web


def test_an_archive_holds_the_source_package_and_the_stages_build_script(tmp_path):
    entry, web = _archive_package(tmp_path)
    (pkg,) = _spec(entry).packages
    path = collect.materialize(pkg, tmp_path, tmp_path / "cache", web, check=False)
    with tarfile.open(path) as archive:
        names = archive.getnames()
        script = archive.extractfile("ffmpeg-1.0-1/build.sh").read().decode()
        stage = archive.extractfile("ffmpeg-1.0-1/ffmpeg-build.Dockerfile").read().decode()
    assert names == ["ffmpeg-1.0-1"] + [f"ffmpeg-1.0-1/{n}" for n in sorted(
        ["build.sh", "ffmpeg-build.Dockerfile", "ffmpeg_1.0-1.dsc", "ffmpeg_1.0.orig.tar.xz",
         "ffmpeg_1.0.orig.tar.xz.asc", "ffmpeg_1.0-1.debian.tar.xz"])]
    assert "dpkg-source -x ffmpeg_1.0-1.dsc ffmpeg-1.0" in script
    assert "    --disable-everything \\\n    --enable-muxer=mp4 \\\n    --disable-ffplay\n" in script
    assert "#   build-essential nasm" in script and "a comment" not in script
    assert stage.startswith("FROM debian:bookworm-slim AS ffmpeg-build") and "runtime" not in stage


def test_an_archive_is_the_same_bytes_every_time_and_pinned(tmp_path):
    entry, web = _archive_package(tmp_path)
    (pkg,) = _spec(entry).packages
    first = collect.materialize(pkg, tmp_path, tmp_path / "one", web, check=False).read_bytes()
    second = collect.materialize(pkg, tmp_path, tmp_path / "two", web, check=False).read_bytes()
    assert first == second
    entry["sha256"], entry["size"] = _sha(first), len(first)
    entry["buildFrom"]["generatedSha256"] = collect.generated_sha256(collect.generated_files(pkg, tmp_path))
    (pinned,) = _spec(entry).packages
    assert collect.materialize(pinned, tmp_path, tmp_path / "three", web).read_bytes() == first


def test_a_changed_configure_flag_fails_until_the_archive_is_pinned_again(tmp_path):
    entry, web = _archive_package(tmp_path)
    (pkg,) = _spec(entry).packages
    entry["buildFrom"]["generatedSha256"] = collect.generated_sha256(collect.generated_files(pkg, tmp_path))
    (tmp_path / "Dockerfile").write_text(DOCKERFILE.replace("--enable-muxer=mp4", "--enable-muxer=mp4,mov"))
    (pkg,) = _spec(entry).packages
    with pytest.raises(SourcesError, match="build script generated from Dockerfile changed"):
        collect.materialize(pkg, tmp_path, tmp_path / "cache", web)


# ── Upload and manifest ──────────────────────────────────────


class FakeS3:
    def __init__(self):
        self.objects: dict = {}
        self.uploads: list = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"Metadata": self.objects[Key][1]}

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.uploads.append(key)
        self.objects[key] = (Path(path).read_bytes(), (ExtraArgs or {}).get("Metadata", {}))

    def put_object(self, Bucket, Key, Body, ContentType, Metadata):
        self.uploads.append(Key)
        self.objects[Key] = (Body, Metadata)


def _two_packages():
    certifi = _package("certifi", "1.0", b"certifi source", groups=["lambda", "web-ui"])
    elkjs = _package("elkjs", "0.1", b"elkjs source", groups=["web-ui"], ext="tgz", ecosystem="npm")
    web = FakeWeb({u: d for d, p in ((b"certifi source", certifi), (b"elkjs source", elkjs))
                   for u in p["downloads"][0]["urls"]})
    return _spec(certifi, elkjs), web


def test_each_source_is_uploaded_once_with_a_manifest(tmp_path):
    spec, web = _two_packages()
    s3 = FakeS3()
    document = collect.publish_sources(s3, "bucket", "lma/1.2.3", spec, tmp_path, tmp_path / "cache", "1.2.3", web)
    assert s3.uploads == ["lma/1.2.3/sources/certifi-1.0.tar.gz", "lma/1.2.3/sources/elkjs-0.1.tgz",
                          "lma/1.2.3/sources/SOURCES-MANIFEST.json"]
    # One file per package although certifi is in two groups.
    assert s3.objects["lma/1.2.3/sources/certifi-1.0.tar.gz"] == (b"certifi source", {"sha256": _sha(b"certifi source")})
    manifest = json.loads(s3.objects["lma/1.2.3/sources/SOURCES-MANIFEST.json"][0])
    assert manifest == document and manifest["lmaVersion"] == "1.2.3" and manifest["specSha256"] == spec.sha256
    certifi = manifest["packages"][0]
    assert (certifi["name"], certifi["version"], certifi["licence"]) == ("certifi", "1.0", "MPL-2.0")
    assert [i["group"] for i in certifi["images"]] == ["lambda", "web-ui"]
    assert certifi["files"] == [{"path": "sources/certifi-1.0.tar.gz", "sha256": _sha(b"certifi source"),
                                 "size": len(b"certifi source")}]
    # A second publish to the same prefix uploads only the manifest again.
    s3.uploads.clear()
    collect.publish_sources(s3, "bucket", "lma/1.2.3", spec, tmp_path, tmp_path / "cache", "1.2.3", FakeWeb({}))
    assert s3.uploads == ["lma/1.2.3/sources/SOURCES-MANIFEST.json"]


def test_a_missing_source_uploads_nothing_and_fails(tmp_path):
    spec, web = _two_packages()
    del web.files["https://a.example/elkjs-0.1"], web.files["https://b.example/elkjs-0.1"]
    s3 = FakeS3()
    with pytest.raises(SourcesError, match="elkjs 0.1"):
        collect.publish_sources(s3, "bucket", "lma/1", spec, tmp_path, tmp_path / "cache", "1", web)
    assert s3.uploads == []


def test_the_publish_fails_and_keeps_its_main_template_when_a_source_is_missing(tmp_path):
    publisher = publish_module.Publisher(MagicMock())
    (tmp_path / spec_module.SPEC_FILE).write_text(json.dumps(_spec_data(_package("certifi", "1.0", b"x"))))
    with patch.object(publish_module.sources_collect, "http_fetch", FakeWeb({})), patch.object(
        publish_module.Publisher, "_s3", FakeS3()
    ), pytest.raises(LMAPublishError, match="third-party sources: the source certifi 1.0"):
        publisher._publish_release_sources(tmp_path, "bucket", "lma/1", "1")


def test_a_web_ui_lockfile_package_without_a_source_fails_the_publish(tmp_path):
    lock = tmp_path / "ui" / "package-lock.json"
    lock.parent.mkdir()
    lock.write_text(json.dumps({"packages": {"node_modules/elkjs": {"version": "0.2", "license": "EPL-2.0"}}}))
    data = _spec_data(lockfiles={"ui/package-lock.json": "web-ui"})
    (tmp_path / spec_module.SPEC_FILE).write_text(json.dumps(data))
    with patch.object(publish_module.Publisher, "_s3", FakeS3()), pytest.raises(LMAPublishError, match="elkjs 0.2"):
        publish_module.Publisher(MagicMock())._publish_release_sources(tmp_path, "b", "lma/1", "1")


def test_a_public_publish_makes_sources_as_readable_as_the_images():
    keys = ["lma/1/images/blobs/sha256/abc", "lma/1/sources/certifi-1.0.tar.gz",
            "lma/1/sources/SOURCES-MANIFEST.json"]
    s3 = MagicMock()
    s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": k} for k in keys]}]
    with patch.object(publish_module.Publisher, "_s3", s3):
        publish_module.Publisher(MagicMock())._set_public_acls("bucket", "lma/1", "lma")
    acl = {c.kwargs["Key"]: c.kwargs["ACL"] for c in s3.put_object_acl.call_args_list}
    assert acl == {**{k: "public-read" for k in keys}, "lma/lma-main.yaml": "public-read"}


def test_the_publish_sets_no_lifecycle_rule_on_the_release_bucket():
    """A tripwire, not a proof: no SDK code names the lifecycle configuration calls.
    Release artifacts and sources/ are kept indefinitely (docs/deployment-artifacts.md)."""
    for path in (REPO / "lib" / "lma_sdk" / "lma_sdk").rglob("*.py"):
        assert "lifecycle_configuration" not in path.read_text(encoding="utf-8"), path
    assert "sources/" in (REPO / "docs" / "deployment-artifacts.md").read_text(encoding="utf-8")


def test_every_lambda_image_carries_the_lambda_groups_notice():
    spec = spec_module.load_spec(REPO)
    text = render_notice(spec, "lambda")
    for name in ("readline", "gdbm", "libxcrypt", "python 3.12.16", "certifi"):
        assert name in text
    assert io.StringIO(text).readline().startswith("Source code of the third-party components")


# ── Pinning a new version ────────────────────────────────────


def test_a_new_pypi_version_is_resolved_from_the_index_not_by_rewriting_the_url():
    old = _package("certifi", "1.0", b"src", where={"lambda": "/var/task/certifi"},
                   upstream="https://pypi.org/project/certifi/1.0/")
    index = {"urls": [{"packagetype": "bdist_wheel", "filename": "w.whl", "url": "https://x/w.whl"},
                      {"packagetype": "sdist", "filename": "certifi-2.0.tar.gz",
                       "url": "https://files.pythonhosted.org/packages/ab/cd/certifi-2.0.tar.gz",
                       "digests": {"sha256": "f" * 64}}]}
    with patch.object(cli, "_get_json", return_value=index) as get:
        new, sha256, integrity = cli.new_entry(old, "2.0")
    get.assert_called_once_with("https://pypi.org/pypi/certifi/2.0/json")
    assert new["downloads"] == [{"name": "certifi-2.0.tar.gz", "sha256": "0" * 64, "size": 0,
                                 "urls": ["https://files.pythonhosted.org/packages/ab/cd/certifi-2.0.tar.gz"]}]
    assert (new["version"], new["upstream"], sha256, integrity) == (
        "2.0", "https://pypi.org/project/certifi/2.0/", "f" * 64, "")
    # The where text is left for a person to check.
    assert new["where"] == {"lambda": "/var/task/certifi"}


def test_a_new_npm_and_nodejs_version_carry_the_publishers_checksums():
    old = _package("@novnc/novnc", "1.0", b"x", ext="tgz", ecosystem="npm")
    dist = {"dist": {"tarball": "https://registry.npmjs.org/@novnc/novnc/-/novnc-1.1.tgz", "integrity": "sha512-abc"}}
    with patch.object(cli, "_get_json", return_value=dist):
        new, sha256, integrity = cli.new_entry(old, "1.1")
    assert new["downloads"][0]["name"] == "novnc-1.1.tgz" and (sha256, integrity) == ("", "sha512-abc")
    old = _package("nodejs", "22.1.0", b"x", ext="tar.xz", ecosystem="nodejs")
    with patch.object(cli, "_nodejs_sha256", return_value="e" * 64):
        new, sha256, _ = cli.new_entry(old, "22.2.0")
    assert new["downloads"][0]["urls"] == ["https://nodejs.org/dist/v22.2.0/node-v22.2.0.tar.xz"]
    assert sha256 == "e" * 64


def test_a_source_rpm_or_an_archive_is_not_guessed(tmp_path):
    with pytest.raises(SourcesError, match="dnf download --source"):
        cli.new_entry(_package("readline", "8.1-2", b"x", ext="src.rpm", ecosystem="amazonlinux"), "8.1-3")
    entry, _ = _archive_package(tmp_path)
    with pytest.raises(SourcesError, match="by hand"):
        cli.new_entry(entry, "7:1.0-2")


def test_every_container_image_has_a_sources_group():
    keys = {key for images in publish_module.CONTAINER_IMAGES.values() for key, _, _ in images}
    assert keys == set(publish_module.SOURCES_IMAGE_GROUPS)
    spec = spec_module.load_spec(REPO)
    assert set(publish_module.SOURCES_IMAGE_GROUPS.values()) | {publish_module.SOURCES_LAMBDA_GROUP} <= set(spec.groups)
