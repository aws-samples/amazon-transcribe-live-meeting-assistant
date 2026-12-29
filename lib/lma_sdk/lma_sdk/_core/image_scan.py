# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Check that a built image holds none of the files it is published without.

The Virtual Participant image is published without some third-party components,
which each stack's ImageBootstrap adds in the deploying account
(``lma-virtual-participant-stack/deploy-time-components.json``). Before the publish
uploads that image, :func:`scan_image` reads every layer of it, as stored in the
local OCI layout, and :func:`check_image` refuses it if any entry of any layer
(including a file a later layer deletes, since the deleted file's bytes are still
in the published blob) matches one of the spec's ``publishedImageExcludes``
patterns, or if a directory a component is added under is missing from the image.
For a component of Debian packages (``"kind": "debian"``, ffmpeg and the packages
only it uses) the image's dpkg database must list none of the packages pinned for
the image's architecture: the image build purges them
(``backend/scripts/deploy_time_debs.py``), and the bootstrap adds them under the
component's path.

A pattern is an ``fnmatch`` pattern matched against an entry's path and each of
its parent directories, relative to the image root; ``*`` also matches ``/``, so
``*node_modules/@scope/pkg`` matches that package at any depth.
"""

from __future__ import annotations

import fnmatch
import json
import tarfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_SOCI_TYPE = "application/vnd.amazon.soci.index.v2+json"


class ImageScanError(Exception):
    """The image holds what it is published without, or cannot be read."""


@dataclass
class ScanResult:
    layers: int = 0
    entries: int = 0
    #: (layer digest, path) of every entry that matches a pattern.
    matches: list = field(default_factory=list)
    #: Every directory any layer holds: path -> (uid, gid, mode).
    directories: dict = field(default_factory=dict)
    #: The top-most layer's var/lib/dpkg/status, if any layer holds one.
    dpkg_status: bytes = b""
    architecture: str = ""


def _blob(layout: Path, digest: str) -> Path:
    algorithm, _, hexdigest = digest.partition(":")
    path = layout / "blobs" / algorithm / hexdigest
    if not path.is_file():
        raise ImageScanError(f"blob {digest} is missing from the layout at {layout}")
    return path


def _image_manifests(layout: Path, digest: str) -> list[dict]:
    document = json.loads(_blob(layout, digest).read_bytes())
    if document.get("mediaType") in _INDEX_TYPES or "manifests" in document:
        found: list[dict] = []
        for d in document.get("manifests") or []:
            if d.get("artifactType") != _SOCI_TYPE and "com.amazon.soci.image-manifest-digest" not in (
                d.get("annotations") or {}
            ):
                found += _image_manifests(layout, d["digest"])
        return found
    return [document]


def image_architecture(layout: Path, digest: str) -> str:
    """The architecture the image's config names (its one image, for an index)."""
    arches = {
        json.loads(_blob(layout, m["config"]["digest"]).read_bytes()).get("architecture", "")
        for m in _image_manifests(layout, digest)
    }
    if len(arches) != 1:
        raise ImageScanError(f"the image {digest} names {len(arches)} architectures")
    return arches.pop()


def installed_packages(status: bytes) -> set[str]:
    """The packages a dpkg status file lists as installed."""
    names: set[str] = set()
    for stanza in status.decode("utf-8", "replace").split("\n\n"):
        fields = dict(
            line.split(":", 1) for line in stanza.splitlines() if ":" in line and line[:1] not in " \t"
        )
        state = fields.get("Status", "").split()
        if "Package" in fields and state[-1:] == ["installed"]:
            names.add(fields["Package"].strip())
    return names


def image_layers(layout: Path, digest: str) -> list[str]:
    """The layer digests of the image ``digest`` names (an image index's one image)."""
    document = json.loads(_blob(layout, digest).read_bytes())
    if document.get("mediaType") in _INDEX_TYPES or "manifests" in document:
        images = [
            d
            for d in document.get("manifests") or []
            if d.get("artifactType") != _SOCI_TYPE
            and "com.amazon.soci.image-manifest-digest" not in (d.get("annotations") or {})
        ]
        layers: list[str] = []
        for descriptor in images:
            layers += image_layers(layout, descriptor["digest"])
        return layers
    return [layer["digest"] for layer in document.get("layers") or []]


