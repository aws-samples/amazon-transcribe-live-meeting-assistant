#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Pin the Debian packages the Virtual Participant image is published without.

For each architecture this runs the image's own package install
(backend/scripts/install-os-packages.sh) in its base image, computes the packages
only ffmpeg needs (backend/scripts/deploy_time_debs.py), downloads each one's exact
.deb with apt, finds that file on snapshot.debian.org by its SHA-1 and checks that
the snapshot URL serves the same bytes, then writes:

* backend/deploy-time-debian-packages.json: the lock the image build checks its
  own install against (names, versions, relations), and
* the ``debian`` component of deploy-time-components.json: what ImageBootstrap
  downloads (snapshot URL, SHA-256 and size of each .deb).

Run it when the image's package list or its base image changes, or to pick up
Debian's updates of the pinned packages: the image build stops when Debian's
security archive has a newer version of a pinned package, and warns about a newer
version from elsewhere. Needs Docker, with binfmt for the
architecture that is not the host's.

    python3 lma-virtual-participant-stack/scripts/pin_deploy_time_debs.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
BACKEND = STACK / "backend"
LOCK = BACKEND / "deploy-time-debian-packages.json"
SPEC = STACK / "deploy-time-components.json"
ARCHITECTURES = ("amd64", "arm64")
SNAPSHOT = "https://snapshot.debian.org/"
BASE_URL = SNAPSHOT + "archive/"
COMPONENT_NAME = "ffmpeg (Debian packages)"
COMPONENT_PATH = "opt/lma-ffmpeg"
USER_AGENT = "lma-pin-deploy-time-debs"


def base_image() -> str:
    match = re.search(r"^FROM\s+(\S+)", (BACKEND / "Dockerfile").read_text(), re.M)
    if not match:
        raise SystemExit("cannot find the base image in backend/Dockerfile")
    return match.group(1)


def run_install(image: str, arch: str, out: Path) -> dict:
    """The report, with the .debs downloaded into ``out``, for one architecture."""
    script = r"""
set -euo pipefail
bash /ctx/scripts/install-os-packages.sh pin > /tmp/install.log 2>&1 || { tail -40 /tmp/install.log >&2; exit 1; }
python3 /ctx/scripts/deploy_time_debs.py report > /out/report.json
cd /out
python3 - <<'PY'
import json, subprocess
report = json.load(open("/out/report.json"))
specs = [f"{p['package']}={p['version']}" for p in report["packages"]]
subprocess.run(["apt-get", "download", "-q", *specs], check=True)
PY
grep -h '^path-\(ex\|in\)clude' /etc/dpkg/dpkg.cfg.d/* > /out/dpkg-paths.txt || true
"""
    subprocess.run(
        [
            "docker", "run", "--rm", "--pull", "always", "--platform", f"linux/{arch}",
            "-v", f"{BACKEND / 'scripts'}:/ctx/scripts:ro", "-v", f"{out}:/out",
            image, "bash", "-c", script,
        ],
        check=True,
    )
    report = json.loads((out / "report.json").read_text())
    if report["architecture"] != arch:
        raise SystemExit(f"{arch}: the container reports {report['architecture']}")
    return report


def dpkg_paths(out: Path) -> tuple[list[str], list[str]]:
    exclude, include = [], []
    for line in (out / "dpkg-paths.txt").read_text().splitlines():
        key, _, pattern = line.partition(" ")
        (exclude if key == "path-exclude" else include).append(pattern.strip().lstrip("/"))
    return exclude, include


