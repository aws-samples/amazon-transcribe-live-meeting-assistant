# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Debian packages the image bootstrap unpacks into a published image (ffmpeg's)."""

import copy
import hashlib
import io
import tarfile

import pytest
from lma_sdk._core.image_bootstrap import components as comp

from tests.test_image_bootstrap_components import Opener, read_layer

BASE = "https://snapshot.debian.org/archive/"


def _tar_xz(entries):
    """A .tar.xz of (name, bytes | None for a directory | ("link", target) | ("hard", target), mode)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as out:
        for name, data, mode in entries:
            info = tarfile.TarInfo(name)
            info.mode, info.mtime = mode, 1_700_000_000
            if data is None:
                info.type = tarfile.DIRTYPE
                out.addfile(info)
            elif isinstance(data, tuple):
                info.type = tarfile.SYMTYPE if data[0] == "link" else tarfile.LNKTYPE
                info.linkname = data[1]
                out.addfile(info)
            else:
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def make_deb(package, version, arch, entries, data_name="data.tar.xz"):
    """A .deb as dpkg-deb writes it: ar of debian-binary, control.tar.xz and data.tar.*."""
    control = f"Package: {package}\nVersion: {version}\nArchitecture: {arch}\n".encode()
    members = [
        ("debian-binary", b"2.0\n"),
        ("control.tar.xz", _tar_xz([("./", None, 0o755), ("./control", control, 0o644)])),
        (data_name, _tar_xz([("./", None, 0o755)] + entries)),
    ]
    out = io.BytesIO()
    out.write(b"!<arch>\n")
    for name, data in members:
        header = f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode()
        out.write(header + data + (b"\n" if len(data) % 2 else b""))
    return out.getvalue()


FFMPEG = make_deb("ffmpeg", "7:7.1.6-0+deb13u1", "amd64", [
    ("./usr/", None, 0o755), ("./usr/bin/", None, 0o755),
    ("./usr/bin/ffmpeg", b"ffmpeg binary", 0o755),
    ("./usr/share/doc/ffmpeg/copyright", b"GPL-2+", 0o644),
    ("./usr/share/doc/ffmpeg/changelog.Debian.gz", b"log", 0o644),
    ("./usr/share/man/man1/ffmpeg.1.gz", b"man", 0o644),
])
LIBAV = make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64", [
    ("./usr/lib/x86_64-linux-gnu/libavcodec.so.61.19.101", b"codec", 0o644),
    ("./usr/lib/x86_64-linux-gnu/libavcodec.so.61", ("link", "libavcodec.so.61.19.101"), 0o777),
    ("./lib/x86_64-linux-gnu/libold.so.1", b"old", 0o644),
    ("./usr/share/doc/libavcodec61", ("link", "ffmpeg"), 0o777),
    ("./usr/lib/x86_64-linux-gnu/libavcodec.so", ("link", "/usr/lib/x86_64-linux-gnu/libavcodec.so.61"), 0o777),
])
DATA = make_deb("libzvbi-common", "0.2.44-1", "all", [("./usr/share/zvbi/table", b"t", 0o644)])


def url_of(name):
    return f"debian/20261206T150553Z/pool/main/f/ffmpeg/{name}"


def package(name, version, data, file):
    return {"package": name, "version": version, "url": url_of(file),
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


PACKAGES = [
    package("ffmpeg", "7:7.1.6-0+deb13u1", FFMPEG, "ffmpeg_7.1.6-0+deb13u1_amd64.deb"),
    package("libavcodec61", "7:7.1.6-0+deb13u1", LIBAV, "libavcodec61_7.1.6-0+deb13u1_amd64.deb"),
    package("libzvbi-common", "0.2.44-1", DATA, "libzvbi-common_0.2.44-1_all.deb"),
]
FILES = {BASE + url_of(f): d for f, d in (
    ("ffmpeg_7.1.6-0+deb13u1_amd64.deb", FFMPEG),
    ("libavcodec61_7.1.6-0+deb13u1_amd64.deb", LIBAV),
    ("libzvbi-common_0.2.44-1_all.deb", DATA),
)}


def spec_for(packages=None, **changes):
    component = {
        "name": "ffmpeg (Debian packages)", "kind": "debian", "path": "opt/lma-ffmpeg", "uid": 0, "gid": 0,
        "statusDirectory": "var/lib/dpkg/status.d", "baseUrl": BASE,
        "exclude": ["usr/share/doc/*", "usr/share/man/*"], "include": ["usr/share/doc/*/copyright"],
        "architectures": {"amd64": {"packages": packages or PACKAGES}},
    }
    component.update(changes)
    return {
        "schemaVersion": 1, "image": "virtual-participant",
        "owner": {"uid": 1000, "gid": 1000, "user": "appuser", "group": "appuser"},
        "directories": [{"path": p, "uid": 0, "gid": 0, "mode": "0755"}
                        for p in ("opt", "var", "var/lib", "var/lib/dpkg")],
        "components": [component],
    }


def build(tmp_path, spec=None, files=None):
    components = comp.resolve_components(spec or spec_for(), "amd64")
    archives = {
        c.name: comp.download_component(c, str(tmp_path), opener=Opener(files or FILES), log=lambda _: None)
        for c in components.components
    }
    return comp.build_layer(components, archives, str(tmp_path / "layer.tar.gz"))


# --- the spec ------------------------------------------------------------------------


def test_a_debian_component_resolves_each_package_url_under_the_base():
    (component,) = comp.resolve_components(spec_for(), "amd64").components

    assert component.kind == "debian" and component.path == "opt/lma-ffmpeg"
    assert (component.uid, component.gid) == (0, 0)
    assert [p.package for p in component.packages] == ["ffmpeg", "libavcodec61", "libzvbi-common"]
    assert component.packages[0].url == BASE + url_of("ffmpeg_7.1.6-0+deb13u1_amd64.deb")
    assert component.size == len(FFMPEG) + len(LIBAV) + len(DATA)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda p: p[0].update(url="http://snapshot.debian.org/x.deb"), "is not https"),
        (lambda p: p[0].update(url="https://deb.example.com/x.deb"), "is not https"),
        (lambda p: p[0].update(package="FFmpeg"), "is not a Debian name"),
        (lambda p: p[0].update(sha256="00"), "sha256"),
        (lambda p: p.append(dict(p[0])), "names a package twice"),
        (lambda p: p.clear(), "lists no package"),
    ],
)
def test_a_malformed_package_is_refused(change, message):
    packages = copy.deepcopy(PACKAGES)
    change(packages)
    spec = spec_for(packages)
    if not packages:
        spec["components"][0]["architectures"]["amd64"]["packages"] = []

    with pytest.raises(comp.ComponentError, match=message):
        comp.resolve_components(spec, "amd64")


def test_the_completion_key_changes_with_any_package():
    one = comp.resolve_components(spec_for(), "amd64")
    packages = copy.deepcopy(PACKAGES)
    packages[2]["version"] = "0.2.44-2"
    other = comp.resolve_components(spec_for(packages), "amd64")

    assert comp.completion_key("sha256:" + "a" * 64, one) != comp.completion_key("sha256:" + "a" * 64, other)


# --- downloads -----------------------------------------------------------------------


def test_each_package_is_downloaded_and_checked(tmp_path):
    (component,) = comp.resolve_components(spec_for(), "amd64").components
    opener = Opener(FILES)

    directory = comp.download_component(component, str(tmp_path), opener=opener, log=lambda _: None)

    assert sorted(opener.requests) == sorted(FILES)
    for p in component.packages:
        with open(f"{directory}/{p.sha256}.deb", "rb") as handle:
            assert hashlib.sha256(handle.read()).hexdigest() == p.sha256


def test_a_package_whose_sha256_differs_is_refused(tmp_path):
    (component,) = comp.resolve_components(spec_for(), "amd64").components
    files = dict(FILES, **{component.packages[1].url: LIBAV[:-1] + b"x"})

    with pytest.raises(comp.ChecksumError, match="libavcodec61"):
        comp.download_component(component, str(tmp_path), opener=Opener(files), log=lambda _: None)


# --- the layer -----------------------------------------------------------------------


def test_the_packages_are_unpacked_under_the_component_path_as_root(tmp_path):
    entries = read_layer(build(tmp_path).path)

    member, data = entries["opt/lma-ffmpeg/usr/bin/ffmpeg"]
    assert data == b"ffmpeg binary" and member.mode == 0o755 and (member.uid, member.gid) == (0, 0)
    assert member.uname == "root"
    assert entries["opt/lma-ffmpeg/usr/lib/x86_64-linux-gnu/libavcodec.so.61.19.101"][0].mode == 0o644
    link = entries["opt/lma-ffmpeg/usr/lib/x86_64-linux-gnu/libavcodec.so.61"][0]
    assert link.issym() and link.linkname == "libavcodec.so.61.19.101"
    assert entries["opt/lma-ffmpeg/usr/share/zvbi/table"][1] == b"t"
    dirs = {n: m for n, (m, _) in entries.items() if m.isdir()}
    assert all((m.uid, m.mode) == (0, 0o755) for m in dirs.values())
    assert "opt" in dirs and "opt/lma-ffmpeg/usr/lib/x86_64-linux-gnu" in dirs


def test_the_merged_usr_directories_go_under_usr_and_never_replace_a_link(tmp_path):
    entries = read_layer(build(tmp_path).path)

    assert "opt/lma-ffmpeg/usr/lib/x86_64-linux-gnu/libold.so.1" in entries
    assert not any(n == "opt/lma-ffmpeg/lib" or n.startswith("opt/lma-ffmpeg/lib/") for n in entries)
    assert all(n.startswith(("opt", "var")) for n in entries)


def test_the_slim_images_dpkg_rules_keep_the_copyright_files_only(tmp_path):
    entries = read_layer(build(tmp_path).path)

    assert entries["opt/lma-ffmpeg/usr/share/doc/ffmpeg/copyright"][1] == b"GPL-2+"
    assert "opt/lma-ffmpeg/usr/share/doc/ffmpeg/changelog.Debian.gz" not in entries
    assert not any("/usr/share/man/" in n for n in entries)


def test_an_absolute_link_is_rewritten_inside_the_component(tmp_path):
    entries = read_layer(build(tmp_path).path)
    link = entries["opt/lma-ffmpeg/usr/lib/x86_64-linux-gnu/libavcodec.so"][0]

    assert link.linkname == "libavcodec.so.61"
    # A link the slim image's rules leave out is left out like a file.
    assert "opt/lma-ffmpeg/usr/share/doc/libavcodec61" not in entries


def test_the_layer_lists_the_packages_it_unpacked(tmp_path):
    text = read_layer(build(tmp_path).path)["opt/lma-ffmpeg/DEBIAN-PACKAGES.txt"][1].decode()

    lines = [line for line in text.splitlines() if not line.startswith("#")]
    assert lines[0] == (
        f"ffmpeg 7:7.1.6-0+deb13u1 amd64 {PACKAGES[0]['sha256']} {BASE + PACKAGES[0]['url']}"
    )
    assert len(lines) == 3 and lines[2].startswith("libzvbi-common 0.2.44-1 all ")


def test_the_layer_is_repeatable(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    assert build(tmp_path / "a").digest == build(tmp_path / "b").digest


def _with(deb, name="libavcodec61", version="7:7.1.6-0+deb13u1"):
    packages = copy.deepcopy(PACKAGES)
    packages[1] = package(name, version, deb, "libavcodec61_7.1.6-0+deb13u1_amd64.deb")
    files = dict(FILES, **{BASE + packages[1]["url"]: deb})
    return spec_for(packages), files


@pytest.mark.parametrize(
    ("deb", "message"),
    [
        (make_deb("libavcodec60", "7:7.1.6-0+deb13u1", "amd64", []), "the spec pins libavcodec61"),
        (make_deb("libavcodec61", "7:7.1.5-0+deb13u1", "amd64", []), "the spec pins libavcodec61"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "arm64", []), "is for arm64"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64",
                  [("./usr/bin/ffmpeg", b"again", 0o755)]), "also in another package"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64",
                  [("./usr/lib/a.so", ("hard", "usr/lib/b.so"), 0o644)]), "not a regular file"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64",
                  [("./usr/lib/x", ("link", "/etc"), 0o777), ("./usr/lib/x/y", b"y", 0o644)]),
         "below the link"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64", [("./usr/../etc/x", b"x", 0o644)]),
         "not a plain relative path"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64",
                  [("./usr/lib/up", ("link", "../../../../etc/passwd"), 0o777)]), "points outside"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64",
                  [("./usr/lib/a", ("link", ".."), 0o777), ("./usr/lib/b", ("link", "a/../../../.."), 0o777)]),
         "points outside"),
        (make_deb("libavcodec61", "7:7.1.6-0+deb13u1", "amd64", [], data_name="data.tar.zst"),
         "is not tar, gzip, xz or bzip2"),
    ],
)
def test_a_package_the_layer_cannot_hold_as_pinned_is_refused(tmp_path, deb, message):
    spec, files = _with(deb)

    with pytest.raises(comp.ComponentError, match=message):
        build(tmp_path, spec, files)


def test_a_file_that_is_not_a_deb_is_refused(tmp_path):
    spec, files = _with(b"<html>not found</html>")

    with pytest.raises(comp.ComponentError, match="not a Debian package"):
        build(tmp_path, spec, files)


def test_each_package_gets_a_status_record_scanners_read(tmp_path):
    entries = read_layer(build(tmp_path).path)

    record = entries["var/lib/dpkg/status.d/ffmpeg"]
    assert (record[0].uid, record[0].mode) == (0, 0o644)
    assert record[1].decode().splitlines()[:2] == ["Package: ffmpeg", "Status: install ok installed"]
    assert "Version: 7:7.1.6-0+deb13u1" in record[1].decode()
    assert {n for n in entries if n.startswith("var/lib/dpkg/status.d/")} == {
        "var/lib/dpkg/status.d/" + p["package"] for p in PACKAGES
    }
    # The directories above it are the image's own, owner and mode as the spec says.
    assert (entries["var/lib/dpkg"][0].uid, entries["var/lib/dpkg"][0].mode) == (0, 0o755)


def test_a_status_directory_the_spec_does_not_describe_the_parents_of_is_refused():
    spec = spec_for()
    spec["directories"] = [d for d in spec["directories"] if d["path"] != "var/lib/dpkg"]

    with pytest.raises(comp.ComponentError, match="owner and mode of var/lib/dpkg"):
        comp.resolve_components(spec, "amd64")


def test_without_a_status_directory_no_record_is_written(tmp_path):
    spec = spec_for(statusDirectory="")

    assert not any(n.startswith("var/lib/dpkg/status.d") for n in read_layer(build(tmp_path, spec).path))


def test_a_download_stops_when_the_invocation_has_too_little_time_left(tmp_path):
    (component,) = comp.resolve_components(spec_for(), "amd64").components
    opener = Opener(FILES)

    with pytest.raises(comp.ComponentError, match="in the time this invocation has left.*outbound HTTPS"):
        comp.download_component(
            component, str(tmp_path), opener=opener, log=lambda _: None,
            deadline=lambda: comp.DOWNLOAD_RESERVE_SECONDS - 1,
        )
    assert opener.requests == []


def test_an_attempt_is_cut_to_the_time_left(tmp_path, monkeypatch):
    (component,) = comp.resolve_components(spec_for(), "amd64").components
    timeouts = []
    real = comp._fetch

    def fetch(opener, item, target, name, timeout=comp.DOWNLOAD_TIMEOUT_SECONDS, deadline=None):
        timeouts.append(timeout)
        return real(opener, item, target, name, timeout, deadline)

    monkeypatch.setattr(comp, "_fetch", fetch)
    comp.download_component(
        component, str(tmp_path), opener=Opener(FILES), log=lambda _: None,
        deadline=lambda: comp.DOWNLOAD_RESERVE_SECONDS + 10,
    )

    assert timeouts and all(t == 10 for t in timeouts)


def test_a_failing_package_stops_the_downloads_still_waiting(tmp_path, monkeypatch):
    import urllib.error

    monkeypatch.setattr(comp, "PACKAGE_DOWNLOAD_WORKERS", 1)
    (component,) = comp.resolve_components(spec_for(), "amd64").components
    files = dict(FILES, **{component.packages[0].url: urllib.error.HTTPError(
        component.packages[0].url, 404, "Not Found", {}, None)})
    opener = Opener(files)

    with pytest.raises(comp.ComponentError, match="cannot download"):
        comp.download_component(component, str(tmp_path), opener=opener, log=lambda _: None)
    # The other packages were waiting behind the one worker and are not fetched.
    assert len(opener.requests) < len(component.packages)


def test_a_transfer_still_running_at_the_reserve_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(comp, "PACKAGE_DOWNLOAD_WORKERS", 1)
    (component,) = comp.resolve_components(spec_for(), "amd64").components
    calls = [0]

    def deadline():
        # The attempt's own check passes; the check after the first chunk read does not.
        calls[0] += 1
        return comp.DOWNLOAD_RESERVE_SECONDS + (10 if calls[0] == 1 else -1)

    with pytest.raises(comp.ComponentError, match="the transfer was still running"):
        comp.download_component(
            component, str(tmp_path), opener=Opener(FILES), log=lambda _: None, deadline=deadline
        )
