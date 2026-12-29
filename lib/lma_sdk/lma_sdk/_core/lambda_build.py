# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Build the AI stack's Python Lambda functions at publish time.

Every Python function the AI stack and its nested stacks package from a local
directory is built here, by ``lma publish``, in one of two forms:

Container image (``PackageType: Image``)
    The function's resource carries ``Metadata.LmaImage`` with its ``Source``
    directory and the ``Layers`` (directories under ``source/lambda_layers``) it
    uses, and names its image as ``<repository>@<IMAGE_DIGEST:<key>>``, where the key
    is ``<source directory name>.<architecture>``. The image is the AWS Lambda
    Python 3.12 base image for the function's architecture, then each layer's tree
    in ``/opt/python`` (where a Lambda layer's ``python/`` directory is mounted, so
    the import order is the one the layers had), then the function's tree in
    ``/var/task``. Functions of the same source and architecture share one image and
    differ only in ``ImageConfig.Command``.

Zip (``CodeUri`` a local directory)
    Built the same way into one directory, the layers' trees first and the
    function's over them, and zipped deterministically. ``Metadata.LmaZip.Layers``
    names the layers it bundles. The publish uploads the zip under a name that is a
    hash of its bytes and writes its ``s3://`` location into ``CodeUri``.

A tree is the source directory without its tests, with the packages of its
``requirements.txt`` installed beside it for the function's architecture (wheels
only, resolved by pip's cross-platform options, so nothing runs under emulation),
and an unchecked-hash ``.pyc`` for every ``.py`` (``lambda_tree.py``: ``py_compile``
one file after another in sorted order, because ``compileall -j`` does not give the
same bytes twice). The bytecode is what keeps a container image from being a
cold-start regression: measured on the call event processor, it halves the init
(1.7 s to 0.85 s at p50). A layer's stage is the same instructions on the same
files in every image of an architecture that uses it, so it gives the same tree,
and the image layer copied from it is the same blob in all of them: stored and
uploaded once (``images.build_images`` merges every image into one OCI layout).

Zip or layer of a plain CloudFormation template (``discover_template_zips``)
    The meeting assistant setup stack's functions (``Code`` a local directory) and
    layers (``Content`` a local directory) are built the same way, one zip per
    directory: a function's tree compiled for ``/var/task``, a layer's for
    ``/opt/python`` and placed under ``python/``. A layer directory holds only its
    ``requirements.txt``, or is the source of the layer's modules.

Each image and each zip is one ``docker buildx`` build of a context of its own, on
the local ``lma-publish`` builder or, where Docker cannot be used, on the remote
image builder in AWS CodeBuild; each is cached by a hash of what it is built from
and of its base image's current digest (``images.cache_key``).
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from lma_sdk._core import images as image_build
from lma_sdk._core.sources import spec as sources_spec

#: The Python runtime every function runs.
PYTHON_VERSION = "3.12"
#: The AWS Lambda base image: the build stage runs it on the build host's own
#: platform, and every image starts from it for the function's architecture.
BASE_IMAGE = "public.ecr.aws/lambda/python:3.12"
PLATFORMS = {"arm64": "linux/arm64", "x86_64": "linux/amd64"}
#: Wheel platforms pip may install for each architecture, newest first. The Lambda
#: python3.12 runtime is Amazon Linux 2023 (glibc 2.34).
PIP_PLATFORMS = {
    arch: " ".join(
        f"{tag}_{machine}" for tag in ("manylinux_2_34", "manylinux_2_28", "manylinux2014")
    )
    for arch, machine in (("arm64", "aarch64"), ("x86_64", "x86_64"))
}
LAYER_ROOT = "/opt/python"
TASK_ROOT = "/var/task"
#: Bumped when the generated Dockerfiles or the zip format change what is built.
RECIPE_VERSION = "3"
#: LMA's own licence notices, from the repository root, which every image carries
#: in ``NOTICES_ROOT`` (the base image keeps its own /THIRD-PARTY-LICENSES.txt).
NOTICE_FILES = ("THIRD-PARTY-LICENSES.txt", "NOTICE", "LICENSE")
NOTICES_ROOT = "/usr/share/doc/lma"
#: The group of third-party-sources.json whose SOURCES.txt every image carries too.
SOURCES_GROUP = "lambda"
#: The AI stack's templates whose functions are built here.
AI_STACK_TEMPLATES = (
    "lma-ai-stack.yaml",
    "lma-ai-lambda-resolvers.yaml",
    "lma-ai-meeting-events.yaml",
    "lma-ai-aws-context.yaml",
    "lma-ai-realtime.yaml",
    "lma-ai-api.yaml",
)
LAYERS_DIR = Path("source", "lambda_layers")
#: Concurrent image builds. Each build runs on the one buildx builder.
BUILD_WORKERS = 4
#: Concurrent builds on the remote image builder, one CodeBuild build each.
REMOTE_BUILD_WORKERS = 8
_KEY = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
#: A fixed timestamp for every zip entry (the zip format's earliest).
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)

