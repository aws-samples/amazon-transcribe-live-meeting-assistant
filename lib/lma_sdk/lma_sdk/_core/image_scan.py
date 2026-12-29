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

The check also refuses a component in any other form a build can leave it in,
wherever it is in the image (:func:`component_forms`):

* a file with the content of one of the component downloads the spec pins (an
  npm tarball, the browser archive, a Debian package), whatever its name: every
  regular file of a pinned download's size is hashed and compared with the pinned
  SHA-256. npm's download cache keeps each tarball byte for byte, so this finds a
  cached one too;
* a file named like one of those downloads (``meetingsdk-6.10.5.tgz``), or like
  any tarball of an npm component (``*meetingsdk-*.tgz``);
* an entry of npm's download cache: a content file stored under the pinned
  integrity of an npm component (``_cacache/content-v2/sha512/..``), or an
  ``index-v5`` entry that names the package, its tarball or that integrity;
* an npm package directory under any name: a ``package.json`` whose ``name`` is
  an npm component's package.

The transcriber and Virtual Participant images are also refused if they hold a
JavaScript package manager
(:data:`PACKAGE_MANAGERS`, which images only use while they are built): an entry
named like one of their commands (``npm``, ``npx``, ``corepack``, ``yarn``,
``yarnpkg``, ``pnpm``, ``pnpx``) in a ``bin`` or ``.bin`` directory, or a
``package.json`` whose ``name`` is ``npm``, ``corepack``, ``yarn`` or ``pnpm``. :func:`check_runtime_image`
runs that check alone, for an image with no components spec (the transcriber).
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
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
#: Part of the name of the record of a passing check (publish.py), so that a change
#: to what the check looks for reads again an image the earlier check passed.
CHECK_VERSION = 3
#: Package managers no published image holds; the commands each one installs.
PACKAGE_MANAGERS = {
    "npm": ("npm", "npx"),
    "corepack": ("corepack",),
    "yarn": ("yarn", "yarnpkg"),
    "pnpm": ("pnpm", "pnpx"),
}
_PACKAGE_MANAGER_COMMANDS = frozenset(c for commands in PACKAGE_MANAGERS.values() for c in commands)
#: Larger files of these kinds are not read for package names (an npm cache index
#: entry or a package.json is a few kilobytes).
_SMALL_FILE = 4 * 1024 * 1024


class ImageScanError(Exception):
    """The image holds what it is published without, or cannot be read."""


@dataclass
class ScanResult:
    layers: int = 0
    entries: int = 0
    #: (layer digest, path, why) of every entry that holds a component.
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


@dataclass
class ComponentForms:
    """What identifies a deploy-time component in a layer, besides its paths."""

    #: size -> {sha256: component name}, for every download the spec pins.
    downloads: dict = field(default_factory=dict)
    #: Entry base names (fnmatch patterns) -> component name.
    names: dict = field(default_factory=dict)
    #: npm package name -> component name.
    packages: dict = field(default_factory=dict)
    #: Lower-case byte strings an npm cache index entry must not contain -> component name.
    index_terms: dict = field(default_factory=dict)
    #: Paths under an npm cache directory (``content-v2/<algorithm>/..``) -> component name.
    cache_contents: dict = field(default_factory=dict)


def _download(forms: ComponentForms, name: str, entry: dict) -> None:
    if entry.get("sha256") and entry.get("size"):
        forms.downloads.setdefault(int(entry["size"]), {})[str(entry["sha256"]).lower()] = name
    url = str(entry.get("url") or "")
    if url:
        forms.names[url.rsplit("/", 1)[-1]] = name


def _cacache_path(integrity: str) -> str:
    """Where npm's cache (cacache) stores the content of ``integrity``."""
    algorithm, _, digest = integrity.partition("-")
    hexdigest = base64.b64decode(digest).hex()
    return f"content-v2/{algorithm}/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest[4:]}"


def component_forms(spec: dict) -> ComponentForms:
    """Every form, besides its paths, in which the image could hold a component of ``spec``."""
    forms = ComponentForms()
    for component in spec.get("components") or []:
        name = str(component.get("name") or "")
        _download(forms, name, component)
        for arch in (component.get("architectures") or {}).values():
            _download(forms, name, arch)
            for package in arch.get("packages") or []:
                _download(forms, f"{name}: {package.get('package')}", package)
        path = str(component.get("path") or "")
        if "node_modules/" not in path:
            continue
        package = path.rsplit("node_modules/", 1)[1].strip("/")
        forms.packages[package] = name
        short = package.rsplit("/", 1)[-1]
        forms.names[f"*{short}-*.tgz"] = name
        terms = {package, package.replace("/", "%2f"), f"/{short}/-/"}
        integrity = str(component.get("integrity") or "")
        if integrity:
            terms.add(integrity)
            forms.cache_contents[_cacache_path(integrity)] = name
        if component.get("sha256"):
            hexdigest = str(component["sha256"]).lower()
            forms.cache_contents[f"content-v2/sha256/{hexdigest[:2]}/{hexdigest[2:4]}/{hexdigest[4:]}"] = name
        for term in terms:
            forms.index_terms[term.lower().encode()] = name
    return forms


