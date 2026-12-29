# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Install the Virtual Participant's third-party components on this machine.

A local deployment release's `vp` image is built without the components that are
fetched from their publishers where LMA is installed (the CloakBrowser Chromium
build, the Zoom Meeting SDK, the Azure Communication Services calling SDK and
its effects package, and ffmpeg with the Debian packages only it uses, from
snapshot.debian.org, unpacked under /opt/lma-ffmpeg;
lma-virtual-participant-stack/deploy-time-components.json pins each one). `./lma-local up` runs this once, in the bundle's `vp-components`
service, before any Virtual Participant starts
(local-deployment/release/docker-compose.bundle.yml).

It uses the same code as a stack's ImageBootstrap
(lib/lma_sdk/lma_sdk/_core/image_bootstrap/components.py, copied into the image
as lma_vp_components): each component's entry for this machine's architecture,
downloaded over HTTPS from the pinned URL and checked against the pinned SHA-256
and size (and, for an npm tarball, the lockfile's SHA-512 integrity), written
into one layer with the spec's owner and modes. That layer's entries under each
component's path are extracted into the Docker volume mounted there, so the
files are those a stack's image gets. A stamp of what was installed is kept in
its own volume; while it matches, nothing is downloaded.

Exit status: 0 installed or already installed, 1 a download or check failed.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path

import lma_vp_components as components

SPEC = Path(
    os.environ.get("LMA_VP_COMPONENTS_SPEC", "/opt/lma-components/deploy-time-components.json")
)
STATE = Path(os.environ.get("LMA_VP_COMPONENTS_STATE", "/var/lib/lma-components"))
ROOT = Path(os.environ.get("LMA_VP_COMPONENTS_ROOT", "/"))
STAMP = "installed.json"

ARCHITECTURES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def say(text: str) -> None:
    print(f"vp-components: {text}", flush=True)


def architecture(machine: str | None = None) -> str:
    machine = machine or platform.machine()
    if machine not in ARCHITECTURES:
        raise components.ComponentError(f"no components are pinned for this machine ({machine})")
    return ARCHITECTURES[machine]


def stamp_for(spec_text: str, arch: str, resolved) -> dict:
    return {
        "architecture": arch,
        "key": components.completion_key("lma-local", resolved),
        "components": [
            {"name": c.name, "path": c.path, "sha256": c.sha256} for c in resolved.components
        ],
        "spec": json.loads(spec_text).get("schemaVersion"),
    }


def installed(resolved, wanted: dict, root: Path = ROOT, state: Path = STATE) -> bool:
    try:
        current = json.loads((state / STAMP).read_text())
    except (OSError, ValueError):
        return False
    if current.get("key") != wanted["key"]:
        return False
    return all(
        (root / c.path).is_dir() and any((root / c.path).iterdir()) for c in resolved.components
    )


def mount_of(path: str, resolved) -> str:
    """The component path a layer entry belongs to, or "" for a directory above them."""
    for c in resolved.components:
        if path == c.path or path.startswith(c.path + "/"):
            return c.path
    return ""


def clear(directory: Path) -> None:
    """Empty a volume's directory (it is the mount point, so it stays)."""
    directory.mkdir(parents=True, exist_ok=True)
    for child in directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def extract(layer: str, resolved, root: Path = ROOT) -> int:
    """The layer's entries under the components' paths, into root."""
    count = 0
    with tarfile.open(layer, mode="r:gz") as tar:
        members = [m for m in tar.getmembers() if mount_of(m.name, resolved)]
        for m in members:
            # This user owns the volumes: it does not set the owner (as root would).
            m.uid = m.gid = os.getuid()
        tar.extractall(root, members=members, filter="data")
        count = sum(1 for m in members if m.isfile())
    return count


class _Progress:
    """A response that reports how much of a download has arrived, every 10%."""

    def __init__(self, response, name: str, size: int):
        self.response, self.name, self.size = response, name, size
        self.read_bytes, self.next_report = 0, 10

    def __enter__(self):
        self.response.__enter__()
        return self

    def __exit__(self, *exc):
        return self.response.__exit__(*exc)

    def read(self, amount=-1):
        chunk = self.response.read(amount)
        self.read_bytes += len(chunk)
        while (
            self.size
            and self.read_bytes * 100 >= self.next_report * self.size
            and self.next_report <= 100
        ):
            say(f"    {self.name}: {self.next_report}% ({self.read_bytes / 1e6:.0f} MB)")
            self.next_report += 10
        return chunk


class ProgressOpener:
    """The shared code's HTTPS opener (redirects stay on HTTPS), with progress."""

    def __init__(self, sizes: dict, base=None):
        self.base = base or components.default_opener()
        self.sizes = sizes

    def open(self, request, timeout=None):
        name, size = self.sizes.get(request.full_url, (request.full_url, 0))
        return _Progress(self.base.open(request, timeout=timeout), name, size)


def install(spec_path: Path = SPEC, root: Path = ROOT, state: Path = STATE, opener=None) -> int:
    spec_text = spec_path.read_text()
    arch = architecture()
    resolved = components.resolve_components(json.loads(spec_text), arch)
    wanted = stamp_for(spec_text, arch, resolved)
    if installed(resolved, wanted, root, state):
        say(
            f"already installed ({len(resolved.components)} components for {arch}); nothing to download"
        )
        return 0
    total = sum(c.size for c in resolved.components)
    say(
        f"installing {len(resolved.components)} components for {arch} ({total / 1e6:.0f} MB), from their publishers:"
    )
    opener = opener or ProgressOpener({c.url: (c.name, c.size) for c in resolved.components})
    with tempfile.TemporaryDirectory(
        prefix="lma-vp-components-", dir=state if state.is_dir() else None
    ) as work:
        archives = {}
        for n, c in enumerate(resolved.components, 1):
            say(
                f"[{n}/{len(resolved.components)}] downloading {c.name} ({c.size / 1e6:.0f} MB) from {c.url}"
            )
            archives[c.name] = components.download_component(c, work, opener=opener, log=say)
        layer = components.build_layer(resolved, archives, os.path.join(work, "layer.tar.gz"))
        for archive in archives.values():
            # A Debian component's download is a directory of its packages.
            if os.path.isdir(archive):
                shutil.rmtree(archive)
            else:
                os.remove(archive)
        for c in resolved.components:
            # The volume is mounted at the component's path, or at its parent for
            # the browser (whose directory name follows the architecture's build).
            target = root / c.path
            mounted = target if os.path.ismount(target) else target.parent
            clear(mounted if mounted != root else target)
        files = extract(layer.path, resolved, root)
    state.mkdir(parents=True, exist_ok=True)
    (state / STAMP).write_text(json.dumps(wanted, indent=2) + "\n")
    say(
        f"installed {files} files; the Virtual Participant downloads nothing when it joins a meeting"
    )
    return 0


def main() -> int:
    try:
        return install()
    except components.ComponentError as error:
        say(f"FAILED: {error}")
        return 1
    except OSError as error:
        say(f"FAILED: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