#: One build stage: a source directory of the build context with its requirements
#: installed for the target architecture, then ``lambda_tree.py``, which adds the
#: source without its tests and compiles every module for where it is deployed.
#: Everything here runs on the build host's own platform.
_STAGE = """\
FROM --platform=$BUILDPLATFORM {base} AS {name}
ARG PIP_PLATFORMS
COPY lambda_tree.py /lma_build/lambda_tree.py
COPY {source}/ /src/
RUN set -eu; \\
    mkdir -p /out; \\
    if [ -f /src/requirements.txt ]; then \\
      platforms=""; for p in $PIP_PLATFORMS; do platforms="$platforms --platform $p"; done; \\
      python3 -m pip install --quiet --no-cache-dir --no-compile --disable-pip-version-check \\
        --target /out --implementation cp --python-version {python} --only-binary=:all: \\
        $platforms -r /src/requirements.txt; \\
      rm -rf /out/bin; \\
    fi; \\
    python3 /lma_build/lambda_tree.py /src /out {prefix}
"""
TREE_SCRIPT = Path(__file__).with_name("lambda_tree.py")


class LambdaBuildError(Exception):
    """A function cannot be built as its template declares."""


@dataclass(frozen=True)
class FunctionPackage:
    """One Python function of a template, and how it is packaged."""

    template: str
    logical_id: str
    kind: str  # "image", "zip" or "layer"
    source: Path
    architecture: str
    layers: tuple
    handler: str = ""
    #: Top-level names of ``source`` left out of the build context.
    skip: tuple = ()

    @property
    def image_key(self) -> str:
        return f"{self.source.name}.{self.architecture}"


# --------------------------------------------------------------------------- #
# Reading the templates
# --------------------------------------------------------------------------- #


class _Loader(yaml.SafeLoader):
    """Reads CloudFormation short-form intrinsics as plain values."""


def _intrinsic(loader: yaml.Loader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _intrinsic)


def load_template(path: Path) -> dict:
    return yaml.load(Path(path).read_text(encoding="utf-8"), Loader=_Loader) or {}


def _architecture(properties: dict, where: str) -> str:
    architectures = properties.get("Architectures") or ["x86_64"]
    if not isinstance(architectures, list) or len(architectures) != 1:
        raise LambdaBuildError(f"{where}: Architectures must name one architecture")
    architecture = architectures[0]
    if architecture not in PLATFORMS:
        raise LambdaBuildError(f"{where}: unsupported architecture {architecture!r}")
    return architecture


def _layers(metadata: dict, where: str) -> tuple:
    layers = metadata.get("Layers") or []
    if not isinstance(layers, list) or not all(isinstance(x, str) for x in layers):
        raise LambdaBuildError(f"{where}: Layers must be a list of layer directory names")
    return tuple(layers)


