# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The image build's choice and check of the Debian packages added at deployment.

backend/scripts/deploy_time_debs.py runs inside the image build; these tests run
it on dpkg databases written here, and check the committed lock against the
deploy-time components spec it must agree with.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

STACK = Path(__file__).resolve().parents[1]
SCRIPT = STACK / "backend" / "scripts" / "deploy_time_debs.py"
LOCK = STACK / "backend" / "deploy-time-debian-packages.json"
SPEC = STACK / "deploy-time-components.json"

_spec = importlib.util.spec_from_file_location("deploy_time_debs", SCRIPT)
debs = importlib.util.module_from_spec(_spec)
sys.modules["deploy_time_debs"] = debs
_spec.loader.exec_module(debs)


def _stanza(name, version="1.0-1", source=None, depends="", provides="", priority="optional", essential=""):
    lines = [f"Package: {name}", "Status: install ok installed", f"Priority: {priority}",
             "Architecture: amd64", f"Version: {version}", "Installed-Size: 10"]
    if essential:
        lines.append(f"Essential: {essential}")
    if source:
        lines.append(f"Source: {source}")
    if depends:
        lines.append(f"Depends: {depends}")
    if provides:
        lines.append(f"Provides: {provides}")
    return "\n".join(lines)


def _status(*stanzas):
    return debs.parse_status("\n\n".join(stanzas) + "\n")


# A small image: pulseaudio needs libasound2-plugins, which the image's stand-in
# package provides (in Debian 13 the real package needs libavcodec); ffmpeg needs
# libavcodec and libx264 through it; coreutils is Essential and auto-marked (as the
# python base image marks it); an orphan is left.
IMAGE = [
    _stanza("coreutils", essential="yes", priority="required"),
    _stanza("libc6", "2.41-12", source="glibc", priority="required"),
    _stanza("pulseaudio", depends="libc6 (>= 2.38), libasound2-plugins"),
    _stanza("lma-vp-no-alsa-plugins", provides="libasound2-plugins"),
    _stanza("ffmpeg", "7:7.1.6-0+deb13u1", depends="libavcodec61 (= 7:7.1.6-0+deb13u1), libsdl2-2.0-0"),
    _stanza("libavcodec61", "7:7.1.6-0+deb13u1", source="ffmpeg", depends="libx264-164 | libx264-dummy, libc6"),
    _stanza("libx264-164", "2:0.164.3108-2+b1", source="x264", depends="libc6 (>= 2.34)"),
    _stanza("libsdl2-2.0-0", depends="libdecor-0-0, libc6"),
    _stanza("libdecor-0-0"),
    _stanza("node-orphan"),
]
AUTO = {"coreutils", "libc6", "libavcodec61", "libx264-164", "libsdl2-2.0-0",
        "libdecor-0-0", "node-orphan"}


def test_the_set_is_ffmpegs_packages_and_what_only_they_need():
    packages = _status(*IMAGE)

    names = debs.deploy_time_set(packages, AUTO)

    assert names == {"ffmpeg", "libavcodec61", "libx264-164", "libsdl2-2.0-0", "libdecor-0-0"}


def test_a_binary_of_ffmpeg_is_in_the_set_even_when_a_package_that_stays_needs_it():
    image = [s for s in IMAGE if "lma-vp-no-alsa-plugins" not in s]
    packages = _status(*image, _stanza("libasound2-plugins", depends="libavcodec61 (>= 7:7.0), libc6"))

    names = debs.deploy_time_set(packages, AUTO | {"libasound2-plugins"})

    assert "libavcodec61" in names and "libasound2-plugins" not in names


def test_the_lock_check_refuses_a_purge_that_would_leave_a_dependency_unmet():
    image = [s for s in IMAGE if "lma-vp-no-alsa-plugins" not in s]
    packages = _status(*image, _stanza("libasound2-plugins", depends="libavcodec61 (>= 7:7.0), libc6"))
    names = debs.deploy_time_set(packages, AUTO | {"libasound2-plugins"})
    lock = _lock(**{n: (packages[n].version, packages[n].depends) for n in names})

    errors, _ = debs.check_against_lock(packages, names, lock, "amd64", from_security=lambda *a: False)

    assert errors == [
        "libasound2-plugins stays and needs libavcodec61 (>= 7:7.0), which only the purged packages provide"
    ]


def test_a_relation_a_staying_package_provides_is_met_after_the_purge():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)

    assert debs.unmet_after_purge(packages, names) == []


def test_the_purge_forces_nothing():
    source = SCRIPT.read_text()

    assert '["dpkg", "--purge", *sorted(names)]' in source
    assert "--force" not in source


def test_essential_and_manual_packages_and_orphans_stay():
    packages = _status(*IMAGE, _stanza("libdecor-user", depends="libdecor-0-0"))

    names = debs.deploy_time_set(packages, AUTO)

    assert {"coreutils", "libc6", "pulseaudio", "lma-vp-no-alsa-plugins", "node-orphan"}.isdisjoint(names)
    # A manually installed package that needs libdecor keeps it in the image.
    assert "libdecor-0-0" not in names and "libsdl2-2.0-0" in names