def _form_of(name: str, member: tarfile.TarInfo, archive: tarfile.TarFile, forms: ComponentForms) -> str:
    """Why the entry ``name`` holds a component in another form, or an empty string."""
    base = name.rsplit("/", 1)[-1]
    parent = name.rsplit("/", 2)[-2] if name.count("/") else ""
    if base in _PACKAGE_MANAGER_COMMANDS and parent in ("bin", ".bin"):
        return f"the {base} command, and no published image holds a package manager"
    for pattern, component in forms.names.items():
        if fnmatch.fnmatchcase(base, pattern):
            return f"a file named like a download of {component}"
    if "_cacache/" in name or "/content-v2/" in f"/{name}":
        for path, component in forms.cache_contents.items():
            if name.endswith("/" + path) or name == path:
                return f"npm's cached copy of {component}"
    if not member.isreg():
        return ""
    pinned = forms.downloads.get(member.size)
    index = "/index-v5/" in f"/{name}"
    package_json = base == "package.json" and member.size <= _SMALL_FILE
    if not (pinned or package_json or (index and member.size <= _SMALL_FILE)):
        return ""
    handle = archive.extractfile(member)
    if handle is None:
        return ""
    if pinned:
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
        component = pinned.get(digest.hexdigest())
        return f"the content of the {component} download" if component else ""
    data = handle.read()
    if index:
        lowered = data.lower()
        for term, component in forms.index_terms.items():
            if term in lowered:
                return f"an npm cache index entry for {component}"
        return ""
    try:
        package = json.loads(data).get("name")
    except (ValueError, AttributeError):
        return ""
    if isinstance(package, str) and package in PACKAGE_MANAGERS:
        return f"the {package} package, and no published image holds a package manager"
    component = forms.packages.get(package) if isinstance(package, str) else None
    return f"the package {package} ({component})" if component else ""


def _parents(path: str) -> Iterable[str]:
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
        yield "/".join(parts[:depth])


def matches(path: str, patterns: Iterable[str]) -> bool:
    """Whether ``path`` or one of its parent directories matches a pattern."""
    patterns = list(patterns)
    return any(fnmatch.fnmatchcase(p, pattern) for p in _parents(path) for pattern in patterns)


def scan_image(
    layout: Path, digest: str, patterns: Iterable[str], forms: ComponentForms | None = None
) -> ScanResult:
    """Read every entry of every layer of the image; see the module docstring."""
    patterns = list(patterns)
    forms = forms or ComponentForms()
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
                    if not name:
                        continue
                    if matches(name, patterns):
                        result.matches.append((layer, name, "a path the components are added at"))
                        continue
                    why = _form_of(name, member, archive, forms)
                    if why:
                        result.matches.append((layer, name, why))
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
    result = scan_image(layout, digest, patterns, component_forms(spec))
    result.architecture = image_architecture(Path(layout), digest)
    managers = [m for m in result.matches if "package manager" in m[2]]
    if managers:
        shown = ", ".join(f"{path} ({why})" for _, path, why in managers[:10])
        raise ImageScanError(
            f"{key}: the image holds {len(managers)} entries of a package manager "
            f"(for example {shown}); remove them in the step that installs them"
        )
    if result.matches:
        shown = ", ".join(f"{path} ({why})" for _, path, why in result.matches[:10])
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


def check_runtime_image(layout: Path, digest: str, *, key: str = "image") -> ScanResult:
    """Refuse an image that holds a package manager (:data:`PACKAGE_MANAGERS`).

    The publish runs this for the images it builds that have no components spec (the
    transcriber); :func:`check_image` makes the same check for the Virtual Participant.
    """
    result = scan_image(layout, digest, [], ComponentForms())
    result.architecture = image_architecture(Path(layout), digest)
    if result.matches:
        shown = ", ".join(f"{path} ({why})" for _, path, why in result.matches[:10])
        raise ImageScanError(
            f"{key}: the image holds {len(result.matches)} entries of a package manager "
            f"(for example {shown}); remove them in the step that installs them"
        )
    return result