def _parents(path: str) -> Iterable[str]:
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
        yield "/".join(parts[:depth])


def matches(path: str, patterns: Iterable[str]) -> bool:
    """Whether ``path`` or one of its parent directories matches a pattern."""
    patterns = list(patterns)
    return any(fnmatch.fnmatchcase(p, pattern) for p in _parents(path) for pattern in patterns)


def scan_image(layout: Path, digest: str, patterns: Iterable[str]) -> ScanResult:
    """Read every entry of every layer of the image; see the module docstring."""
    patterns = list(patterns)
    result = ScanResult()
    for layer in image_layers(Path(layout), digest):
        result.layers += 1
        try:
            with tarfile.open(_blob(Path(layout), layer), mode="r|*") as archive:
                for member in archive:
                    result.entries += 1
                    name = member.name
                    while name.startswith("./"):
                        name = name[2:]
                    name = name.strip("/")
                    base = name.rsplit("/", 1)[-1]
                    if base.startswith(".wh."):
                        # A deletion marker names a path a lower layer holds; the
                        # lower layer's entry is what counts, and is scanned there.
                        continue
                    if member.isdir():
                        result.directories[name] = (member.uid, member.gid, member.mode)
                    elif name == "var/lib/dpkg/status" and member.isreg():
                        result.dpkg_status = archive.extractfile(member).read()
                    if name and matches(name, patterns):
                        result.matches.append((layer, name))
        except (tarfile.TarError, OSError) as error:
            raise ImageScanError(f"layer {layer} cannot be read: {error}") from None
    return result


def check_image(
    layout: Path,
    digest: str,
    spec: dict,
    *,
    key: str = "image",
) -> ScanResult:
    """Refuse the image if it holds what ``spec`` excludes, or its directories differ.

    ``spec`` is a deploy-time components spec. The bootstrap's layer holds each
    directory the spec's ``directories`` lists, with the owner and mode given there;
    each must be in the image with exactly those, or the layer would change it (in
    the merged file system the top layer's directory replaces the one below).
    """
    patterns = spec.get("publishedImageExcludes") or []
    if not patterns:
        raise ImageScanError(f"{key}: the components spec has no publishedImageExcludes")
    result = scan_image(layout, digest, patterns)
    result.architecture = image_architecture(Path(layout), digest)
    if result.matches:
        shown = ", ".join(path for _, path in result.matches[:10])
        raise ImageScanError(
            f"{key}: the image holds {len(result.matches)} entries it is published without "
            f"(for example {shown}); build it with the build arguments that leave them out"
        )
    installed = installed_packages(result.dpkg_status)
    for component in spec.get("components") or []:
        if component.get("kind") != "debian":
            continue
        pinned = ((component.get("architectures") or {}).get(result.architecture) or {}).get("packages")
        if not pinned:
            raise ImageScanError(
                f"{key}: {component.get('name')} pins no packages for the image's architecture "
                f"{result.architecture}"
            )
        if not result.dpkg_status:
            raise ImageScanError(f"{key}: the image has no dpkg status to check {component.get('name')} against")
        held = sorted(installed & {p["package"] for p in pinned})
        if held:
            raise ImageScanError(
                f"{key}: the image's dpkg database lists {len(held)} of the packages "
                f"{component.get('name')} adds at deployment ({', '.join(held[:10])}); build it with "
                "the build arguments that leave them out"
            )
    for entry in spec.get("directories") or []:
        path = str(entry["path"]).strip("/")
        want = (int(entry["uid"]), int(entry["gid"]), int(str(entry["mode"]), 8))
        found = result.directories.get(path)
        if found is None:
            raise ImageScanError(
                f"{key}: the image has no directory {path}, which the components are added under"
            )
        if (found[0], found[1], found[2] & 0o7777) != want:
            raise ImageScanError(
                f"{key}: {path} is {found[0]}:{found[1]} mode {found[2] & 0o7777:o} in the image, "
                f"and the components spec says {want[0]}:{want[1]} mode {want[2]:o}; the layer "
                "the bootstrap adds would change it, so make them agree"
            )
    return result