def test_a_virtual_package_is_followed_to_its_provider():
    packages = _status(
        _stanza("ffmpeg", source="ffmpeg", depends="libjack-0.125"),
        _stanza("libjack-jackd2-0", provides="libjack-0.125"),
    )

    assert debs.deploy_time_set(packages, {"libjack-jackd2-0"}) == {"ffmpeg", "libjack-jackd2-0"}


@pytest.mark.parametrize(
    ("a", "b", "sign"),
    [
        ("1.0", "1.0", 0),
        ("1.0-1", "1.0-2", -1),
        ("7:7.1.6-0+deb13u1", "7:7.1.5-0+deb13u1", 1),
        ("1:1.0", "2.0", 1),
        ("1.0~rc1", "1.0", -1),
        ("2.41-12+deb13u6", "2.41-12", 1),
        ("0.164.3108+git31e19f9-2+b1", "0.164.3108+git31e19f9-2", 1),
        ("1.0a", "1.0", 1),
        ("1.0.1", "1.0a", 1),
    ],
)
def test_versions_compare_as_dpkg_compares_them(a, b, sign):
    result = debs.compare_versions(a, b)
    assert (result > 0) - (result < 0) == sign


def test_relations_read_alternatives_operators_and_architecture_qualifiers():
    clauses = debs.parse_relations("libc6 (>= 2.38), libx264-164 | libx264-dummy, python3:any (<< 3.14)")

    assert clauses == [
        [("libc6", ">=", "2.38")],
        [("libx264-164", "", ""), ("libx264-dummy", "", "")],
        [("python3", "<<", "3.14")],
    ]


def _lock(**rows):
    return {"architectures": {"amd64": [
        {"package": name, "version": version, "depends": depends} for name, (version, depends) in rows.items()
    ]}}


def test_the_lock_check_passes_when_the_pins_match():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    lock = _lock(**{n: (packages[n].version, packages[n].depends) for n in names})

    assert debs.check_against_lock(packages, names, lock, "amd64", from_security=lambda *a: True) == ([], [])


def test_the_lock_check_names_a_package_it_does_not_pin_and_one_it_pins_in_vain():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    rows = {n: (packages[n].version, "") for n in names if n != "libdecor-0-0"}
    rows["libvpl2"] = ("1:2.14.0-1", "")

    errors, _ = debs.check_against_lock(packages, names, _lock(**rows), "amd64", from_security=lambda *a: False)

    assert any("not pinned: libdecor-0-0" in e for e in errors)
    assert any("not installed only for ffmpeg here: libvpl2" in e for e in errors)


def test_a_newer_archive_version_only_warns_while_the_pins_are_satisfied():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    rows = {n: (packages[n].version, packages[n].depends) for n in names}
    rows["libx264-164"] = ("2:0.164.3095-1", "libc6 (>= 2.34)")

    errors, warnings = debs.check_against_lock(
        packages, names, _lock(**rows), "amd64", from_security=lambda name, version: False
    )

    assert errors == []
    assert warnings == ["libx264-164: the archive installed 2:0.164.3108-2+b1, the lock pins 2:0.164.3095-1"]


def test_a_newer_version_from_the_security_archive_stops_the_build():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    rows = {n: (packages[n].version, packages[n].depends) for n in names}
    rows["libx264-164"] = ("2:0.164.3095-1", "libc6 (>= 2.34)")
    asked = []

    errors, warnings = debs.check_against_lock(
        packages, names, _lock(**rows), "amd64",
        from_security=lambda name, version: asked.append((name, version)) or True,
    )

    assert asked == [("libx264-164", "2:0.164.3108-2+b1")]
    assert warnings == [] and errors == [
        "libx264-164: the archive installed 2:0.164.3108-2+b1, the lock pins 2:0.164.3095-1, "
        "and the newer version is a Debian security update; LMA_STALE_DEBIAN_PINS=warn builds with the pins anyway"
    ]


def test_an_older_archive_version_than_the_pin_only_warns():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    rows = {n: (packages[n].version, packages[n].depends) for n in names}
    rows["libdecor-0-0"] = ("1.0-2", "")

    errors, warnings = debs.check_against_lock(
        packages, names, _lock(**rows), "amd64", from_security=lambda name, version: True
    )

    assert errors == [] and len(warnings) == 1


def test_the_security_origin_is_read_from_apt(monkeypatch):
    madison = (
        "    ffmpeg | 7:7.1.6-0+deb13u1 | http://deb.debian.org/debian-security trixie-security/main amd64 Packages\n"
        "    ffmpeg | 7:7.1.3-0+deb13u1 | http://deb.debian.org/debian trixie/main amd64 Packages\n"
    )
    monkeypatch.setattr(
        debs.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": madison})()
    )

    assert debs.security_origin("ffmpeg", "7:7.1.6-0+deb13u1") is True
    assert debs.security_origin("ffmpeg", "7:7.1.3-0+deb13u1") is False


