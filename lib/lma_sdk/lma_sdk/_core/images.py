# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Build the container images at publish time, and publish them as an OCI layout.

The websocket transcriber and the virtual participant (ECS launch types) run
container images. ``lma publish`` builds them here, so a stack deployment builds
nothing: each stack's ``ImageBootstrap`` custom resource copies its images from the
artifacts bucket into the stack's own ECR repository
(``image_bootstrap/handler.py``), and its task definition pins the image by digest.
Ported from the GenAI IDP accelerator's image store and publisher.

Build
    :func:`build_images` runs one ``docker buildx build`` per image, on the
    docker-container builder ``lma-publish``, and exports it as an OCI tarball with
    ``rewrite-timestamp=true``, which :class:`Store` merges into one local OCI
    layout. Blobs are content-addressed and checked against their names as they are
    written, so a layer shared by two images is stored once. Each image is cached
    under :func:`cache_key`, a hash of what it is built from (no path, bucket or
    Region), so publishing the same checkout again, or to another Region, reuses the
    image; ``no_cache`` rebuilds it with ``--no-cache``. The key includes the
    digest each ``FROM`` image's tag names when the publish runs
    (:func:`base_image_digests`), so a base image republished under the same tag
    (a security patch) changes the key and the image is rebuilt from it. Every build
    passes ``--pull``, so BuildKit uses the base images the key names rather than
    copies it cached earlier.

    The build runs on the local Docker (:func:`check_buildx`) or, where there is
    none, on AWS CodeBuild in the publishing account
    (``remote_image_builder.py``); either way it produces the same OCI tarball,
    which is imported here.

SOCI
    An image whose spec sets ``soci`` (the Virtual Participant's, which Fargate
    lazily loads) is converted after its build with ``soci convert --standalone``
    (:data:`SOCI_RELEASE`, downloaded once and checked against its SHA-256), which
    adds a SOCI index manifest v2 beside the image and returns both in an image
    index. The index is what the layout stores and the template pins; its first
    manifest is the image, annotated with the SOCI index's digest, so a runtime
    that ignores SOCI (Docker on the EC2 launch type) runs the same image.

Upload
    :func:`upload_layout` copies the blobs an image list needs to
    ``<layout prefix>/blobs/sha256/<hex>`` (a blob already there with the same size
    is skipped without being read), and then the list itself to
    ``<layout prefix>/manifests/sha256-<hex>.json``, named by the SHA-256 of its own
    bytes. The list goes last, so a reader never sees a list whose blobs are missing,
    and its name is never given other bytes, so a stack deploying an earlier publish
    of the same version still reads the list it was stamped with.

Stamp
    A template names each image as ``<IMAGE_DIGEST:<key>>``;
    :func:`stamp_image_digests` replaces the token with the image's manifest digest
    and refuses a token that names no built image. :func:`refuse_unresolved_tokens`
    refuses a template that still holds any publish token.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import platform as host_platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PUBLISH_BUILDER = "lma-publish"
IMAGES_SCHEMA_VERSION = 1
#: Bumped when what goes into the cache key, or how an image is built, changes.
CACHE_RECIPE_VERSION = "2"
#: Directories whose contents never go into an image's cache key.
CACHE_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
    }
)
#: Concurrent blob uploads. Each runs its own multipart transfer.
UPLOAD_WORKERS = 8
#: Lines of build output kept for the error message of a failed build.
ERROR_TAIL_LINES = 40
#: The soci-snapshotter CLI that adds SOCI indexes, and the SHA-256 of each release
#: tarball it is unpacked from.
SOCI_RELEASE = "0.16.1"
SOCI_TARBALL_SHA256 = {
    "amd64": "2ad05a0430042885a7b2ab4a707a85250117dd39f41adc097e83a00a83ae4bc7",
    "arm64": "8cea5bd515c5beda5d9e9ba3ddaadcf3e2a5fcd11ea3492630cbd91da68db8a3",
}
SOCI_INDEX_ARTIFACT_TYPE = "application/vnd.amazon.soci.index.v2+json"

_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_DEFAULT_MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"

#: ``<IMAGE_DIGEST:<key>>``.
DIGEST_TOKEN = re.compile(r"<IMAGE_DIGEST:(?P<key>[a-z0-9][a-z0-9._-]*)>")
#: Any publish token a template can still hold after substitution.
UNRESOLVED_TOKEN = re.compile(r"<IMAGE_DIGEST:[^>\s]*>|<[A-Za-z0-9_]*_TOKEN>")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

Runner = Callable[[Sequence[str]], "tuple[int, str]"]
#: Builds one image into an OCI tarball: ``(spec, tarball path, no_cache)``.
TarBuilder = Callable[["ImageSpec", Path, bool], None]
#: Resolves a base image reference to the digest its tag names now.
Resolver = Callable[[str], str]


class ImageBuildError(Exception):
    """An image cannot be built, stored, uploaded or stamped."""


class UnresolvedTokenError(ImageBuildError):
    """A template still holds a publish token."""