def get(url: str) -> bytes:
    for attempt in range(5):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response:  # nosec B310 - https URL built here
                return response.read()
        except OSError as error:
            if attempt == 4:
                raise
            print(f"  {url}: {error}; retrying", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    raise AssertionError


def snapshot_path(sha1: str, filename: str) -> str:
    """The deb's URL relative to BASE_URL: the earliest Debian archive that has it."""
    info = json.loads(get(f"{SNAPSHOT}mr/file/{sha1}/info"))
    seen = sorted(
        (r for r in info.get("result") or [] if r.get("archive_name") in ("debian", "debian-security")),
        key=lambda r: r["first_seen"],
    )
    if not seen:
        raise SystemExit(f"{filename} ({sha1}) is not on snapshot.debian.org")
    r = seen[0]
    return f"{r['archive_name']}/{r['first_seen']}{r['path']}/{r['name']}"


def pin_architecture(image: str, arch: str) -> tuple[list[dict], list[dict], tuple]:
    with tempfile.TemporaryDirectory(prefix=f"lma-debs-{arch}-") as tmp:
        out = Path(tmp)
        report = run_install(image, arch, out)
        debs = {}
        for deb in out.glob("*.deb"):
            data = deb.read_bytes()
            debs[deb.name] = (hashlib.sha256(data).hexdigest(), hashlib.sha1(data).hexdigest(), len(data))  # nosec B324 - snapshot.debian.org names files by SHA-1
        locked, pinned = [], []
        for p in report["packages"]:
            # apt-get download keeps an epoch in the name, as %3a.
            filename = f"{p['package']}_{p['version'].replace(':', '%3a')}_{p['architecture']}.deb"
            if filename not in debs:
                raise SystemExit(f"{arch}: apt did not download {filename}")
            sha256, sha1, size = debs[filename]
            path = snapshot_path(sha1, filename)
            served = get(BASE_URL + path)
            if hashlib.sha256(served).hexdigest() != sha256:
                raise SystemExit(f"{arch}: {BASE_URL + path} is not the .deb apt downloaded")
            locked.append({k: p[k] for k in ("package", "version", "architecture", "source", "sourceVersion", "depends")})
            pinned.append({"package": p["package"], "version": p["version"], "url": path, "sha256": sha256, "size": size})
            print(f"  {arch} {p['package']} {p['version']} {size} bytes")
        return locked, pinned, dpkg_paths(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--architecture", action="append", choices=ARCHITECTURES)
    args = parser.parse_args()
    image = base_image()
    lock = json.loads(LOCK.read_text()) if LOCK.exists() else {"architectures": {}}
    spec = json.loads(SPEC.read_text())
    component = next((c for c in spec["components"] if c.get("kind") == "debian"), None)
    if component is None:
        component = {"name": COMPONENT_NAME, "kind": "debian", "path": COMPONENT_PATH, "uid": 0, "gid": 0}
        # First, so its files open the layer: integ-tests/test_vp_deploy_time_components.py
        # reads them from the start of the layer without downloading the browser build.
        spec["components"].insert(0, component)
    # Each package's status record, for image scanners (components.py).
    component["statusDirectory"] = "var/lib/dpkg/status.d"
    have = {d["path"] for d in spec["directories"]}
    for path in ("var", "var/lib", "var/lib/dpkg"):
        if path not in have:
            spec["directories"].append({"path": path, "uid": 0, "gid": 0, "mode": "0755"})
    component["baseUrl"] = BASE_URL
    component.setdefault("architectures", {})
    paths = None
    for arch in args.architecture or ARCHITECTURES:
        print(f"{arch}: installing in {image}")
        locked, pinned, paths = pin_architecture(image, arch)
        lock["architectures"][arch] = locked
        component["architectures"][arch] = {"packages": pinned}
        size = sum(p["size"] for p in pinned)
        print(f"{arch}: {len(pinned)} packages, {size / 1e6:.1f} MB of .deb files")
    component["exclude"], component["include"] = paths
    lock = {
        "description": (
            "Generated by lma-virtual-participant-stack/scripts/pin_deploy_time_debs.py; do not edit. "
            "The Debian packages only ffmpeg needs, which the EC2 and FARGATE image is published "
            "without (backend/scripts/deploy_time_debs.py checks the image build against this "
            "lock) and ImageBootstrap adds from snapshot.debian.org (deploy-time-components.json)."
        ),
        "baseImage": image,
        "architectures": dict(sorted(lock["architectures"].items())),
    }
    LOCK.write_text(json.dumps(lock, indent=1) + "\n")
    SPEC.write_text(json.dumps(spec, indent=2) + "\n")
    print(f"wrote {LOCK.relative_to(STACK.parent)} and {SPEC.relative_to(STACK.parent)}")


if __name__ == "__main__":
    main()
