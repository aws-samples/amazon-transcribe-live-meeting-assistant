# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Add the components an image is published without, in the deploying account.

The publish builds some images without a few third-party components that are to be
fetched by each deployment from their publishers, in the deploying account
(for the Virtual Participant: the CloakBrowser Chromium build, the Zoom Meeting
SDK and the Azure Communication Services calling SDK and its effects package). The
``ImageBootstrap`` custom resource, after copying the published image into the
stack's repository, calls :func:`complete` to add them:

1. reads the image's config and picks the entry of each component for the image's
   architecture (``architectures`` in the spec, else the component's own fields);
2. looks for an image already tagged ``lma-components-<key>``, where the key is a
   hash of the published image's digest, the resolved components and
   ``BUILDER_VERSION``; if one exists, that is the completed image and nothing is
   downloaded (a repeated run, a rollback, a second delivery of the same event);
3. otherwise downloads each component over HTTPS from the URL the spec pins and
   checks its SHA-256 (and, for an npm tarball, the lockfile's SHA-512 integrity);
   a mismatch stops the bootstrap and is never retried;
4. writes one layer, a gzip-compressed tar holding each component's files at the
   path the image expects, owned by the spec's user and group, with directories
   0755, files 0644 and the named executables 0755, and nothing else: an entry that
   is not a regular file or a directory, or whose name would leave the component's
   directory, is refused. The layer also holds every directory above the
   components, with the owner and mode the spec's ``directories`` give it (which
   the publish checks against the image): a layer that left one out would have it
   created with the extractor's defaults, and in the image's merged file system
   the top layer's directory replaces the one below;
5. appends the layer to a copy of the image's manifest and config (``rootfs.diff_ids``
   and ``history``), and for an image index (a SOCI-enabled image is one) writes a
   new index naming the new manifest, with the SOCI index's annotations pointing at
   it; the SOCI index itself is unchanged, so the new layer is pulled whole;
6. copies the new manifests, config and layer into the repository with the same
   copier as the published image (``Copier`` in ``oci_ecr.py``), and tags the result.

Like ``oci_ecr.py`` and ``handler.py``, this module is inlined into the function's
``ZipFile`` code, so it imports only the standard library (and names from
``oci_ecr.py``, in the marker block below).

The spec (``Components`` on the custom resource, a JSON string)::

    {"schemaVersion": 1, "image": "<image key>",
     "owner": {"uid": 1000, "gid": 1000, "user": "appuser", "group": "appuser"},
     "directories": [{"path": "srv", "uid": 1000, "gid": 1000, "mode": "0755"}, ...],
     "components": [
       {"name": "...", "url": "https://...", "sha256": "<hex>", "size": <bytes>,
        "path": "srv/node_modules/@scope/pkg", "strip": "package/",
        "integrity": "sha512-<base64>", "executables": ["bin/tool"],
        "architectures": {"amd64": {"url": ..., "sha256": ..., "size": ...,
                                    "path": ...}}}]}