def discover(deployment_dir: Path, names: Iterable[str] = AI_STACK_TEMPLATES) -> list:
    """Every Python function the templates package from a local directory.

    Refuses a function that cannot be built as declared: an image function without
    ``Metadata.LmaImage.Source``, an ``ImageUri`` that does not name the function's
    image key, a function that still names a layer resource, or two functions of
    the same image key that disagree about its layers.
    """
    deployment_dir = Path(deployment_dir)
    found: list = []
    for name in names:
        template = load_template(deployment_dir / name)
        for logical_id, resource in (template.get("Resources") or {}).items():
            if not isinstance(resource, dict):
                continue
            if resource.get("Type") not in ("AWS::Serverless::Function", "AWS::Lambda::Function"):
                continue
            properties = resource.get("Properties") or {}
            metadata = resource.get("Metadata") or {}
            where = f"{name} {logical_id}"
            if properties.get("PackageType") == "Image":
                image = metadata.get("LmaImage")
                if not isinstance(image, dict) or not isinstance(image.get("Source"), str):
                    raise LambdaBuildError(
                        f"{where}: an image function needs Metadata.LmaImage.Source"
                    )
                package = FunctionPackage(
                    template=name,
                    logical_id=logical_id,
                    kind="image",
                    source=(deployment_dir / image["Source"]).resolve(),
                    architecture=_architecture(properties, where),
                    layers=_layers(image, where),
                    handler=_command(properties, where),
                )
                token = f"<IMAGE_DIGEST:{package.image_key}>"
                if token not in str(properties.get("ImageUri", "")):
                    raise LambdaBuildError(f"{where}: ImageUri must name {token}")
            else:
                code = properties.get("CodeUri")
                if not isinstance(code, str) or code.startswith("s3://"):
                    continue
                if properties.get("Runtime", "python3.12") != f"python{PYTHON_VERSION}":
                    raise LambdaBuildError(f"{where}: only python{PYTHON_VERSION} is built")
                package = FunctionPackage(
                    template=name,
                    logical_id=logical_id,
                    kind="zip",
                    source=(deployment_dir / code).resolve(),
                    architecture=_architecture(properties, where),
                    layers=_layers(metadata.get("LmaZip") or {}, where),
                    handler=str(properties.get("Handler", "")),
                )
            if properties.get("Layers"):
                raise LambdaBuildError(
                    f"{where}: Layers is not supported; name the layer directories in "
                    "Metadata.LmaImage.Layers or Metadata.LmaZip.Layers"
                )
            if not package.source.is_dir():
                raise LambdaBuildError(f"{where}: {package.source} is not a directory")
            found.append(package)
    by_key: dict = {}
    for package in found:
        if package.kind != "image":
            continue
        if not _KEY.match(package.image_key):
            raise LambdaBuildError(
                f"{package.logical_id}: {package.image_key!r} is not an image key"
            )
        other = by_key.setdefault(package.image_key, package)
        if other.layers != package.layers or other.source != package.source:
            raise LambdaBuildError(
                f"{other.logical_id} and {package.logical_id} share the image "
                f"{package.image_key} but not its source and layers"
            )
    return found


def _command(properties: dict, where: str) -> str:
    command = (properties.get("ImageConfig") or {}).get("Command")
    if not isinstance(command, list) or len(command) != 1 or not isinstance(command[0], str):
        raise LambdaBuildError(f"{where}: ImageConfig.Command must name the handler")
    return command[0]


# --------------------------------------------------------------------------- #
# Dockerfiles and build specs
# --------------------------------------------------------------------------- #


def _stage(name: str, source: str, prefix: str) -> str:
    return _STAGE.format(
        base=BASE_IMAGE, name=name, source=source, python=PYTHON_VERSION, prefix=prefix
    )


def image_dockerfile(layers: Iterable[str]) -> str:
    """An image: the base image, LMA's licence notices in ``/usr/share/doc/lma``, the
    layers' trees in ``/opt/python``, the function's tree in ``/var/task``. The final
    stage only copies, so it runs nothing."""
    layers = list(layers)
    parts = [
        f"# Generated by lma publish (lma_sdk/_core/lambda_build.py), recipe {RECIPE_VERSION}."
    ]
    parts += [_stage(f"layer_{name}", f"layers/{name}", LAYER_ROOT) for name in layers]
    parts.append(_stage("function", "function", TASK_ROOT))
    parts.append(f"FROM {BASE_IMAGE}")
    parts.append(f"COPY notices/ {NOTICES_ROOT}/")
    parts += [f"COPY --from=layer_{name} /out/ {LAYER_ROOT}/" for name in layers]
    parts.append(f"COPY --from=function /out/ {TASK_ROOT}/")
    return "\n".join(p.rstrip("\n") for p in parts) + "\n"


def zip_dockerfile(layers: Iterable[str]) -> str:
    """A zip's contents as an image of its own (``FROM scratch``): the layers' trees
    and then the function's, all compiled for ``/var/task``. Only its layers are used."""
    layers = list(layers)
    parts = [
        f"# Generated by lma publish (lma_sdk/_core/lambda_build.py), recipe {RECIPE_VERSION}."
        " A zip's files."
    ]
    parts += [_stage(f"layer_{name}", f"layers/{name}", TASK_ROOT) for name in layers]
    parts.append(_stage("function", "function", TASK_ROOT))
    parts.append("FROM scratch")
    parts += [f"COPY --from=layer_{name} /out/ /" for name in layers]
    parts.append("COPY --from=function /out/ /")
    return "\n".join(p.rstrip("\n") for p in parts) + "\n"