def test_a_pin_whose_relation_the_image_no_longer_satisfies_is_refused():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    rows = {n: (packages[n].version, packages[n].depends) for n in names}
    rows["libx264-164"] = (packages["libx264-164"].version, "libc6 (>= 2.42)")

    errors, _ = debs.check_against_lock(packages, names, _lock(**rows), "amd64", from_security=lambda *a: False)

    assert errors == ["libx264-164 2:0.164.3108-2+b1 needs libc6 (>= 2.42), which nothing here provides"]


# --- the committed pins --------------------------------------------------------


def _debian_component():
    spec = json.loads(SPEC.read_text())
    found = [c for c in spec["components"] if c.get("kind") == "debian"]
    assert len(found) == 1
    return found[0]


def test_the_lock_and_the_spec_pin_the_same_packages_and_versions():
    lock = json.loads(LOCK.read_text())
    component = _debian_component()

    assert set(lock["architectures"]) == set(component["architectures"]) == {"amd64", "arm64"}
    for arch, rows in lock["architectures"].items():
        pinned = component["architectures"][arch]["packages"]
        assert [(r["package"], r["version"]) for r in rows] == [(p["package"], p["version"]) for p in pinned]


def test_the_pins_hold_ffmpeg_and_the_gpl_codec_libraries_and_no_base_package():
    lock = json.loads(LOCK.read_text())
    for arch, rows in lock["architectures"].items():
        names = {r["package"] for r in rows}
        assert {"ffmpeg", "libavcodec61", "libavformat61", "libpostproc58", "libx264-164", "libx265-215"} <= names, arch
        assert {"libc6", "bash", "coreutils", "pulseaudio", "libasound2-plugins", "libpulse0"}.isdisjoint(names), arch
        # Every binary of the ffmpeg source package is pinned.
        assert {r["package"] for r in rows if r["source"] == "ffmpeg"} >= {"ffmpeg", "libavutil59", "libswscale8"}


def test_the_pins_are_snapshot_files_of_the_lock_base_image():
    component = _debian_component()
    lock = json.loads(LOCK.read_text())
    dockerfile = (STACK / "backend" / "Dockerfile").read_text()

    assert f"FROM {lock['baseImage']}\n" in dockerfile
    assert lock["baseImage"].endswith("-trixie")
    assert component["baseUrl"] == "https://snapshot.debian.org/archive/"
    assert component["path"] == "opt/lma-ffmpeg" and (component["uid"], component["gid"]) == (0, 0)
    assert "usr/share/doc/*/copyright" in component["include"]
    for arch, entry in component["architectures"].items():
        for p in entry["packages"]:
            assert p["url"].split("/", 1)[0] in ("debian", "debian-security"), p
            assert p["url"].endswith(f"_{p['version'].split(':', 1)[-1]}_{arch}.deb") or p["url"].endswith(
                f"_{p['version'].split(':', 1)[-1]}_all.deb"
            ), p


def test_the_build_purges_the_set_in_the_step_that_installs_it():
    dockerfile = (STACK / "backend" / "Dockerfile").read_text()
    script = (STACK / "backend" / "scripts" / "install-os-packages.sh").read_text()

    assert 'RUN bash /tmp/lma-os/scripts/install-os-packages.sh "${LMA_DEPLOY_TIME_COMPONENTS}"' in dockerfile
    assert "COPY deploy-time-debian-packages.json /tmp/lma-os/" in dockerfile
    assert 'deploy_time_debs.py" purge' in script
    assert "install -m 0755" in script and "/usr/local/bin/ffmpeg" in script
    # apt-get install and the purge are one RUN step, so no layer holds the packages.
    assert dockerfile.count("apt-get install") == 0


def test_the_security_update_stop_can_be_turned_into_a_warning():
    packages = _status(*IMAGE)
    names = debs.deploy_time_set(packages, AUTO)
    rows = {n: (packages[n].version, packages[n].depends) for n in names}
    rows["libx264-164"] = ("2:0.164.3095-1", "libc6 (>= 2.34)")

    errors, warnings = debs.check_against_lock(
        packages, names, _lock(**rows), "amd64", from_security=lambda *a: True, stale_security="warn"
    )

    assert errors == [] and warnings[0].endswith("security update (LMA_STALE_DEBIAN_PINS=warn)")


def test_the_dockerfile_declares_the_stale_pins_setting():
    dockerfile = (STACK / "backend" / "Dockerfile").read_text()
    assert "ARG LMA_STALE_DEBIAN_PINS=stop" in dockerfile
    assert dockerfile.index("ARG LMA_STALE_DEBIAN_PINS") < dockerfile.index("install-os-packages.sh \"${")