``path`` is relative to the image's root; ``strip`` is a prefix every archive entry
must have and that is removed (``package/`` for an npm tarball).
"""

import base64
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# lma-inline: begin source-only imports
from lma_sdk._core.image_bootstrap.oci_ecr import (
    MANIFEST_MEDIA_TYPES,
    AwsCallError,
    Copier,
    LayoutError,
    LayoutSource,
    OciEcrError,
)

# lma-inline: end source-only imports

COMPONENTS_SCHEMA_VERSION = 1
#: The tag of a completed image; the rest is the completion key's hex.
COMPONENT_TAG_PREFIX = "lma-components-"
#: Part of the completion key: change it when the builder would write other bytes
#: for the same inputs, so that a deployment builds its image again.
BUILDER_VERSION = "1"
#: Hosts a component's URL may name. Redirects (to the hosts' download CDNs) must
#: stay on HTTPS.
ALLOWED_DOWNLOAD_HOSTS = frozenset({"github.com", "registry.npmjs.org"})
MAX_DOWNLOAD_BYTES = 1 << 30
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_TIMEOUT_SECONDS = 60
DOWNLOAD_CHUNK = 1 << 20
GZIP_LEVEL = 6
#: The seconds an invocation must have left to start building. Measured on the
#: Virtual Participant image (December 2026): about 60 s to download and build
#: the layer and 30 s to upload it; the rest is margin for a slow download.
COMPONENT_SECONDS = 420
#: /tmp must hold the downloads and the layer: this many times the downloads.
SPACE_FACTOR = 3
DIRECTORY_MODE = 0o755
FILE_MODE = 0o644
EXECUTABLE_MODE = 0o755

_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_LAYER_TYPE = {
    "application/vnd.oci.image.manifest.v1+json": "application/vnd.oci.image.layer.v1.tar+gzip",
    "application/vnd.docker.distribution.manifest.v2+json": (
        "application/vnd.docker.image.rootfs.diff.tar.gzip"
    ),
}
_CONFIG_TYPE = {
    "application/vnd.oci.image.manifest.v1+json": "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json": (
        "application/vnd.docker.container.image.v1+json"
    ),
}
SOCI_ARTIFACT_TYPE = "application/vnd.amazon.soci.index.v2+json"
SOCI_INDEX_ANNOTATION = "com.amazon.soci.index-digest"
SOCI_IMAGE_ANNOTATION = "com.amazon.soci.image-manifest-digest"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PATH_PART = re.compile(r"^[A-Za-z0-9@+_.,=-]+$")
_ARCH = re.compile(r"^[a-z0-9]+$")


class ComponentError(OciEcrError):
    """A component could not be downloaded, checked or placed."""


class ChecksumError(ComponentError):
    """A download's bytes do not match the hash the spec pins."""


class NeedsTime(Exception):
    """Too little of the invocation is left to build the layer; continue in another."""


# --- the spec -------------------------------------------------------------------


@dataclass(frozen=True)
class Component:
    name: str
    url: str
    sha256: str
    size: int
    path: str
    strip: str = ""
    integrity: str = ""
    executables: tuple = ()


@dataclass(frozen=True)
class ComponentSet:
    image: str
    architecture: str
    uid: int
    gid: int
    user: str
    group: str
    components: tuple
    #: (path, uid, gid, mode) of every directory above the components, parents first.
    directories: tuple = ()

    def describe(self) -> str:
        return ", ".join(c.name for c in self.components)


def _relative_path(value: Any, what: str, allow_empty: bool = False) -> str:
    text = str(value or "").strip("/")
    if not text:
        if allow_empty:
            return ""
        raise ComponentError(f"{what} is empty")
    parts = text.split("/")
    for part in parts:
        if part in ("", ".", "..") or not _PATH_PART.match(part):
            raise ComponentError(f"{what} {value!r} is not a plain relative path")
    return "/".join(parts)


def _entry_path(value: str, name: str) -> str:
    """An archive entry's name, refused if it is absolute or would leave its directory."""
    text = value.rstrip("/")
    parts = text.split("/")
    if not text or text.startswith("/") or "\\" in text or "\x00" in text or any(
        part in ("", ".", "..") for part in parts
    ):
        raise ComponentError(f"{name}: archive entry {value!r} is not a plain relative path")
    return text


def parse_components(value: Any) -> dict[str, Any] | None:
    """The spec from the ``Components`` property (JSON text), or ``None`` if empty."""
    if value in (None, "", {}):
        return None
    try:
        spec = json.loads(value) if isinstance(value, str) else value
    except ValueError as error:
        raise ComponentError(f"Components is not valid JSON: {error}") from None
    if not isinstance(spec, dict):
        raise ComponentError("Components must be a JSON object")
    if spec.get("schemaVersion") != COMPONENTS_SCHEMA_VERSION:
        raise ComponentError(
            f"Components has schemaVersion {spec.get('schemaVersion')!r}; this "
            f"bootstrap reads version {COMPONENTS_SCHEMA_VERSION}"
        )
    if not isinstance(spec.get("image"), str) or not spec["image"]:
        raise ComponentError("Components names no image")
    if not isinstance(spec.get("components"), list) or not spec["components"]:
        raise ComponentError("Components lists no component")
    return spec