def layer_dockerfile() -> str:
    """A Lambda layer's files as an image of their own (``FROM scratch``): the tree
    compiled for ``/opt/python``, where Lambda mounts a layer's ``python/`` directory."""
    parts = [
        f"# Generated by lma publish (lma_sdk/_core/lambda_build.py), recipe {RECIPE_VERSION}."
        " A layer's files.",
        _stage("function", "function", LAYER_ROOT),
        "FROM scratch",
        "COPY --from=function /out/ /python/",
    ]
    return "\n".join(p.rstrip("\n") for p in parts) + "\n"


#: What an earlier publish left in a layer directory that holds only its
#: requirements: pip's output and the zips it made. Never part of a build.
_LAYER_LEFTOVERS = ("python", "boto3_lambda_layer.zip", "strands_layer.zip")


def discover_template_zips(template_path: Path, label: str) -> dict:
    """The Python functions and layers a plain CloudFormation template packages
    from a local directory, by logical id, one package per directory.

    A function (``AWS::Lambda::Function`` whose ``Code`` is a local directory, on
    the python3.12 runtime) is built as a zip of its tree for ``/var/task``; a layer
    (``AWS::Lambda::LayerVersion`` whose ``Content`` is a local directory) as a zip of
    its tree for ``/opt/python``, under ``python/``. Resources that name the same
    directory share the package. A layer is built for ``arm64`` only when that is
    the one architecture it declares, else for ``x86_64``; its ``CompatibleRuntimes``
    must include python3.12. ``label`` names the template in the packages and in the
    keys ``Builder.build`` returns the zips under (``<label>:<directory>``).
    """
    template_path = Path(template_path)
    base = template_path.parent
    template = load_template(template_path)
    by_directory: dict = {}
    found: dict = {}
    for logical_id, resource in (template.get("Resources") or {}).items():
        if not isinstance(resource, dict):
            continue
        rtype = resource.get("Type")
        properties = resource.get("Properties") or {}
        where = f"{template_path.name} {logical_id}"
        if rtype == "AWS::Lambda::Function":
            local, kind = properties.get("Code"), "zip"
            if not isinstance(local, str):
                continue
            if properties.get("Runtime") != f"python{PYTHON_VERSION}":
                raise LambdaBuildError(f"{where}: only python{PYTHON_VERSION} is built")
            architecture = _architecture(properties, where)
        elif rtype == "AWS::Lambda::LayerVersion":
            local, kind = properties.get("Content"), "layer"
            if not isinstance(local, str):
                continue
            if f"python{PYTHON_VERSION}" not in (properties.get("CompatibleRuntimes") or []):
                raise LambdaBuildError(
                    f"{where}: CompatibleRuntimes must include python{PYTHON_VERSION}"
                )
            declared = properties.get("CompatibleArchitectures") or []
            architecture = "arm64" if declared == ["arm64"] else "x86_64"
        else:
            continue
        source = (base / local).resolve()
        if not source.is_dir():
            raise LambdaBuildError(f"{where}: {source} is not a directory")
        key = (source, kind, architecture)
        if key not in by_directory:
            # A layer directory that holds nothing but its requirements (and what
            # an earlier publish's pip left there); one that holds its modules is
            # copied whole.
            entries = {
                p.name
                for p in source.iterdir()
                if not p.name.startswith(".") and p.name not in image_build.CACHE_SKIP_DIRS
            }
            only_requirements = kind == "layer" and entries <= {"requirements.txt", *_LAYER_LEFTOVERS}
            by_directory[key] = FunctionPackage(
                template=label,
                logical_id=source.name,
                kind=kind,
                source=source,
                architecture=architecture,
                layers=(),
                # Only its requirements file goes into the build.
                skip=(
                    tuple(sorted(p.name for p in source.iterdir() if p.name != "requirements.txt"))
                    if only_requirements
                    else ()
                ),
            )
        found[logical_id] = by_directory[key]
    names = [p.logical_id for p in by_directory.values()]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise LambdaBuildError(
            f"{template_path.name}: two packages are built from directories named "
            f"{', '.join(duplicates)}"
        )
    return found


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")
    return path