@dataclass(frozen=True)
class ImageSpec:
    """One image to build: its key, build context, platform and build arguments."""

    key: str
    context: Path
    platform: str
    dockerfile: Path | None = None
    build_args: dict = field(default_factory=dict)
    stacks: tuple = ()
    #: Add a SOCI index (manifest v2) after the build, for Fargate lazy loading.
    soci: bool = False

    def __hash__(self) -> int:  # build_args is a dict; the key identifies the spec
        return hash(self.key)


# --------------------------------------------------------------------------- #
# Prerequisites
# --------------------------------------------------------------------------- #


def check_buildx() -> str | None:
    """Why ``docker buildx`` cannot be used here, or ``None`` when it can."""
    if shutil.which("docker") is None:
        return "Docker is not installed (the container images are built at publish)."
    try:
        result = subprocess.run(
            ["docker", "buildx", "version"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"docker buildx could not be run: {error}"
    if result.returncode != 0:
        return (
            "The Docker buildx plugin is required to build the container images at "
            "publish: https://docs.docker.com/build/install-buildx/ "
            f"({(result.stderr or result.stdout).strip()[-200:]})"
        )
    return None


# --------------------------------------------------------------------------- #
# The local OCI layout
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Manifest:
    digest: str
    media_type: str
    size: int
    config: str
    layers: tuple
    #: For an image index: the manifests it lists.
    children: tuple = ()

    def blobs(self) -> list:
        if self.children:
            out = [self.digest]
            for child in self.children:
                out += [b for b in child.blobs() if b not in out]
            return out
        return [self.digest, self.config, *(d for d, _ in self.layers)]


class Store:
    """A local OCI image layout under ``root``."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.blob_dir = self.root / "blobs" / "sha256"

    def init(self) -> None:
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        layout = self.root / "oci-layout"
        if not layout.is_file():
            layout.write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")

    def blob_path(self, digest: str) -> Path:
        algorithm, _, hexdigest = str(digest).partition(":")
        if algorithm != "sha256" or not re.fullmatch(r"[0-9a-f]{64}", hexdigest):
            raise ImageBuildError(f"unsupported digest {digest!r}")
        return self.blob_dir / hexdigest

    def has(self, digest: str) -> bool:
        return self.blob_path(digest).is_file()

    def read(self, digest: str) -> bytes:
        return self.blob_path(digest).read_bytes()

    def put(self, digest: str, stream: Any) -> None:
        """Store a blob from a stream unless present, checking its digest."""
        final = self.blob_path(digest)
        if final.is_file():
            return
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        tmp = final.with_name(f".{final.name}.{os.getpid()}.{id(stream)}")
        hasher = hashlib.sha256()
        with open(tmp, "wb") as out:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                hasher.update(chunk)
                out.write(chunk)
        if f"sha256:{hasher.hexdigest()}" != digest:
            tmp.unlink()
            raise ImageBuildError(f"blob {digest} does not hash to its name")
        os.replace(tmp, final)

    def manifest(self, digest: str) -> Manifest:
        raw = self.read(digest)
        data = json.loads(raw)
        if data.get("mediaType") in _INDEX_TYPES or ("manifests" in data and "config" not in data):
            children = []
            for entry in data.get("manifests") or []:
                child = self.manifest(entry["digest"])
                if child.children:
                    raise ImageBuildError(f"index {digest} lists another index")
                children.append(child)
            return Manifest(
                digest=digest,
                media_type=data["mediaType"],
                size=len(raw),
                config="",
                layers=(),
                children=tuple(children),
            )
        return Manifest(
            digest=digest,
            media_type=data.get("mediaType", _DEFAULT_MANIFEST_TYPE),
            size=len(raw),
            config=data["config"]["digest"],
            layers=tuple((layer["digest"], layer["size"]) for layer in data["layers"]),
        )

    def complete(self, manifest_digest: str) -> bool:
        """Whether the manifest and every blob it names are present."""
        try:
            if not self.has(manifest_digest):
                return False
            return all(self.has(d) for d in self.manifest(manifest_digest).blobs())
        except (ValueError, KeyError, OSError, ImageBuildError):
            return False

    def import_oci_index_tar(self, tar_path: Path) -> Manifest:
        """Merge an OCI tarball whose one entry is an image index; return the index.

        This is what ``soci convert`` writes: an index listing the image manifest
        and its SOCI index manifest. Every blob of every listed manifest is stored.
        """
        with tarfile.open(tar_path) as archive:
            index = json.load(_member(archive, "index.json"))
            descriptors = index.get("manifests") or []
            if len(descriptors) != 1 or descriptors[0].get("mediaType") not in _INDEX_TYPES:
                raise ImageBuildError(f"{Path(tar_path).name}: expected one image index")
            top = descriptors[0]["digest"]
            raw = _member(archive, _blob_name(top)).read()
            wanted = [top]
            for entry in json.loads(raw).get("manifests") or []:
                child = json.loads(_member(archive, _blob_name(entry["digest"])).read())
                wanted += [
                    entry["digest"],
                    child["config"]["digest"],
                    *(layer["digest"] for layer in child.get("layers") or []),
                ]
            for digest in dict.fromkeys(wanted):
                self.put(digest, _member(archive, _blob_name(digest)))
        return self.manifest(top)

    def import_oci_tar(self, tar_path: Path, platform: str) -> Manifest:
        """Merge one exported OCI tarball; return its one image manifest for ``platform``."""
        os_name, _, rest = platform.partition("/")
        architecture = rest.split("/", 1)[0]
        with tarfile.open(tar_path) as archive:
            index = json.load(_member(archive, "index.json"))
            descriptors = index.get("manifests") or []
            if len(descriptors) != 1:
                raise ImageBuildError(
                    f"{Path(tar_path).name}: expected one image, found {len(descriptors)}"
                )
            descriptor = descriptors[0]
            raw = _member(archive, _blob_name(descriptor["digest"])).read()
            if descriptor.get("mediaType") in _INDEX_TYPES or (
                json.loads(raw).get("mediaType") in _INDEX_TYPES
            ):
                children = [
                    m
                    for m in json.loads(raw).get("manifests", [])
                    if (m.get("platform") or {}).get("architecture") == architecture
                    and (m.get("platform") or {}).get("os", os_name) == os_name
                ]
                if len(children) != 1:
                    raise ImageBuildError(
                        f"{Path(tar_path).name}: no single {platform} manifest in the index"
                    )
                descriptor = children[0]
                raw = _member(archive, _blob_name(descriptor["digest"])).read()
            data = json.loads(raw)
            for digest in [
                descriptor["digest"],
                data["config"]["digest"],
                *(layer["digest"] for layer in data["layers"]),
            ]:
                self.put(digest, _member(archive, _blob_name(digest)))
        return self.manifest(descriptor["digest"])


def _blob_name(digest: str) -> str:
    return "blobs/sha256/" + digest.split(":", 1)[1]


def _member(archive: tarfile.TarFile, name: str) -> Any:
    try:
        handle = archive.extractfile(name)
    except KeyError:
        handle = None
    if handle is None:
        raise ImageBuildError(f"the exported image has no {name}")
    return handle


def _atomic_json(path: Path, data: object) -> bytes:
    body = (json.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    # A name of its own per write, so two writers of one path never share the
    # temporary file (the last replace wins, with a whole file either way).
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(body)
    os.replace(tmp, path)
    return body


# --------------------------------------------------------------------------- #
# Cache keys and the build
# --------------------------------------------------------------------------- #


def _context_files(context: Path) -> list:
    files = []
    for root, dirs, names in os.walk(context):
        dirs[:] = sorted(d for d in dirs if d not in CACHE_SKIP_DIRS)
        for name in sorted(names):
            files.append(Path(root) / name)
    return sorted(files, key=lambda p: p.relative_to(context).as_posix())


def cache_key(spec: ImageSpec, bases: dict | None = None) -> str:
    """A hash of what ``spec``'s image is built from: no path, bucket or Region.

    ``bases`` maps each base image reference of the Dockerfile to the digest it
    resolved to (:func:`base_image_digests`).
    """
    context = Path(spec.context)
    dockerfile = Path(spec.dockerfile) if spec.dockerfile else context / "Dockerfile"
    hasher = hashlib.sha256()

    def add(label: str, value: bytes) -> None:
        hasher.update(label.encode() + b"\0" + str(len(value)).encode() + b"\0")
        hasher.update(value)

    add("recipe", CACHE_RECIPE_VERSION.encode())
    add("platform", spec.platform.encode())
    add("dockerfile", dockerfile.read_bytes())
    for name, value in sorted((spec.build_args or {}).items()):
        add("arg", f"{name}={value}".encode())
    for ref, digest in sorted((bases or {}).items()):
        add("base", f"{ref}@{digest}".encode())
    if spec.soci:
        add("soci", SOCI_RELEASE.encode())
    for path in _context_files(context):
        add("path", path.relative_to(context).as_posix().encode())
        add("file", path.read_bytes())
    return hasher.hexdigest()


# --------------------------------------------------------------------------- #
# Base images
# --------------------------------------------------------------------------- #

_ARG_REF = re.compile(r"\$(?:\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)(?::?-(?P<default>[^}]*))?\}|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))")
_MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
#: Seconds each registry request may take.
REGISTRY_TIMEOUT = 30


def _instructions(text: str) -> list:
    """The Dockerfile's instructions, continuation lines joined, comments dropped."""
    joined: list = []
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        joined.append(pending + line)
        pending = ""
    if pending.strip():
        joined.append(pending)
    return joined


def parse_base_images(text: str, build_args: dict | None = None) -> list:
    """The registry images a Dockerfile's ``FROM`` lines name, in order, deduplicated.

    ``scratch`` and earlier stages are not images. ``ARG`` defaults declared before
    the first ``FROM`` are substituted, overridden by ``build_args``.
    """
    args: dict = {}
    seen_from = False
    stages: set = set()
    refs: list = []

    def substitute(value: str) -> str:
        def one(match: re.Match[str]) -> str:
            name = match.group("braced") or match.group("bare")
            if name in args and args[name] != "":
                return args[name]
            return match.group("default") or ""

        return _ARG_REF.sub(one, value)

    for instruction in _instructions(text):
        word, _, rest = instruction.partition(" ")
        word = word.upper()
        if word == "ARG" and not seen_from:
            # One instruction may declare several: ARG A=1 B=2.
            for token in rest.split():
                name, _, default = token.partition("=")
                args[name] = (build_args or {}).get(name, default.strip('"').strip("'"))
        elif word == "FROM":
            seen_from = True
            tokens = [t for t in rest.split() if not t.startswith("--")]
            if not tokens:
                continue
            image = substitute(tokens[0])
            if len(tokens) >= 3 and tokens[1].upper() == "AS":
                alias = tokens[2].lower()
            else:
                alias = ""
            if image.lower() != "scratch" and image.lower() not in stages and image not in refs:
                refs.append(image)
            if alias:
                stages.add(alias)
    return refs


def _split_reference(ref: str) -> tuple:
    """``(registry host, repository, tag or digest)`` of an image reference."""
    name, at, digest = ref.partition("@")
    first, slash, remainder = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        host, path = first, remainder
    else:
        host, path = "registry-1.docker.io", name
    if host in ("docker.io", "index.docker.io"):
        host = "registry-1.docker.io"
    last = path.rsplit("/", 1)[-1]
    if ":" in last:
        path, _, tag = path.rpartition(":")
    else:
        tag = "latest"
    if host == "registry-1.docker.io" and "/" not in path:
        path = f"library/{path}"
    return host, path, (digest if at else tag)


def _bearer_token(challenge: str, opener: Callable) -> str | None:
    """An anonymous pull token for a ``WWW-Authenticate: Bearer ...`` challenge."""
    if not challenge.lower().startswith("bearer "):
        return None
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.pop("realm", "")
    if not realm.startswith("https://"):
        return None
    url = realm + "?" + urllib.parse.urlencode(params)
    with opener(urllib.request.Request(url), timeout=REGISTRY_TIMEOUT) as response:
        body = json.loads(response.read() or b"{}")
    return body.get("token") or body.get("access_token")


def resolve_base_image(ref: str, opener: Callable = urllib.request.urlopen) -> str:
    """The digest ``ref``'s tag names in its registry now (anonymous pull access).

    A reference pinned by digest is returned as it is. For a multi-platform image
    this is the digest of its index, which changes whenever any of its platforms
    does.
    """
    host, repository, tag = _split_reference(ref)
    if _DIGEST.match(tag):
        return tag
    url = f"https://{host}/v2/{repository}/manifests/{tag}"
    headers = {"Accept": _MANIFEST_ACCEPT}

    def request(method: str) -> Any:
        return opener(
            urllib.request.Request(url, headers=headers, method=method),
            timeout=REGISTRY_TIMEOUT,
        )

    try:
        try:
            response = request("HEAD")
        except urllib.error.HTTPError as error:
            if error.code != 401:
                raise
            token = _bearer_token(error.headers.get("WWW-Authenticate", ""), opener)
            if not token:
                raise
            headers["Authorization"] = f"Bearer {token}"
            response = request("HEAD")
        with response:
            digest = response.headers.get("Docker-Content-Digest", "")
        if not _DIGEST.match(digest):
            with request("GET") as response:
                digest = "sha256:" + hashlib.sha256(response.read()).hexdigest()
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ImageBuildError(
            f"could not resolve the base image {ref} in {host} ({error}). The publish "
            "keys each image by the digests of its base images; pin the FROM line "
            "with @sha256:<digest>, or publish from a host that can reach the registry"
        ) from error
    return digest


def base_image_digests(spec: ImageSpec, resolver: Resolver | None = None) -> dict:
    """``{reference: digest}`` of every base image ``spec``'s Dockerfile names."""
    dockerfile = Path(spec.dockerfile) if spec.dockerfile else Path(spec.context) / "Dockerfile"
    refs = parse_base_images(dockerfile.read_text(encoding="utf-8"), spec.build_args)
    resolve = resolver or resolve_base_image
    return {ref: resolve(ref) for ref in refs}


def _default_runner(log: Callable[[str], None]) -> Runner:
    def run(argv: Sequence[str]) -> tuple[int, str]:
        process = subprocess.Popen(
            list(argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        lines: list = []
        assert process.stdout is not None
        for line in process.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            log(line)
        return process.wait(), "\n".join(lines)

    return run


def buildx_command(spec: ImageSpec, output: Path, no_cache: bool) -> list:
    context = Path(spec.context)
    command = [
        "docker",
        "buildx",
        "build",
        "--builder",
        PUBLISH_BUILDER,
        "--platform",
        spec.platform,
        "--provenance=false",
        "--sbom=false",
        "--build-arg",
        "SOURCE_DATE_EPOCH=0",
    ]
    for name, value in sorted((spec.build_args or {}).items()):
        command += ["--build-arg", f"{name}={value}"]
    # --pull always: the cache key names the base images' current digests, so the
    # build must use those rather than copies BuildKit cached earlier. It still
    # pulls by tag: a tag moved in the seconds between the lookup and the pull
    # would leave the record naming the earlier digest, and the next publish
    # (whose key then differs) rebuilds.
    command += ["--pull"]
    if no_cache:
        command += ["--no-cache"]
    command += [
        "--file",
        str(spec.dockerfile or context / "Dockerfile"),
        "--output",
        f"type=oci,dest={output},rewrite-timestamp=true",
        str(context),
    ]
    return command


def write_context_tarball(spec: ImageSpec, path: Path) -> str:
    """Write ``spec``'s build context as a deterministic ``.tar.gz``; its SHA-256.

    The files are the ones :func:`cache_key` hashes (directories in
    :data:`CACHE_SKIP_DIRS` are left out, at every depth; a local build sends them
    when a context has no ``.dockerignore``, which today only matters for files
    the Dockerfiles regenerate, such as ``node_modules`` and ``dist``), under ``context/``, with the Dockerfile
    as ``Dockerfile`` beside it. Owners and times are fixed; modes keep only the
    executable bit.
    """
    import gzip
    import io

    context = Path(spec.context)
    dockerfile = Path(spec.dockerfile) if spec.dockerfile else context / "Dockerfile"

    def info(name: str, size: int, mode: int) -> tarfile.TarInfo:
        member = tarfile.TarInfo(name)
        member.size = size
        member.mode = mode
        member.mtime = 0
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        return member

    with open(path, "wb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as zipped:
            with tarfile.open(fileobj=zipped, mode="w|") as archive:
                data = dockerfile.read_bytes()
                archive.addfile(info("Dockerfile", len(data), 0o644), io.BytesIO(data))
                for file in _context_files(context):
                    if file.is_symlink() or not file.is_file():
                        continue
                    data = file.read_bytes()
                    mode = 0o755 if os.access(file, os.X_OK) else 0o644
                    name = "context/" + file.relative_to(context).as_posix()
                    archive.addfile(info(name, len(data), mode), io.BytesIO(data))
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _tail(output: str) -> str:
    return "\n".join(deque(output.splitlines(), maxlen=ERROR_TAIL_LINES))


def ensure_builder(runner: Runner) -> None:
    """Create the docker-container builder ``lma-publish`` if missing, and start it."""
    code, _ = runner(["docker", "buildx", "inspect", PUBLISH_BUILDER])
    if code != 0:
        code, output = runner(
            [
                "docker",
                "buildx",
                "create",
                "--name",
                PUBLISH_BUILDER,
                "--driver",
                "docker-container",
            ]
        )
        if code != 0 and runner(["docker", "buildx", "inspect", PUBLISH_BUILDER])[0] != 0:
            raise ImageBuildError(
                f"could not create the builder {PUBLISH_BUILDER}:\n{_tail(output)}"
            )
    code, output = runner(["docker", "buildx", "inspect", "--bootstrap", PUBLISH_BUILDER])
    if code != 0:
        raise ImageBuildError(
            f"could not start the builder {PUBLISH_BUILDER}:\n{_tail(output)}"
        )


# --------------------------------------------------------------------------- #
# SOCI
# --------------------------------------------------------------------------- #


#: The image ``soci`` runs in on a host that is not Linux (macOS, Windows): any
#: Linux userland will do, because the release binary is static.
SOCI_RUNNER_IMAGE = (
    "public.ecr.aws/docker/library/busybox:stable"
    "@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
)


def _arch(machine: str) -> str:
    machine = machine.lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)


def _soci_architecture() -> str:
    return _arch(host_platform.machine())


def soci_download(tools_dir: Path, architecture: str, opener: Callable = urllib.request.urlopen) -> Path:
    """The Linux ``soci`` binary for ``architecture``, downloaded once and checked."""
    if architecture not in SOCI_TARBALL_SHA256:
        raise ImageBuildError(f"soci has no static Linux build for {architecture}")
    tool = Path(tools_dir) / f"soci-{SOCI_RELEASE}-{architecture}"
    if tool.is_file() and os.access(tool, os.X_OK):
        return tool
    name = f"soci-snapshotter-{SOCI_RELEASE}-linux-{architecture}-static.tar.gz"
    url = f"https://github.com/awslabs/soci-snapshotter/releases/download/v{SOCI_RELEASE}/{name}"
    try:
        with opener(urllib.request.Request(url), timeout=120) as response:
            data = response.read()
    except (urllib.error.URLError, OSError) as error:
        raise ImageBuildError(f"could not download the soci CLI from {url}: {error}") from error
    if hashlib.sha256(data).hexdigest() != SOCI_TARBALL_SHA256[architecture]:
        raise ImageBuildError(f"{url} does not have the SHA-256 this publish expects")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        member = archive.extractfile("soci")
        if member is None:
            raise ImageBuildError(f"{name} has no soci binary")
        binary = member.read()
    tool.parent.mkdir(parents=True, exist_ok=True)
    tmp = tool.with_name(f".{tool.name}.{os.getpid()}")
    tmp.write_bytes(binary)
    tmp.chmod(0o755)
    os.replace(tmp, tool)
    return tool


def soci_command(tools_dir: Path, run: Runner, opener: Callable = urllib.request.urlopen) -> list:
    """The argv prefix that runs ``soci``: natively on Linux, in a container elsewhere.

    macOS runs the static Linux binary in :data:`SOCI_RUNNER_IMAGE` on its Docker,
    with the layout directory (``tools_dir``'s parent, which holds the build's
    scratch files) mounted at the same path. Windows, and a macOS host without
    Docker, are refused: build with ``--image-builder remote``, which adds the
    index in CodeBuild.
    """
    tools_dir = Path(tools_dir).resolve()
    if host_platform.system() == "Linux":
        return [str(soci_download(tools_dir, _soci_architecture(), opener))]
    if host_platform.system() == "Windows":
        # Windows paths cannot be mounted or run as they are in a Linux container.
        raise ImageBuildError(
            "adding the Virtual Participant image's SOCI index needs the soci CLI, which "
            "runs on Linux only. On Windows, publish from WSL, or with --image-builder "
            "remote (the index is then added in CodeBuild)"
        )
    code, output = run(["docker", "version", "--format", "{{.Server.Arch}}"])
    architecture = _arch(output.strip().splitlines()[-1] if code == 0 and output.strip() else "")
    if code != 0 or architecture not in SOCI_TARBALL_SHA256:
        raise ImageBuildError(
            "adding the Virtual Participant image's SOCI index needs the soci CLI, which "
            f"runs on Linux only; on this {host_platform.system()} host it runs in a "
            "container, and Docker is not available. Publish with --image-builder remote "
            "(the index is then added in CodeBuild), or from Linux"
        )
    tool = soci_download(tools_dir, architecture, opener)
    root = str(tools_dir.parent)
    return ["docker", "run", "--rm", "-v", f"{root}:{root}", SOCI_RUNNER_IMAGE, str(tool)]


def soci_convert(
    command: Sequence[str], tar_in: Path, tar_out: Path, run: Runner, min_layer_size: int | None = None
) -> None:
    """Write ``tar_in``'s image with a SOCI index manifest v2 to ``tar_out``.

    ``min_layer_size`` overrides soci's own minimum (10 MB) for the layers it indexes.
    """
    sizes = ["--min-layer-size", str(min_layer_size)] if min_layer_size is not None else []
    code, output = run(
        [*command, "convert", "--standalone", "--format", "oci-archive", *sizes, str(tar_in), str(tar_out)]
    )
    if code != 0:
        raise ImageBuildError(f"soci convert failed (exit {code}):\n{_tail(output)}")


def is_soci_index_tar(tar_path: Path) -> bool:
    """Whether an OCI tarball already holds a SOCI-enabled image (an index with one)."""
    with tarfile.open(tar_path) as archive:
        descriptors = json.load(_member(archive, "index.json")).get("manifests") or []
        if len(descriptors) != 1 or descriptors[0].get("mediaType") not in _INDEX_TYPES:
            return False
        listed = json.loads(_member(archive, _blob_name(descriptors[0]["digest"])).read())
    return any(m.get("artifactType") == SOCI_INDEX_ARTIFACT_TYPE for m in listed.get("manifests") or [])


def _record(spec: ImageSpec, manifest: Manifest, bases: dict | None = None) -> dict:
    record = {
        "key": spec.key,
        "digest": manifest.digest,
        "mediaType": manifest.media_type,
        "size": manifest.size,
        "platform": spec.platform,
        "stacks": list(spec.stacks),
    }
    if bases:
        record["baseImages"] = dict(sorted(bases.items()))
    return record


def build_images(
    specs: Iterable[ImageSpec],
    layout_dir: Path,
    *,
    no_cache: bool = False,
    runner: Runner | None = None,
    log: Callable[[str], None] = print,
    tar_builder: TarBuilder | None = None,
    resolver: Resolver | None = None,
    workers: int = 1,
) -> dict:
    """Build each image into the layout at ``layout_dir``; ``{key: record}``.

    An image whose cache record names a manifest the layout holds in full is reused
    without building, unless ``no_cache``. ``tar_builder`` builds an image that is
    not; by default the local ``docker buildx`` (through ``runner``) does.
    ``resolver`` resolves each base image to its current digest for the cache key.
    With ``workers`` above one, that many images are built at once; the records are
    the same, in the order of ``specs``.
    """
    # Resolved, so the paths soci sees in a container match the mount.
    layout_dir = Path(layout_dir).resolve()
    store = Store(layout_dir / "oci")
    store.init()
    cache_dir = layout_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    run = runner or _default_runner(log)
    resolved: dict = {}

    def resolve(ref: str) -> str:
        # One registry lookup per base image per publish, however many images use it.
        if ref not in resolved:
            resolved[ref] = (resolver or resolve_base_image)(ref)
        return resolved[ref]

    specs = list(specs)
    records: dict = {}
    to_build: list = []
    same_sources: list = []
    seen: set = set()
    for spec in specs:
        if spec.key in seen:
            raise ImageBuildError(f"image key {spec.key!r} is listed twice")
        seen.add(spec.key)
        bases = base_image_digests(spec, resolve)
        for ref, digest in bases.items():
            log(f"[{spec.key}] base image {ref} is {digest}")
        key = cache_key(spec, bases)
        cached = cache_dir / f"{key}.json"
        if not no_cache and cached.is_file():
            try:
                digest = json.loads(cached.read_text(encoding="utf-8"))["digest"]
            except (ValueError, KeyError, OSError):
                digest = ""
            if digest and store.complete(digest):
                log(f"[{spec.key}] reusing the image built from the same sources ({digest})")
                records[spec.key] = _record(spec, store.manifest(digest), bases)
                continue
        # Before a local build of a SOCI image, so a host that cannot run soci is
        # told at once rather than after the build (a remote build adds the index
        # in CodeBuild and needs nothing here).
        soci = soci_command(layout_dir / "tools", run) if spec.soci and tar_builder is None else None
        if any(item[1] == cached for item in to_build):
            # Another image of this publish has the same sources (several functions
            # can share one code directory): built once, below, and reused.
            same_sources.append((spec, cached, bases))
            continue
        to_build.append((spec, cached, bases, soci))
    if to_build and tar_builder is None:
        ensure_builder(run)
    elif to_build and len(to_build) > 1 and workers > 1 and hasattr(tar_builder, "ensure"):
        # Create the remote builder's resources once, before the builds race to.
        tar_builder.ensure()

    def build(item: tuple) -> tuple:
        spec, cached, bases, soci = item
        tmp_dir = Path(tempfile.mkdtemp(prefix="lma-image-", dir=layout_dir))
        try:
            tar_path = tmp_dir / "image.tar"
            log(f"[{spec.key}] building for {spec.platform} from {spec.context}")
            if tar_builder is not None:
                tar_builder(spec, tar_path, no_cache)
            else:
                code, output = run(buildx_command(spec, tar_path, no_cache))
                if code != 0:
                    raise ImageBuildError(
                        f"docker buildx build of {spec.key} failed (exit {code}):\n{_tail(output)}"
                    )
            if spec.soci and is_soci_index_tar(tar_path):
                # The remote builder added the index in CodeBuild.
                manifest = store.import_oci_index_tar(tar_path)
            elif spec.soci:
                log(f"[{spec.key}] adding a SOCI index with soci {SOCI_RELEASE}")
                soci_tar = tmp_dir / "image-soci.tar"
                soci_convert(soci or soci_command(layout_dir / "tools", run), tar_path, soci_tar, run)
                tar_path.unlink()
                manifest = store.import_oci_index_tar(soci_tar)
            else:
                manifest = store.import_oci_tar(tar_path, spec.platform)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        _atomic_json(cached, {"digest": manifest.digest, "key": spec.key})
        log(f"[{spec.key}] built {manifest.digest}")
        return spec.key, _record(spec, manifest, bases), cached, manifest

    if workers > 1 and len(to_build) > 1:
        with concurrent.futures.ThreadPoolExecutor(min(workers, len(to_build))) as pool:
            built = list(pool.map(build, to_build))
    else:
        built = [build(item) for item in to_build]
    by_cache = {cached: manifest for _key, _record_, cached, manifest in built}
    records.update((key, record) for key, record, _cached, _manifest in built)
    for spec, cached, bases in same_sources:
        manifest = by_cache[cached]
        log(f"[{spec.key}] reusing the image built from the same sources ({manifest.digest})")
        records[spec.key] = _record(spec, manifest, bases)
    return {spec.key: records[spec.key] for spec in specs}


def write_image_list(layout_dir: Path, records: Iterable[dict], name: str) -> tuple[Path, str]:
    """Write one image list to ``layout_dir/lists/<name>.json``; its path and SHA-256."""
    path = Path(layout_dir) / "lists" / f"{name}.json"
    body = _atomic_json(
        path,
        {
            "schemaVersion": IMAGES_SCHEMA_VERSION,
            "images": sorted(records, key=lambda r: r["key"]),
        },
    )
    return path, hashlib.sha256(body).hexdigest()


# --------------------------------------------------------------------------- #
# Upload
# --------------------------------------------------------------------------- #


@dataclass
class UploadResult:
    manifest_key: str
    manifest_sha256: str
    blobs_total: int = 0
    blobs_uploaded: int = 0
    bytes_uploaded: int = 0
    manifest_uploaded: bool = False
    uploaded_keys: list = field(default_factory=list)


def manifest_key(layout_prefix: str, sha256_hex: str) -> str:
    """``<layout prefix>/manifests/sha256-<hex>.json``: what ``ManifestKey`` names."""
    if not re.fullmatch(r"[0-9a-f]{64}", sha256_hex or ""):
        raise ImageBuildError(f"{sha256_hex!r} is not a SHA-256")
    return f"{layout_prefix.strip('/')}/manifests/sha256-{sha256_hex}.json"


def layout_blobs(layout_dir: Path, records: Iterable[dict]) -> dict:
    """``{digest: size}`` of every blob the records' images need, read from the manifests."""
    store = Store(Path(layout_dir) / "oci")
    blobs: dict = {}

    def size_of(digest: str, what: str) -> int:
        path = store.blob_path(digest)
        if not path.is_file():
            raise ImageBuildError(f"{what} {digest} is missing from {store.root}")
        return path.stat().st_size

    for record in records:
        digest = record["digest"]
        blobs[digest] = size_of(digest, f"the manifest of image {record['key']}")
        for blob in store.manifest(digest).blobs()[1:]:
            blobs[blob] = size_of(blob, f"a blob of image {record['key']}")
    return blobs


def _head(s3: Any, bucket: str, key: str) -> dict | None:
    from botocore.exceptions import ClientError

    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def layout_transfer_config() -> Any:
    from boto3.s3.transfer import TransferConfig

    return TransferConfig(
        multipart_threshold=64 * 1024 * 1024,
        multipart_chunksize=64 * 1024 * 1024,
        max_concurrency=4,
    )


def upload_layout(
    s3: Any,
    bucket: str,
    layout_prefix: str,
    layout_dir: Path,
    records: Sequence[dict],
    list_path: Path,
    list_sha256: str,
    *,
    workers: int = UPLOAD_WORKERS,
    transfer_config: Any = None,
    log: Callable[[str], None] = lambda _message: None,
) -> UploadResult:
    """Upload the blobs the records need, then the image list under its content name."""
    layout_prefix = layout_prefix.strip("/")
    body = Path(list_path).read_bytes()
    if hashlib.sha256(body).hexdigest() != list_sha256:
        raise ImageBuildError(f"{list_path} does not hash to {list_sha256}")
    for record in records:
        if not _DIGEST.match(str(record.get("digest", ""))):
            raise ImageBuildError(f"image {record.get('key')} has no sha256 digest")
    blobs = layout_blobs(layout_dir, records)
    store = Store(Path(layout_dir) / "oci")
    result = UploadResult(
        manifest_key=manifest_key(layout_prefix, list_sha256),
        manifest_sha256=list_sha256,
        blobs_total=len(blobs),
    )
    config = transfer_config if transfer_config is not None else layout_transfer_config()

    def upload(item: tuple[str, int]) -> tuple[str, int] | None:
        digest, size = item
        key = f"{layout_prefix}/blobs/sha256/{digest.split(':', 1)[-1]}"
        head = _head(s3, bucket, key)
        if head is not None and int(head.get("ContentLength", -1)) == size:
            return None
        s3.upload_file(
            str(store.blob_path(digest)),
            bucket,
            key,
            ExtraArgs={"ContentType": "application/octet-stream"},
            Config=config,
        )
        return key, size

    ordered = sorted(blobs.items(), key=lambda item: (-item[1], item[0]))
    with concurrent.futures.ThreadPoolExecutor(max(1, workers)) as pool:
        for done in pool.map(upload, ordered):
            if done is None:
                continue
            key, size = done
            result.blobs_uploaded += 1
            result.bytes_uploaded += size
            result.uploaded_keys.append(key)
            log(f"  uploaded {key} ({size / 1e6:.1f} MB)")

    # The list last: every blob it names is in place before a reader can see it.
    head = _head(s3, bucket, result.manifest_key)
    if (head or {}).get("Metadata", {}).get("sha256") != list_sha256:
        s3.put_object(
            Bucket=bucket,
            Key=result.manifest_key,
            Body=body,
            ContentType="application/json",
            Metadata={"sha256": list_sha256},
        )
        result.manifest_uploaded = True
        result.uploaded_keys.append(result.manifest_key)
    return result


# --------------------------------------------------------------------------- #
# Stamping and the token gate
# --------------------------------------------------------------------------- #


def stamp_image_digests(text: str, digests: dict, where: str = "template") -> tuple[str, set]:
    """``text`` with every ``<IMAGE_DIGEST:key>`` replaced, and the keys it used."""
    used: set = set()
    missing: set = set()

    def replace(match: re.Match[str]) -> str:
        key = match.group("key")
        digest = digests.get(key)
        if digest is None:
            missing.add(key)
            return match.group(0)
        if not _DIGEST.match(str(digest)):
            raise ImageBuildError(f"image {key} has no sha256 digest: {digest!r}")
        used.add(key)
        return digest

    stamped = DIGEST_TOKEN.sub(replace, text)
    if missing:
        raise ImageBuildError(
            f"{where} names images this publish did not build: {', '.join(sorted(missing))}"
        )
    return stamped, used


def unresolved_tokens(text: str) -> list:
    """Every distinct publish token still in ``text``, sorted."""
    return sorted(set(UNRESOLVED_TOKEN.findall(text)))


def refuse_unresolved_tokens(text: str, where: str) -> None:
    found = unresolved_tokens(text)
    if found:
        shown = ", ".join(found[:10])
        more = f" and {len(found) - 10} more" if len(found) > 10 else ""
        raise UnresolvedTokenError(
            f"{where} still holds publish tokens, so it is not uploaded: {shown}{more}"
        )


__all__ = [
    "DIGEST_TOKEN",
    "PUBLISH_BUILDER",
    "ImageBuildError",
    "ImageSpec",
    "Manifest",
    "Store",
    "UnresolvedTokenError",
    "UploadResult",
    "base_image_digests",
    "build_images",
    "buildx_command",
    "cache_key",
    "check_buildx",
    "ensure_builder",
    "manifest_key",
    "parse_base_images",
    "refuse_unresolved_tokens",
    "resolve_base_image",
    "stamp_image_digests",
    "unresolved_tokens",
    "upload_layout",
    "write_context_tarball",
    "write_image_list",
]