def resolve_components(spec: dict[str, Any], architecture: str) -> ComponentSet:
    """The spec's components for ``architecture``, every field checked."""
    owner = spec.get("owner") or {}
    try:
        uid, gid = int(owner.get("uid", 0)), int(owner.get("gid", 0))
    except (TypeError, ValueError):
        raise ComponentError("Components owner uid and gid must be numbers") from None
    items = []
    paths: list[str] = []
    for index, raw in enumerate(spec["components"]):
        if not isinstance(raw, dict):
            raise ComponentError(f"Components component {index} is not an object")
        name = str(raw.get("name") or f"component {index}")
        fields = dict(raw)
        arches = raw.get("architectures")
        if arches is not None:
            if not isinstance(arches, dict) or architecture not in arches:
                known = ", ".join(sorted(arches)) if isinstance(arches, dict) else "none"
                raise ComponentError(
                    f"{name} has no build for the image's architecture {architecture} "
                    f"(it has {known})"
                )
            fields.update(arches[architecture])
        url = str(fields.get("url") or "")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
            raise ComponentError(
                f"{name}: the URL {url!r} is not https on one of "
                f"{', '.join(sorted(ALLOWED_DOWNLOAD_HOSTS))}"
            )
        sha256 = str(fields.get("sha256") or "").lower()
        if not _HEX64.match(sha256):
            raise ComponentError(f"{name}: sha256 {sha256!r} is not 64 hex digits")
        try:
            size = int(fields.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if not 0 < size <= MAX_DOWNLOAD_BYTES:
            raise ComponentError(f"{name}: size {fields.get('size')!r} is not a byte count")
        integrity = str(fields.get("integrity") or "")
        if integrity and not integrity.startswith("sha512-"):
            raise ComponentError(f"{name}: integrity must be a sha512- value")
        path = _relative_path(fields.get("path"), f"{name}: path")
        for other in paths:
            if path == other or path.startswith(other + "/") or other.startswith(path + "/"):
                raise ComponentError(f"{name}: path {path} overlaps {other}")
        paths.append(path)
        strip = _relative_path(fields.get("strip"), f"{name}: strip", allow_empty=True)
        executables = tuple(
            _relative_path(e, f"{name}: executable") for e in fields.get("executables") or ()
        )
        items.append(
            Component(
                name=name,
                url=url,
                sha256=sha256,
                size=size,
                path=path,
                strip=strip + "/" if strip else "",
                integrity=integrity,
                executables=executables,
            )
        )
    directories = {}
    for raw in spec.get("directories") or []:
        try:
            path = _relative_path(raw.get("path"), "Components directory")
            entry = (int(raw["uid"]), int(raw["gid"]), int(str(raw["mode"]), 8))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ComponentError(f"Components directory {raw!r} needs path, uid, gid and mode") from None
        if not 0 <= entry[2] <= 0o7777:
            raise ComponentError(f"Components directory {path} has mode {raw['mode']!r}")
        directories[path] = entry
    for path in paths:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent not in directories:
                raise ComponentError(
                    f"Components directories does not give the owner and mode of {parent}, "
                    f"above {path}"
                )
    return ComponentSet(
        image=spec["image"],
        architecture=architecture,
        uid=uid,
        gid=gid,
        user=str(owner.get("user") or ""),
        group=str(owner.get("group") or ""),
        components=tuple(items),
        directories=tuple((p, *directories[p]) for p in sorted(directories)),
    )


def completion_key(source_digest: str, components: ComponentSet) -> str:
    """The hex SHA-256 naming the completed image of ``source_digest``."""
    document = {
        "builder": BUILDER_VERSION,
        "source": source_digest,
        "architecture": components.architecture,
        "owner": [components.uid, components.gid, components.user, components.group],
        "directories": [list(d) for d in components.directories],
        "components": [
            [c.name, c.url, c.sha256, c.size, c.path, c.strip, c.integrity, list(c.executables)]
            for c in components.components
        ],
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def completion_tag(key: str) -> str:
    return COMPONENT_TAG_PREFIX + key


# --- downloads ------------------------------------------------------------------


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise ComponentError(f"{req.full_url} redirected to a URL that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener() -> Any:
    return urllib.request.build_opener(_HttpsRedirects())


def _fetch(opener: Any, component: Component, target: str) -> tuple[int, Any, Any]:
    sha256 = hashlib.sha256()
    sha512 = hashlib.sha512()
    size = 0
    request = urllib.request.Request(component.url, headers={"User-Agent": "lma-image-bootstrap"})
    with opener.open(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response, open(
        target, "wb"
    ) as handle:
        while True:
            chunk = response.read(DOWNLOAD_CHUNK)
            if not chunk:
                return size, sha256, sha512
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                raise ComponentError(
                    f"{component.name}: {component.url} is larger than {MAX_DOWNLOAD_BYTES} bytes"
                )
            sha256.update(chunk)
            sha512.update(chunk)
            handle.write(chunk)


def download_component(
    component: Component,
    directory: str,
    opener: Any = None,
    log: Callable[[str], None] = print,
) -> str:
    """Download ``component`` into ``directory`` and check it; the file's path."""
    opener = opener or default_opener()
    target = os.path.join(directory, f"{component.sha256}.download")
    last_error: Exception | None = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            size, sha256, sha512 = _fetch(opener, component, target)
            last_error = None
            break
        except urllib.error.HTTPError as error:
            last_error = error
            if 400 <= error.code < 500 and error.code != 429:
                break
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
            last_error = error
        if attempt < DOWNLOAD_ATTEMPTS:
            log(f"{component.name}: download attempt {attempt} failed ({last_error}); retrying")
            time.sleep(2 * attempt)
    if last_error is not None:
        raise ComponentError(
            f"{component.name}: cannot download {component.url}: {last_error}. The "
            "function needs outbound HTTPS access to that host."
        )
    actual = sha256.hexdigest()
    if actual != component.sha256 or size != component.size:
        os.remove(target)
        raise ChecksumError(
            f"{component.name}: {component.url} has SHA-256 {actual} and {size} bytes; "
            f"the release pins {component.sha256} and {component.size} bytes. Nothing was "
            "added to the image; the download was not used."
        )
    if component.integrity:
        expected = component.integrity[len("sha512-") :]
        if base64.b64encode(sha512.digest()).decode() != expected:
            os.remove(target)
            raise ChecksumError(
                f"{component.name}: {component.url} does not match the lockfile's "
                "integrity value; the download was not used."
            )
    log(f"{component.name}: {size} bytes from {component.url}, SHA-256 verified")
    return target


# --- the layer ------------------------------------------------------------------


@dataclass
class Layer:
    path: str
    digest: str
    diff_id: str
    size: int
    uncompressed: int
    files: int


class _Counted:
    """Hashes and counts what is written, then passes it on."""

    def __init__(self, target: Any):
        self.target = target
        self.hash = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self.hash.update(data)
        self.size += len(data)
        self.target.write(data)
        return len(data)

    def flush(self) -> None:
        pass


class _LayerWriter:
    def __init__(self, out: tarfile.TarFile, components: ComponentSet):
        self.out = out
        self.components = components
        self.entries: set = set()
        self.files = 0

    def _info(self, name: str, kind: bytes, mode: int, mtime: int, size: int = 0) -> Any:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.mode = mode
        info.mtime = mtime
        info.size = size
        info.uid, info.gid = self.components.uid, self.components.gid
        info.uname, info.gname = self.components.user, self.components.group
        return info

    def directory(self, name: str, mtime: int = 0) -> None:
        if name in self.entries:
            return
        self.entries.add(name)
        self.out.addfile(self._info(name, tarfile.DIRTYPE, DIRECTORY_MODE, mtime))

    def parent(self, name: str, uid: int, gid: int, mode: int) -> None:
        """A directory above the components, as the image already has it."""
        self.entries.add(name)
        info = self._info(name, tarfile.DIRTYPE, mode, 0)
        info.uid, info.gid = uid, gid
        info.uname = self.components.user if uid == self.components.uid else ""
        info.gname = self.components.group if gid == self.components.gid else ""
        self.out.addfile(info)

    def add(self, component: Component, archive: str) -> None:
        self.directory(component.path)
        executables = set(component.executables)
        placed = set()
        with tarfile.open(archive, mode="r|gz") as source:
            for member in source:
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                if component.strip and (name + "/") == component.strip:
                    continue
                if not name.startswith(component.strip):
                    raise ComponentError(
                        f"{component.name}: archive entry {member.name!r} is outside "
                        f"{component.strip!r}"
                    )
                relative = _entry_path(name[len(component.strip) :], component.name)
                target = f"{component.path}/{relative}"
                parts = target.split("/")
                for depth in range(len(component.path.split("/")) + 1, len(parts)):
                    self.directory("/".join(parts[:depth]))
                if member.isdir():
                    self.directory(target, int(member.mtime))
                    continue
                if not member.isreg():
                    raise ComponentError(
                        f"{component.name}: archive entry {member.name!r} is not a regular "
                        "file or a directory"
                    )
                if target in self.entries:
                    raise ComponentError(f"{component.name}: {member.name!r} appears twice")
                self.entries.add(target)
                mode = EXECUTABLE_MODE if relative in executables else FILE_MODE
                if member.mode & 0o111:
                    mode = EXECUTABLE_MODE
                info = self._info(target, tarfile.REGTYPE, mode, int(member.mtime), member.size)
                self.out.addfile(info, source.extractfile(member))
                placed.add(relative)
                self.files += 1
        missing = sorted(executables - placed)
        if missing:
            raise ComponentError(f"{component.name}: the archive has no {', '.join(missing)}")


def build_layer(components: ComponentSet, archives: dict[str, str], out_path: str) -> Layer:
    """Write the layer of ``components`` (``archives`` maps a name to its download)."""
    with open(out_path, "wb") as raw:
        compressed = _Counted(raw)
        with gzip.GzipFile(
            filename="", mode="wb", fileobj=compressed, compresslevel=GZIP_LEVEL, mtime=0
        ) as zipped:
            plain = _Counted(zipped)
            with tarfile.open(fileobj=plain, mode="w|", format=tarfile.PAX_FORMAT) as out:
                writer = _LayerWriter(out, components)
                for path, uid, gid, mode in components.directories:
                    writer.parent(path, uid, gid, mode)
                for component in components.components:
                    writer.add(component, archives[component.name])
    return Layer(
        path=out_path,
        digest="sha256:" + compressed.hash.hexdigest(),
        diff_id="sha256:" + plain.hash.hexdigest(),
        size=compressed.size,
        uncompressed=plain.size,
        files=writer.files,
    )


# --- the manifests --------------------------------------------------------------


def _dumps(document: Any) -> bytes:
    return json.dumps(document, separators=(",", ":")).encode()


def _load(data: bytes, what: str) -> dict[str, Any]:
    try:
        document = json.loads(data)
    except ValueError:
        raise LayoutError(f"{what} is not JSON") from None
    if not isinstance(document, dict):
        raise LayoutError(f"{what} is not a JSON object")
    return document


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class ImagePlan:
    """The published image: its top manifest and the one image manifest inside it."""

    top_digest: str
    top_media_type: str
    top: dict[str, Any]
    manifest_digest: str
    manifest: dict[str, Any]
    config: dict[str, Any]

    @property
    def architecture(self) -> str:
        arch = str(self.config.get("architecture") or "")
        if not _ARCH.match(arch):
            raise LayoutError(f"the image config names no architecture ({arch!r})")
        return arch


def plan_image(read_blob: Callable[[str], bytes], top_digest: str) -> ImagePlan:
    """Read the published image (an image manifest, or an index holding one)."""
    data = read_blob(top_digest)
    if _digest(data) != top_digest:
        raise LayoutError(f"the manifest {top_digest} does not match its digest")
    top = _load(data, f"manifest {top_digest}")
    media_type = str(top.get("mediaType") or MANIFEST_MEDIA_TYPES[0])
    manifest_digest, manifest = top_digest, top
    if media_type in _INDEX_TYPES:
        images = [
            d
            for d in top.get("manifests") or []
            if d.get("artifactType") != SOCI_ARTIFACT_TYPE
            and SOCI_IMAGE_ANNOTATION not in (d.get("annotations") or {})
        ]
        if len(images) != 1:
            raise ComponentError(
                f"the image index {top_digest} holds {len(images)} images; components "
                "can be added to an index holding exactly one"
            )
        manifest_digest = images[0]["digest"]
        child = read_blob(manifest_digest)
        if _digest(child) != manifest_digest:
            raise LayoutError(f"the manifest {manifest_digest} does not match its digest")
        manifest = _load(child, f"manifest {manifest_digest}")
    elif media_type not in MANIFEST_MEDIA_TYPES:
        raise ComponentError(f"the image {top_digest} has media type {media_type}")
    config_digest = manifest["config"]["digest"]
    config_data = read_blob(config_digest)
    if _digest(config_data) != config_digest:
        raise LayoutError(f"the config {config_digest} does not match its digest")
    return ImagePlan(
        top_digest=top_digest,
        top_media_type=media_type,
        top=top,
        manifest_digest=manifest_digest,
        manifest=manifest,
        config=_load(config_data, f"config {config_digest}"),
    )


@dataclass
class CompletedImage:
    digest: str
    media_type: str
    blobs: dict[str, bytes] = field(default_factory=dict)


def append_layer(plan: ImagePlan, layer: Layer, created_by: str) -> CompletedImage:
    """New config, manifest and (for an index) index with ``layer`` on top."""
    config = json.loads(json.dumps(plan.config))
    rootfs = config.setdefault("rootfs", {"type": "layers", "diff_ids": []})
    rootfs.setdefault("diff_ids", []).append(layer.diff_id)
    entry: dict[str, Any] = {"created_by": created_by, "comment": "lma image bootstrap"}
    if config.get("created"):
        entry = {"created": config["created"], **entry}
    config.setdefault("history", []).append(entry)
    config_bytes = _dumps(config)

    manifest = json.loads(json.dumps(plan.manifest))
    media_type = str(manifest.get("mediaType") or MANIFEST_MEDIA_TYPES[0])
    manifest["config"] = dict(
        manifest["config"], digest=_digest(config_bytes), size=len(config_bytes)
    )
    manifest["layers"] = list(manifest.get("layers") or []) + [
        {"mediaType": _LAYER_TYPE[media_type], "digest": layer.digest, "size": layer.size}
    ]
    manifest_bytes = _dumps(manifest)
    blobs = {_digest(config_bytes): config_bytes, _digest(manifest_bytes): manifest_bytes}
    if plan.top_digest == plan.manifest_digest:
        return CompletedImage(_digest(manifest_bytes), media_type, blobs)

    new_manifest = _digest(manifest_bytes)
    index = json.loads(json.dumps(plan.top))
    for descriptor in index["manifests"]:
        annotations = descriptor.get("annotations") or {}
        if descriptor["digest"] == plan.manifest_digest:
            descriptor["digest"] = new_manifest
            descriptor["size"] = len(manifest_bytes)
        elif annotations.get(SOCI_IMAGE_ANNOTATION) == plan.manifest_digest:
            descriptor["annotations"] = dict(annotations, **{SOCI_IMAGE_ANNOTATION: new_manifest})
    index_bytes = _dumps(index)
    blobs[_digest(index_bytes)] = index_bytes
    return CompletedImage(_digest(index_bytes), plan.top_media_type, blobs)


class OverlaySource(LayoutSource):
    """A layout source with some blobs held here (bytes, or files) over another."""

    def __init__(self, base: LayoutSource, blobs: dict[str, bytes], files: dict[str, str]):
        self.base = base
        self.blobs = dict(blobs)
        self.files = dict(files)
        self.manifest_name = base.manifest_name

    def describe(self) -> str:
        return f"{self.base.describe()} and the components added here"

    def read_file(self, name: str) -> bytes:
        return self.base.read_file(name)

    def read_blob(self, digest: str) -> bytes:
        if digest in self.blobs:
            return self.blobs[digest]
        if digest in self.files:
            with open(self.files[digest], "rb") as handle:
                return handle.read()
        return self.base.read_blob(digest)

    def read_range(self, digest: str, first: int, last: int) -> bytes:
        if digest in self.blobs:
            return self.blobs[digest][first : last + 1]
        if digest in self.files:
            with open(self.files[digest], "rb") as handle:
                handle.seek(first)
                return handle.read(last - first + 1)
        return self.base.read_range(digest, first, last)

    def blob_size(self, digest: str) -> int | None:
        if digest in self.blobs:
            return len(self.blobs[digest])
        if digest in self.files:
            return os.path.getsize(self.files[digest])
        return self.base.blob_size(digest)


# --- the repository -------------------------------------------------------------


def find_tagged(copier: Copier, tag: str) -> str | None:
    """The digest of the image ``tag`` names in the copier's repository, if any."""
    try:
        response = copier._ecr("DescribeImages", imageIds=[{"imageTag": tag}])
    except AwsCallError as error:
        if error.code == "ImageNotFoundException":
            return None
        raise
    details = response.get("imageDetails") or []
    return details[0].get("imageDigest") if details else None


def tag_image(copier: Copier, completed: CompletedImage, tag: str) -> None:
    try:
        copier._ecr(
            "PutImage",
            imageManifest=completed.blobs[completed.digest].decode(),
            imageManifestMediaType=completed.media_type,
            imageDigest=completed.digest,
            imageTag=tag,
        )
    except AwsCallError as error:
        if error.code != "ImageAlreadyExistsException":
            raise


@dataclass
class Completion:
    """What :func:`complete` did."""

    complete: bool
    digest: str
    tag: str
    built: bool
    components: str
    layer: Layer | None = None
    seconds: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "complete": self.complete,
            "digest": self.digest,
            "tag": self.tag,
            "built": self.built,
            "components": self.components,
            "seconds": {k: round(v, 1) for k, v in self.seconds.items()},
        }
        if self.layer:
            out["layer"] = {
                "digest": self.layer.digest,
                "size": self.layer.size,
                "uncompressed": self.layer.uncompressed,
                "files": self.layer.files,
            }
        return out


def existing_completion(
    copier: Copier, source: LayoutSource, record: dict[str, Any], spec: dict[str, Any]
) -> tuple[str | None, str]:
    """``(digest of the completed image or None, its tag)``, downloading nothing."""
    plan = plan_image(source.read_blob, record["digest"])
    components = resolve_components(spec, plan.architecture)
    tag = completion_tag(completion_key(record["digest"], components))
    return find_tagged(copier, tag), tag


def complete(
    copier: Copier,
    source: LayoutSource,
    record: dict[str, Any],
    spec: dict[str, Any],
    *,
    work_dir: str,
    deadline: Callable[[], float] | None = None,
    opener: Any = None,
    log: Callable[[str], None] = print,
) -> Completion:
    """Add the spec's components to the image ``record`` names; see the module doc."""
    started = time.monotonic()
    plan = plan_image(source.read_blob, record["digest"])
    components = resolve_components(spec, plan.architecture)
    tag = completion_tag(completion_key(record["digest"], components))
    found = find_tagged(copier, tag)
    if found:
        log(f"the image with {components.describe()} is already {found} ({tag})")
        return Completion(True, found, tag, False, components.describe())
    if deadline is not None and deadline() < COMPONENT_SECONDS:
        raise NeedsTime()
    shutil.rmtree(work_dir, ignore_errors=True)
    os.makedirs(work_dir)
    try:
        needed = SPACE_FACTOR * sum(c.size for c in components.components)
        free = shutil.disk_usage(work_dir).free
        if free < needed:
            raise ComponentError(
                f"{work_dir} has {free} bytes free and the components need about "
                f"{needed}; raise the function's EphemeralStorage"
            )
        seconds: dict[str, float] = {}
        mark = time.monotonic()
        archives = {
            c.name: download_component(c, work_dir, opener=opener, log=log)
            for c in components.components
        }
        seconds["download"] = time.monotonic() - mark
        mark = time.monotonic()
        layer = build_layer(components, archives, os.path.join(work_dir, "layer.tar.gz"))
        for path in archives.values():
            os.remove(path)
        seconds["build"] = time.monotonic() - mark
        log(
            f"layer {layer.digest}: {layer.files} files, {layer.uncompressed} bytes, "
            f"{layer.size} compressed"
        )
        completed = append_layer(
            plan, layer, f"lma image bootstrap: add {components.describe()}"
        )
        overlay = OverlaySource(source, completed.blobs, {layer.digest: layer.path})
        mark = time.monotonic()
        uploader = Copier(
            copier.repository,
            overlay,
            ecr_client=copier.ecr,
            workers=copier.workers,
            deadline=copier.deadline,
            reserve_seconds=copier.reserve_seconds,
            blob_bytes_per_second=copier.blob_bytes_per_second,
            log=copier.log,
        )
        outcome = uploader.copy(
            [{"key": f"{record['key']} with components", "digest": completed.digest,
              "mediaType": completed.media_type}]
        )
        seconds["upload"] = time.monotonic() - mark
        if not outcome.complete:
            return Completion(False, completed.digest, tag, True, components.describe(), layer)
        tag_image(copier, completed, tag)
        seconds["total"] = time.monotonic() - started
        return Completion(True, completed.digest, tag, True, components.describe(), layer, seconds)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