def _copy_tree(source: Path, target: Path, skip: Iterable[str] = ()) -> None:
    """``source`` into ``target`` (replacing it), without caches, symlinks or the
    top-level names in ``skip``."""
    skip = set(skip)
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    for root, dirs, names in os.walk(source):
        top = Path(root) == Path(source)
        dirs[:] = sorted(
            d for d in dirs if d not in image_build.CACHE_SKIP_DIRS and not (top and d in skip)
        )
        here = target / Path(root).relative_to(source)
        here.mkdir(parents=True, exist_ok=True)
        for name in sorted(names):
            path = Path(root) / name
            if path.is_symlink() or not path.is_file() or (top and name in skip):
                continue
            shutil.copy2(path, here / name)


def _copy_licence_files(spec: Any, project_dir: Path, notices: Path) -> None:
    """The licence files third-party-sources.json has the Lambda images carry for the
    components of AWS's base image that ship without one (``licenceFiles`` with a
    ``copy``), into ``notices`` (``NOTICES_ROOT`` in the image), each checked against
    its pinned SHA-256. The publish's source check then requires them in every image."""
    root = NOTICES_ROOT.strip("/") + "/"
    for package in spec.for_group(SOURCES_GROUP):
        for item in package.licence_files:
            if not item.copy:
                continue
            if not item.path.startswith(root):
                raise LambdaBuildError(f"{package.name}: a licence file LMA copies goes in {NOTICES_ROOT}")
            source = Path(project_dir) / item.copy
            data = source.read_bytes() if source.is_file() else None
            if data is None or hashlib.sha256(data).hexdigest() != item.sha256:
                raise LambdaBuildError(
                    f"{package.name} {package.version}: {item.copy} is missing or does not have the "
                    f"SHA-256 {sources_spec.SPEC_FILE} pins"
                )
            target = notices / item.path[len(root) :]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)


@dataclass
class BuildResult:
    #: Image key to its record, as ``images.build_images`` returns them.
    images: dict
    #: Logical id (``<template>:<id>``) to the zip file built for it.
    zips: dict


class Builder:
    """Builds the functions ``discover`` found, under ``work_dir``.

    Each image or zip is one ``docker buildx`` build of a build context of its own,
    ``work_dir/contexts/<key>/``: the function's source in ``function/``, each layer's
    source in ``layers/<name>/`` and ``lambda_tree.py``. So the build needs nothing
    but its context, and runs the same way on the local Docker and on the remote
    image builder (``tar_builder``). A layer's stage is the same instructions on the
    same files in every image that uses it, so it gives the same tree and the image
    layer copied from it is the same blob.
    """

    def __init__(
        self,
        stack_dir: Path,
        work_dir: Path,
        *,
        no_cache: bool = False,
        runner: image_build.Runner | None = None,
        log: Callable[[str], None] = print,
        workers: int = BUILD_WORKERS,
        tar_builder: Any = None,
        resolver: Any = None,
        stack_name: str = "lma-ai-stack",
    ):
        self.stack_name = stack_name
        self.stack_dir = Path(stack_dir)
        self.work_dir = Path(work_dir)
        self.no_cache = no_cache
        self.runner = runner
        self.log = log
        self.workers = workers
        self.tar_builder = tar_builder
        self.resolver = resolver

    def _layer_source(self, name: str) -> Path:
        source = (self.stack_dir / LAYERS_DIR / name).resolve()
        if not source.is_dir():
            raise LambdaBuildError(f"layer {name!r}: {source} is not a directory")
        return source

    def _spec(self, key: str, package: FunctionPackage, dockerfile: str) -> image_build.ImageSpec:
        context = self.work_dir / "contexts" / key
        _copy_tree(package.source, context / "function", package.skip)
        for name in package.layers:
            _copy_tree(self._layer_source(name), context / "layers" / name)
        shutil.copyfile(TREE_SCRIPT, context / TREE_SCRIPT.name)
        if package.kind == "image":
            notices = context / "notices"
            notices.mkdir(parents=True, exist_ok=True)
            for name in NOTICE_FILES:
                source = self.stack_dir.parent / name
                if not source.is_file():
                    raise LambdaBuildError(
                        f"{source} is missing; every image carries the checkout's {name}"
                    )
                shutil.copyfile(source, notices / name)
            # Where the release publishes the source of the third-party components in
            # the base image and the functions (lma_sdk/_core/sources).
            try:
                spec = sources_spec.load_spec(self.stack_dir.parent)
                (notices / sources_spec.NOTICE_NAME).write_text(
                    sources_spec.render_notice(spec, SOURCES_GROUP), encoding="utf-8"
                )
            except (sources_spec.SourcesError, KeyError) as error:
                raise LambdaBuildError(f"the Lambda images' {sources_spec.NOTICE_NAME}: {error}") from error
            _copy_licence_files(spec, self.stack_dir.parent, notices)
        return image_build.ImageSpec(
            key=key,
            context=context,
            platform=PLATFORMS[package.architecture],
            dockerfile=_write(self.work_dir / "dockerfiles" / f"{key}.Dockerfile", dockerfile),
            build_args={"PIP_PLATFORMS": PIP_PLATFORMS[package.architecture]},
            stacks=(self.stack_name,),
        )

    @staticmethod
    def zip_key(package: FunctionPackage) -> str:
        return f"zip.{Path(package.template).stem}.{package.logical_id}"

    def specs(self, packages: Iterable[FunctionPackage]) -> list:
        specs: dict = {}
        for package in packages:
            if package.kind == "image":
                if package.image_key not in specs:
                    specs[package.image_key] = self._spec(
                        package.image_key, package, image_dockerfile(package.layers)
                    )
            else:
                key = self.zip_key(package)
                dockerfile = (
                    layer_dockerfile() if package.kind == "layer" else zip_dockerfile(package.layers)
                )
                specs[key] = self._spec(key, package, dockerfile)
        return list(specs.values())

    def build(self, packages: list, layout_dir: Path) -> BuildResult:
        specs = self.specs(packages)
        records = image_build.build_images(
            specs,
            layout_dir,
            no_cache=self.no_cache,
            runner=self.runner,
            log=self.log,
            tar_builder=self.tar_builder,
            resolver=self.resolver,
            workers=self.workers,
        )
        store = image_build.Store(Path(layout_dir) / "oci")
        images = {p.image_key: records[p.image_key] for p in packages if p.kind == "image"}
        zips = {}
        for package in packages:
            if package.kind not in ("zip", "layer"):
                continue
            record = records[self.zip_key(package)]
            zips[f"{package.template}:{package.logical_id}"] = self.zip(
                package.source.name, store, record["digest"]
            )
        return BuildResult(images=images, zips=zips)

    def zip(self, name: str, store: image_build.Store, digest: str) -> Path:
        """The zip of an image's layers, unpacked in order: ``zips/<name>-<hash>.zip``."""
        with tempfile.TemporaryDirectory(dir=self.work_dir) as scratch:
            root = Path(scratch) / "tree"
            root.mkdir()
            for layer, _size in store.manifest(digest).layers:
                with tarfile.open(store.blob_path(layer), "r:*") as archive:
                    _extract(archive, root)
            body = zip_trees([root])
        sha = hashlib.sha256(body).hexdigest()
        path = self.work_dir / "zips" / f"{name}-{sha[:16]}.zip"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file():
            tmp = path.with_name(f".{path.name}.tmp")
            tmp.write_bytes(body)
            os.replace(tmp, path)
        return path


def _extract(archive: tarfile.TarFile, root: Path) -> None:
    """Unpack an image layer's regular files and directories under ``root``."""
    for member in archive.getmembers():
        name = member.name.removeprefix("./").lstrip("/")
        if not name or name.startswith("/") or ".." in Path(name).parts:
            continue
        if Path(name).name.startswith(".wh."):
            raise LambdaBuildError(f"a zip's layers delete files ({name}), which they never should")
        target = root / name
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            assert source is not None
            target.write_bytes(source.read())
            os.chmod(target, 0o755 if member.mode & stat.S_IXUSR else 0o644)


def zip_trees(trees: Iterable[Path]) -> bytes:
    """The trees as one zip, a later tree's file replacing an earlier one's.

    Entries are sorted and carry a fixed time and their permission bits, so the same
    trees give the same bytes.
    """
    files: dict = {}
    for tree in trees:
        tree = Path(tree)
        for root, dirs, names in os.walk(tree):
            dirs.sort()
            for file_name in names:
                path = Path(root) / file_name
                files[path.relative_to(tree).as_posix()] = path
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(files):
            path = files[name]
            mode = path.stat().st_mode
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            executable = mode & stat.S_IXUSR
            info.external_attr = ((0o100755 if executable else 0o100644) & 0xFFFF) << 16
            archive.writestr(info, path.read_bytes())
    return buffer.getvalue()


__all__ = [
    "AI_STACK_TEMPLATES",
    "BuildResult",
    "Builder",
    "FunctionPackage",
    "LambdaBuildError",
    "discover",
    "discover_template_zips",
    "image_dockerfile",
    "layer_dockerfile",
    "zip_dockerfile",
    "zip_trees",
]
