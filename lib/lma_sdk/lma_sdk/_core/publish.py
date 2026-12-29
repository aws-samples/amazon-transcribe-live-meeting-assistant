# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Core publish operations — build and upload LMA artifacts to S3.

This is a Python port of the original publish.sh bash script, providing
programmatic access to the full LMA publish workflow with Rich progress
reporting, change detection, and per-stack control.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import boto3
import botocore.exceptions

from lma_sdk._core import image_scan, lambda_build, remote_image_builder
from lma_sdk._core import images as image_build
from lma_sdk._core.govcloud import publish as govcloud_publish
from lma_sdk._core.govcloud import rules as govcloud_rules
from lma_sdk._core.image_bootstrap import components as image_components
from lma_sdk._core.image_bootstrap import inline as image_bootstrap_inline
from lma_sdk._core.sources import collect as sources_collect
from lma_sdk._core.sources import detect as sources_detect
from lma_sdk._core.sources import spec as sources_spec
from lma_sdk.exceptions import LMAPublishError, LMAValidationError
from lma_sdk.models.publish import (
    PublishConfig,
    PublishResult,
    StackDefinition,
    StackPackageType,
    StackPublishResult,
)

if TYPE_CHECKING:
    from lma_sdk.client import LMAClient

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# Stack definitions — describes how each LMA sub-stack is packaged
# ──────────────────────────────────────────────────────────────

STACK_DEFINITIONS: list[StackDefinition] = [
    StackDefinition(
        name="lma-browser-extension-stack",
        package_type=StackPackageType.ZIP_WITH_TOKEN_REPLACE,
        template_file="template.yaml",
        supports_change_detection=True,
    ),
    StackDefinition(
        name="lma-virtual-participant-stack",
        package_type=StackPackageType.ZIP_AND_UPLOAD,
        template_file="template.yaml",
        supports_change_detection=False,  # Always publish (fast)
    ),
    StackDefinition(
        name="lma-desktop-capture-app-stack",
        package_type=StackPackageType.ZIP_APP_SRC_WITH_TOKEN_REPLACE,
        template_file="template.yaml",
        # The downloadable app sources live under the stack's own source/
        # subdir (source/macos/ and source/windows/); zip that tree (not the
        # stack root, so the CloudFormation template itself is excluded from
        # the download). CodeBuild packages each platform subdir into its own
        # per-platform download zip.
        source_dir="source",
        supports_change_detection=False,  # Always publish (fast, small)
    ),
    StackDefinition(
        name="lma-asr-microvm-stack",
        package_type=StackPackageType.ASR_MICROVM,
        template_file="template.yaml",
        source_dir="source",
        supports_change_detection=False,  # Always publish (fast, small)
    ),
    StackDefinition(
        name="lma-vpc-stack",
        package_type=StackPackageType.CFN_PACKAGE,
        template_file="template.yaml",
        supports_change_detection=False,
    ),
    StackDefinition(
        name="lma-cognito-stack",
        package_type=StackPackageType.CFN_PACKAGE,
        template_file="lma-cognito-stack.yaml",
        deployment_subdir="deployment",
        supports_change_detection=False,
    ),
    StackDefinition(
        name="lma-meetingassist-setup-stack",
        package_type=StackPackageType.LAMBDA_ZIPS,
        template_file="template.yaml",
        # Always published: its zips and layers are cached by what they are built
        # from (including the AI stack's configuration accessor, which is its
        # ConfigurationLayer, and lambda_tree.py), which a hash of this directory
        # alone would not see.
        supports_change_detection=False,
    ),
    StackDefinition(
        name="lma-bedrockkb-stack",
        package_type=StackPackageType.DELEGATE_SCRIPT,
        delegate_script="publish.sh",
        supports_change_detection=True,
    ),
    StackDefinition(
        name="lma-websocket-transcriber-stack",
        package_type=StackPackageType.CONTAINER_IMAGE,
        template_file="lma-websocket-transcriber.yaml",
        deployment_subdir="deployment",
        # Always published: the image build is cached by its sources, and the
        # template also carries the image bootstrap's code from lib/lma_sdk.
        supports_change_detection=False,
    ),
    StackDefinition(
        name="lma-ai-stack",
        package_type=StackPackageType.AI_STACK,
        template_file="lma-ai-stack.yaml",
        deployment_subdir="deployment",
        # Always published: the function builds are cached by their sources, and
        # the templates also carry the image bootstrap's code from lib/lma_sdk.
        supports_change_detection=False,
    ),
    StackDefinition(
        name="lma-llm-template-setup-stack",
        package_type=StackPackageType.HASH_AND_PACKAGE,
        template_file="llm-template-setup.yaml",
        deployment_subdir="deployment",
        hash_source_dir="../source",
        hash_template_field="source_hash",
        supports_change_detection=True,
    ),
    StackDefinition(
        name="lma-chat-button-config-stack",
        package_type=StackPackageType.HASH_AND_PACKAGE,
        template_file="chat-button-config.yaml",
        deployment_subdir="deployment",
        hash_source_dir="../source",
        hash_template_field="source_hash",
        supports_change_detection=True,
    ),
    StackDefinition(
        name="lma-nova-sonic-config-stack",
        package_type=StackPackageType.HASH_AND_PACKAGE,
        template_file="nova-sonic-config.yaml",
        deployment_subdir="deployment",
        hash_source_dir="../source",
        hash_template_field="source_hash",
        s3_template_path="deployment/nova-sonic-config.yaml",
        supports_change_detection=True,
    ),
]

STACK_NAMES = [s.name for s in STACK_DEFINITIONS]

#: The container images the publish builds, by stack: (image key, build context
#: relative to the stack directory, platform). Both run on x86_64 today, as the
#: in-stack builds they replace did (Fargate's default platform, and the VP's
#: t3/c5/m5 hosts). Each stack's ImageBootstrap copies its image into the
#: stack's own repository, and its task definition pins the digest.
CONTAINER_IMAGES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "lma-websocket-transcriber-stack": (("websocket-transcriber", "source/app", "linux/amd64"),),
    "lma-virtual-participant-stack": (("virtual-participant", "backend", "linux/amd64"),),
}
#: Images that get a SOCI index, so that a Fargate task starts before the whole
#: image is pulled (the Virtual Participant's FARGATE launch type).
SOCI_IMAGES = frozenset({"virtual-participant"})
#: Images published without some third-party components, which each stack's
#: ImageBootstrap downloads from their publishers and adds at deployment: the
#: spec file (relative to the stack directory) and the build argument that leaves
#: them out. The spec is stamped into the template as ``<DEPLOY_TIME_COMPONENTS_TOKEN>``.
DEPLOY_TIME_COMPONENTS = {
    "virtual-participant": ("deploy-time-components.json", {"LMA_DEPLOY_TIME_COMPONENTS": "omit"}),
}
DEPLOY_TIME_COMPONENTS_TOKEN = "<DEPLOY_TIME_COMPONENTS_TOKEN>"
#: Set to ``warn`` in the publish's environment to build the Virtual Participant
#: image although Debian's security archive has a newer version of a pinned package.
STALE_DEBIAN_PINS_VARIABLE = "LMA_STALE_DEBIAN_PINS"
#: The local OCI layout and build cache, under the checkout (gitignored).
IMAGE_LAYOUT_DIR = Path(".lma-publish", "images")
#: Where the release's third-party sources are kept once downloaded (by SHA-256).
SOURCES_CACHE_DIR = Path(".lma-publish", "sources")
#: The group of third-party-sources.json each container image is checked against.
#: The Lambda images are checked as the "lambda" group by the AI stack's publish.
SOURCES_IMAGE_GROUPS = {"websocket-transcriber": "websocket-transcriber", "virtual-participant": "virtual-participant"}
SOURCES_LAMBDA_GROUP = "lambda"
#: The Lambda function builds' work directory: layer and zip trees, generated
#: Dockerfiles and the zips (gitignored with the rest of .lma-publish/).
LAMBDA_WORK_DIR = Path(".lma-publish", "lambda")
#: The AI stack's nested templates, which its publish stamps beside the parent.
AI_NESTED_TEMPLATES = (
    "lma-ai-lambda-images.yaml",
    "lma-ai-lambda-resolvers.yaml",
    "lma-ai-meeting-events.yaml",
    "lma-ai-aws-context.yaml",
    "lma-ai-realtime.yaml",
    "lma-ai-api.yaml",
)


# ──────────────────────────────────────────────────────────────
# Prerequisite checks
# ──────────────────────────────────────────────────────────────

def _check_command(cmd: str, install_hint: str) -> str | None:
    """Check if a command is available. Returns error message or None."""
    if shutil.which(cmd) is None:
        return f"'{cmd}' is not installed. {install_hint}"
    return None


def _check_docker_running() -> str | None:
    """Check docker is installed and running."""
    err = _check_command("docker", "Install: https://docs.docker.com/engine/install/")
    if err:
        return err
    result = subprocess.run(["docker", "ps"], capture_output=True, timeout=10)
    if result.returncode != 0:
        return "Docker is not running. Please start Docker."
    return None


def _check_sam_version(min_version: str = "1.118.0") -> str | None:
    """Check SAM CLI version meets minimum."""
    err = _check_command(
        "sam",
        "Install: https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html",
    )
    if err:
        return err
    result = subprocess.run(["sam", "--version"], capture_output=True, text=True, timeout=10)
    match = re.search(r"(\d+\.\d+\.\d+)", result.stdout)
    if not match:
        return "Could not determine SAM CLI version."
    installed = match.group(1)
    if _compare_versions(installed, min_version) < 0:
        return f"SAM CLI version >= {min_version} required (installed: {installed})."
    return None


def _check_node_version() -> str | None:
    """Check Node.js version is 18, 20, or 22."""
    err = _check_command("node", "Install Node.js 18, 20, or 22.")
    if err:
        return err
    result = subprocess.run(["node", "-v"], capture_output=True, text=True, timeout=10)
    match = re.match(r"v(\d+)\.", result.stdout.strip())
    if not match:
        return "Could not determine Node.js version."
    major = int(match.group(1))
    if major not in (18, 20, 22):
        return f"Node.js 18, 20, or 22 required (installed: v{major})."
    return None


# Chrome accepts a manifest `version` of one to four dot-separated integers,
# each from 0 to 65535 with no leading zeros, and compares versions numerically
# component by component, treating a missing component as 0. LMA's ./VERSION
# follows PEP 440 (`0.4.1.dev1`, `0.4.1rc1`, `0.4.1`), so the extension gets a
# mapped `version` and the full string in `version_name`, which Chrome displays.
#
# The fourth component encodes the release phase, in PEP 440 order:
#
#   X.Y.Z.devN  -> X.Y.Z.N            (N from 0 to 9999)
#   X.Y.ZaN     -> X.Y.Z.(10000 + N)
#   X.Y.ZbN     -> X.Y.Z.(20000 + N)
#   X.Y.ZrcN    -> X.Y.Z.(30000 + N)
#   X.Y.Z       -> X.Y.Z.65535
#
# A release therefore sorts above every dev, alpha, beta and rc build of the
# same X.Y.Z, so Chrome will update a pre-release install to the release; and
# every build of X.Y.Z sorts below any build of a later X.Y.Z. A release cannot
# keep a bare `X.Y.Z`: Chrome reads it as X.Y.Z.0, below X.Y.Z.devN. The
# separator before the phase may be `.`, `-`, `_` or nothing, as PEP 440 allows.
# A plain fourth integer (`X.Y.Z.N`, used by some past dev builds) is treated as
# a dev build number.
CHROME_EXTENSION_RELEASE_BUILD = 65535
CHROME_EXTENSION_PHASE_BASE = {"dev": 0, "a": 10000, "b": 20000, "rc": 30000}
CHROME_EXTENSION_PHASE_SPAN = 10000
_PHASE_ALIASES = {"dev": "dev", "a": "a", "alpha": "a", "b": "b", "beta": "b", "rc": "rc", "c": "rc"}
_LMA_VERSION_RE = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)"
    r"(?:[._-]?(?P<phase>dev|alpha|beta|rc|a|b|c)(?P<phase_n>\d*)|\.(?P<plain_n>\d+))?$",
    re.IGNORECASE,
)


def chrome_extension_version(version: str) -> str:
    """Map an LMA version string to a valid Chrome extension manifest `version`.

    See the comment above for the scheme. Raises LMAPublishError for a version it
    cannot map, so a publish stops instead of shipping an extension Chrome rejects.
    """
    match = _LMA_VERSION_RE.match(version.strip())
    if not match:
        raise LMAPublishError(
            f"Cannot derive a Chrome extension version from '{version}'. Expected X.Y.Z, "
            "optionally followed by devN, aN, bN, rcN or a fourth integer."
        )
    major, minor, patch = (int(match.group(i)) for i in (1, 2, 3))
    if match.group("phase"):
        phase = _PHASE_ALIASES[match.group("phase").lower()]
        number = int(match.group("phase_n") or 0)
    elif match.group("plain_n") is not None:
        phase, number = "dev", int(match.group("plain_n"))
    else:
        phase, number = None, 0

    if phase is None:
        build = CHROME_EXTENSION_RELEASE_BUILD
    else:
        if number >= CHROME_EXTENSION_PHASE_SPAN:
            raise LMAPublishError(
                f"Cannot derive a Chrome extension version from '{version}': the {phase} "
                f"number must be below {CHROME_EXTENSION_PHASE_SPAN}."
            )
        build = CHROME_EXTENSION_PHASE_BASE[phase] + number

    parts = (major, minor, patch, build)
    if any(part > 65535 for part in parts):
        raise LMAPublishError(
            f"Cannot derive a Chrome extension version from '{version}': each component "
            "must be at most 65535."
        )
    return ".".join(str(part) for part in parts)


def _compare_versions(v1: str, v2: str) -> int:
    """Compare two version strings. Returns -1, 0, or 1."""
    parts1 = [int(x) for x in v1.split(".")]
    parts2 = [int(x) for x in v2.split(".")]
    for a, b in zip(parts1, parts2):
        if a < b:
            return -1
        if a > b:
            return 1
    return 0


def check_prerequisites(image_builder: str = "auto") -> list[str]:
    """Check all publish prerequisites. Returns list of error messages (empty = all OK).

    ``image_builder`` is where the container images are built (see
    ``remote_image_builder.resolve_mode``). Under ``remote`` Docker is not needed for
    the images. Under ``auto`` a host with no Docker installed builds them in AWS
    CodeBuild, so Docker with buildx is checked only where Docker is installed.
    Under ``local`` it is required.
    """
    errors = []
    # Docker is needed only for the container images (no publish runs `sam build`:
    # the AI stack's functions are built by lambda_build.py, as images, in Docker
    # or in AWS CodeBuild). SAM_BUILD_IN_CONTAINER is no longer read.
    checks: list[Callable[[], str | None]] = []
    if image_builder == "local" or (image_builder == "auto" and shutil.which("docker")):
        checks += [_check_docker_running, image_build.check_buildx]
    for check in checks + [
        _check_sam_version,
        lambda: _check_command("zip", "Install zip."),
        lambda: _check_command("pip3", "Install pip3."),
        lambda: _check_command("npm", "Install npm."),
        # `cfn package` shells out to the AWS CLI. Checked here so a builder
        # without it is told up front, rather than after several minutes of
        # building, by eight nested stacks failing with "command not found".
        lambda: _check_command(
            "aws",
            "Install: https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html",
        ),
        _check_node_version,
    ]:
        err = check()
        if err:
            errors.append(err)
    return errors


# ──────────────────────────────────────────────────────────────
# Change detection (SHA256-based, same logic as publish.sh)
# ──────────────────────────────────────────────────────────────

def _calculate_dir_hash(directory: str | Path) -> str:
    """Calculate a SHA256 hash of directory contents (excluding node_modules, build)."""
    directory = Path(directory)
    hasher = hashlib.sha256()
    # .pytest_cache and .ruff_cache are here because a hash of a source tree is
    # also what decides whether a deploy-time custom resource re-runs: a local
    # `make test-lambdas` leaving a cache directory inside a hashed tree would
    # otherwise change the digest, and the stack events would show an update
    # nobody made.
    skip_dirs = {
        "node_modules",
        "build",
        "dist",
        ".aws-sam",
        "__pycache__",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
    }

    files = []
    for root, dirs, filenames in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in sorted(filenames):
            if fname == ".checksum":
                continue
            fpath = Path(root) / fname
            files.append(fpath)

    files.sort()
    for fpath in files:
        rel = fpath.relative_to(directory)
        hasher.update(str(rel).encode())
        try:
            hasher.update(fpath.read_bytes())
        except OSError:
            pass

    return hasher.hexdigest()[:16]


# What the ASR MicroVM image build reads from lma-asr-microvm-stack/source/: the
# Dockerfile, the source of each of its COPY instructions, and catalog.json, which
# the AsrImageSource custom resource reads from the same zip to write model.env.
# Only these paths are zipped and hashed into the image source zip's name. That
# name is part of what re-runs AsrImageSource: a change elsewhere in source/ (tests,
# requirements-dev.txt, pyproject.toml, the calibration and smoke scripts)
# publishes the same file name, so within one version it does not re-run it. The
# S3 key also carries the version, so a new version always re-runs it; the image
# itself is rebuilt only when the zip AsrImageSource writes changes (its
# content_fingerprint).
# TestAsrMicrovmPackage checks this tuple against the Dockerfile's COPY sources.
ASR_IMAGE_SOURCE_PATHS: tuple[str, ...] = (
    "Dockerfile",
    "catalog.json",
    "model.env",
    "scripts/fetch_model.py",
    "asr_protocol",
    "asr_server",
    "asr_microvm",
)

# AsrImageSource's own code decides what model.env the image is built with, so it
# is part of the image source key too, and re-runs the resource. Its tests are not.
ASR_IMAGE_RESOLVER_DIR = "lambda_functions/asr_image_source"

_PACKAGE_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "build",
        "dist",
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
    }
)


def _walk_files(root: Path) -> list[Path]:
    """Every file under ``root`` outside the packaging skip directories, sorted."""
    found = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _PACKAGE_SKIP_DIRS]
        found.extend(Path(dirpath) / fname for fname in files)
    return sorted(found)


def _is_test_file(path: Path) -> bool:
    return path.name in {"conftest.py", "pytest.ini"} or (
        path.name.startswith("test_") and path.suffix == ".py"
    )


def _asr_image_source_files(source_dir: Path) -> list[Path]:
    """The files under ``source_dir`` that go into the ASR image source zip."""
    files: list[Path] = []
    for rel in ASR_IMAGE_SOURCE_PATHS:
        path = source_dir / rel
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(_walk_files(path))
        else:
            raise LMAPublishError(f"ASR MicroVM image input not found: {path}")
    return sorted(files)


def _hash_files(hasher: Any, root: Path, files: list[Path]) -> None:
    for fpath in files:
        hasher.update(f"{root.name}/{fpath.relative_to(root).as_posix()}\0".encode())
        hasher.update(fpath.read_bytes())
        hasher.update(b"\0")


def _files_hash(root: Path, files: list[Path]) -> str:
    """Hash of exactly the files a zip is written from, so its name follows its contents."""
    hasher = hashlib.sha256()
    _hash_files(hasher, root, files)
    return hasher.hexdigest()[:16]


def _asr_image_hash(stack_dir: Path, source_dir: Path) -> str:
    """Hash of everything that determines the ASR MicroVM image a deploy builds."""
    resolver_dir = stack_dir / ASR_IMAGE_RESOLVER_DIR
    if not resolver_dir.is_dir():
        raise LMAPublishError(f"ASR Lambda directory not found: {resolver_dir}")
    hasher = hashlib.sha256()
    for root, files in (
        (source_dir, _asr_image_source_files(source_dir)),
        (resolver_dir, [p for p in _walk_files(resolver_dir) if not _is_test_file(p)]),
    ):
        _hash_files(hasher, root, files)
    return hasher.hexdigest()[:16]


def _inject_source_hash(template_path: Path, field: str, content_hash: str) -> None:
    """Set ``field`` to ``content_hash`` in the template file at ``template_path``.

    Called on the packaged copy of a template, never on the tracked source. The
    value is quoted so a digest that happens to look numeric stays a string. A
    template with no such field is an error rather than a silent no-op: without
    the property, a changed source would no longer re-run the seeder.
    """
    pattern = re.compile(rf"^([ \t]*{re.escape(field)}:[ \t]*).*$", re.MULTILINE)
    content = template_path.read_text()
    patched, count = pattern.subn(lambda m: f'{m.group(1)}"{content_hash}"', content)
    if count == 0:
        raise LMAPublishError(f"{template_path.name} has no '{field}:' property to set the source hash on")
    template_path.write_text(patched)


#: Everything whose contents decide what the configuration seeder writes: the
#: shipped baseline content and the handler that reads it, plus the accessor
#: that encodes it. Relative to the project root.
#: The source of the deploy-time function that adds a stack's configuration to the
#: browser extension and desktop app zips, inlined into both templates.
PACKAGE_STAMPER_SOURCE = Path("lib", "lma_sdk", "lma_sdk", "_core", "package_stamper.py")
PACKAGE_STAMPER_TOKEN = "<PACKAGE_STAMPER_CODE_TOKEN>"
#: Any publish token a template can still hold after substitution.
_UNRESOLVED_TOKEN = re.compile(r"<IMAGE_DIGEST:[^>\s]*>|<[A-Z0-9_]*_TOKEN>")


def _with_package_stamper_code(text: str, project_dir: Path) -> str:
    """``text`` with the package stamper's source as the ``ZipFile`` scalar.

    The source is read from the tree being published, not from the installed
    SDK, and written as one JSON string, which is a valid YAML double-quoted
    scalar.
    """
    if PACKAGE_STAMPER_TOKEN not in text:
        return text
    code = (project_dir / PACKAGE_STAMPER_SOURCE).read_text(encoding="utf-8")
    return text.replace(PACKAGE_STAMPER_TOKEN, json.dumps(code, ensure_ascii=True))


def deploy_time_components_scalar(path: Path, image_key: str) -> str:
    """The components spec at ``path`` as the YAML scalar the template carries.

    Checked as the bootstrap will read it, for every architecture it names, so a
    malformed pin stops the publish rather than the deployment. The free-text
    ``description`` is left out of the template.
    """
    try:
        spec = image_components.parse_components(path.read_text(encoding="utf-8"))
        if spec is None or spec.get("image") != image_key:
            raise image_components.ComponentError(f"it does not name the image {image_key}")
        arches = {
            arch
            for item in spec["components"]
            for arch in (item.get("architectures") or {"amd64": None})
        }
        for arch in sorted(arches):
            image_components.resolve_components(spec, arch)
    except (OSError, image_components.ComponentError) as error:
        raise LMAPublishError(f"{path}: {error}") from error
    spec = {k: v for k, v in spec.items() if k != "description"}
    return image_bootstrap_inline.yaml_scalar(json.dumps(spec, sort_keys=True, separators=(",", ":")))


def check_published_without_components(layout_dir: Path, digest: str, spec_path: Path, key: str) -> None:
    """Refuse to publish an image that holds a component the bootstrap adds at deployment.

    Reads every layer of the built image (``image_scan``). A passing scan is recorded
    under ``<layout>/scans/`` by image digest, spec and check version, so an image
    reused from the cache is not read again until the spec or the check changes.
    """
    text = spec_path.read_text(encoding="utf-8")
    marker = layout_dir / "scans" / (
        f"{digest.split(':')[-1]}-{hashlib.sha256(text.encode()).hexdigest()[:16]}"
        f"-v{image_scan.CHECK_VERSION}.json"
    )
    if marker.is_file():
        return
    try:
        # The image store is the layout's oci/ directory (images.build_images).
        result = image_scan.check_image(Path(layout_dir) / "oci", digest, json.loads(text), key=key)
    except (image_scan.ImageScanError, ValueError) as error:
        raise LMAPublishError(str(error)) from error
    logger.info(
        "%s: %d layers, %d entries read; none of the deploy-time components is in the image",
        key,
        result.layers,
        result.entries,
    )
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"layers": result.layers, "entries": result.entries}), encoding="utf-8")


def check_runtime_image(layout_dir: Path, digest: str, key: str) -> None:
    """Refuse to publish an image that holds a package manager (``image_scan``).

    A passing scan is recorded under ``<layout>/scans/`` by image digest and check
    version, like :func:`check_published_without_components`.
    """
    marker = layout_dir / "scans" / f"{digest.split(':')[-1]}-runtime-v{image_scan.CHECK_VERSION}.json"
    if marker.is_file():
        return
    try:
        result = image_scan.check_runtime_image(Path(layout_dir) / "oci", digest, key=key)
    except (image_scan.ImageScanError, ValueError) as error:
        raise LMAPublishError(str(error)) from error
    logger.info("%s: %d layers, %d entries read; the image holds no package manager", key, result.layers, result.entries)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"layers": result.layers, "entries": result.entries}), encoding="utf-8")


def check_shipped_sources(
    project_dir: Path,
    group: str,
    *,
    layout_dir: Path | None = None,
    images: dict | None = None,
    zips: dict | None = None,
    complete: bool = True,
) -> dict:
    """Refuse artifacts that hold a component third-party-sources.json has no source for.

    ``images`` maps image keys to digests in the local OCI layout, ``zips`` names to
    zip paths; their findings (``sources.detect``) are checked against the spec's
    packages for ``group``, and, when ``complete``, every package the spec lists for
    the group must have been found. Returns the findings by artifact.
    """
    try:
        spec = sources_spec.load_spec(project_dir)
        findings: dict = {}
        for key, digest in (images or {}).items():
            findings[key] = sources_detect.scan_image(
                Path(layout_dir) / "oci", digest, spec, Path(layout_dir) / "scans"
            )
        for name, path in (zips or {}).items():
            findings[str(name)] = sources_detect.scan_zip(Path(path), spec)
    except (sources_spec.SourcesError, image_scan.ImageScanError, OSError, ValueError) as error:
        raise LMAPublishError(f"{group}: the third-party source check failed: {error}") from error
    problems = sources_detect.check_group(spec, group, findings, complete and bool(findings))
    if problems:
        raise LMAPublishError(
            f"{group}: {len(problems)} component(s) without a source in the release: " + "; ".join(problems)
        )
    return findings


def _images_read_prefix(prefix_and_version: str) -> str:
    """The prefix whose ``*/images/*`` an image bootstrap may read: the release prefix."""
    return prefix_and_version.rsplit("/", 1)[0] if "/" in prefix_and_version else ""


def _resource_spans(text: str) -> dict:
    """``{logical id: (start, end)}`` of each resource of a template's text."""
    spans: dict = {}
    match = re.search(r"^Resources:[ \t]*$", text, re.M)
    if not match:
        return spans
    end_of_section = re.compile(r"^\S", re.M)
    section_end = end_of_section.search(text, match.end() + 1)
    stop = section_end.start() if section_end else len(text)
    starts = [
        (m.group(1), m.start())
        for m in re.finditer(r"^  ([A-Za-z0-9]+):[ \t]*$", text[:stop], re.M)
        if m.start() > match.start()
    ]
    for index, (logical_id, start) in enumerate(starts):
        end = starts[index + 1][1] if index + 1 < len(starts) else stop
        spans[logical_id] = (start, end)
    return spans


def _with_zip_locations(text: str, template: str, zip_uris: dict) -> str:
    """``text`` with each built zip function's ``CodeUri`` set to its S3 location."""
    replacements = []
    spans = _resource_spans(text)
    for ref, uri in zip_uris.items():
        name, _, logical_id = ref.partition(":")
        if name != template:
            continue
        if logical_id not in spans:
            raise LMAPublishError(f"{template}: no resource {logical_id} to give {uri}")
        start, end = spans[logical_id]
        found = list(re.finditer(r"^      CodeUri: .*$", text[start:end], re.M))
        if len(found) != 1:
            raise LMAPublishError(f"{template} {logical_id}: expected one CodeUri line")
        replacements.append((start + found[0].start(), start + found[0].end(), f"      CodeUri: {uri}"))
    for start, end, line in sorted(replacements, reverse=True):
        text = text[:start] + line + text[end:]
    return text


def _with_local_artifacts(text: str, template: str, paths: dict) -> str:
    """``text`` with each named resource's ``Code`` or ``Content`` set to a local file."""
    replacements = []
    spans = _resource_spans(text)
    for logical_id, path in paths.items():
        if logical_id not in spans:
            raise LMAPublishError(f"{template}: no resource {logical_id} to give {path}")
        start, end = spans[logical_id]
        found = list(re.finditer(r"^(      (?:Code|Content): )\S+[ \t]*$", text[start:end], re.M))
        if len(found) != 1:
            raise LMAPublishError(f"{template} {logical_id}: expected one Code or Content line")
        line = f"{found[0].group(1)}{path}"
        replacements.append((start + found[0].start(), start + found[0].end(), line))
    for start, end, line in sorted(replacements, reverse=True):
        text = text[:start] + line + text[end:]
    return text


def _with_local_nested_templates(text: str) -> str:
    """Point each nested stack of the AI stack at its stamped copy beside it."""
    return re.sub(
        r"^([ \t]+TemplateURL: )\.\./deployment/([A-Za-z0-9._-]+\.yaml)[ \t]*$",
        r"\1./\2",
        text,
        flags=re.M,
    )


def _set_parameter_default(text: str, parameter: str, value: str) -> str:
    """``text`` with the first ``Default:`` after ``  <parameter>:`` set to ``value``."""
    match = re.search(rf"^  {re.escape(parameter)}:[ \t]*$", text, re.M)
    if not match:
        raise LMAPublishError(f"the AI stack template has no parameter {parameter}")
    default = re.compile(r"^([ ]{4,}Default:[ \t]*).*$", re.M).search(text, match.end())
    if not default:
        raise LMAPublishError(f"the AI stack parameter {parameter} has no Default")
    return text[: default.start()] + default.group(1) + value + text[default.end():]


def _with_ai_stack_release_values(
    text: str, *, bucket_basename: str, release_prefix: str, version: str, ui_bundle: str,
    edge_auth_code_hash: str,
) -> str:
    """The values the AI stack's template is released with (bootstrap defaults and so on)."""
    text = _set_parameter_default(text, "BootstrapBucketBaseName", bucket_basename)
    text = _set_parameter_default(text, "BootstrapS3Prefix", release_prefix)
    text = _set_parameter_default(text, "BootstrapVersion", version)
    build_date_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        text.replace("ui-hash.zip", ui_bundle)
        .replace("<BUILD_DATE_TIME>", build_date_time)
        .replace("EDGE_AUTH_CODE_HASH_PLACEHOLDER", edge_auth_code_hash)
    )


def _edge_auth_code_hash(stack_dir: Path) -> str:
    """The Lambda@Edge code's hash, computed as the AI stack's Makefile did.

    ``find source/lambda_functions/edge_auth_deployer -type f -name '*.py' -exec
    sha256sum {} \\; | sort | sha256sum | cut -c1-16``, so an unchanged edge
    function keeps the value an earlier release gave it.
    """
    relative = Path("source", "lambda_functions", "edge_auth_deployer")
    lines = []
    for path in (stack_dir / relative).rglob("*.py"):
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append(f"{digest}  {path.relative_to(stack_dir).as_posix()}\n")
    return hashlib.sha256("".join(sorted(lines)).encode()).hexdigest()[:16]


def _refuse_unresolved_tokens(text: str, where: str) -> None:
    """Refuse a template that still holds a publish token: it would deploy a
    value that names nothing."""
    found = sorted(set(_UNRESOLVED_TOKEN.findall(text)))
    if found:
        raise LMAPublishError(f"{where} still holds publish tokens: {', '.join(found[:10])}")


def _zip_tree(
    root: Path,
    zip_path: Path,
    *,
    skip_dirs: set[str] | frozenset[str] = frozenset(),
    skip_files: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Zip every file under ``root``, rooted at it, in a stable order."""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
            for fname in sorted(files):
                if fname in skip_files:
                    continue
                fpath = Path(current) / fname
                zf.write(fpath, fpath.relative_to(root))


CONFIGURATION_SEED_PATHS = (
    "lma-ai-stack/source/lambda_functions/configuration_seeder",
    "lma-ai-stack/source/lambda_layers/configuration_layer",
)


def calculate_configuration_seed_hash(project_dir: str | Path) -> str:
    """A digest of the shipped configuration content and the code processing it.

    Substituted into ``<CONFIGURATION_SEED_HASH_TOKEN>`` in lma-main.yaml and
    carried through to a property of the seeding custom resource. CloudFormation
    re-invokes a custom resource only when one of its properties changes, so
    without this a release whose prompts or whose encoding changed would never
    reach an existing deployment's table.

    Both the content and the processing code are covered, which is the point:
    hashing the content alone would miss a change to how it is written, and that
    is just as much a reason to re-run the seeder.
    """
    project_dir = Path(project_dir)
    hasher = hashlib.sha256()
    for relative in CONFIGURATION_SEED_PATHS:
        path = project_dir / relative
        # The path is named so a digest covers a known set rather than whatever
        # happens to exist; a missing one is recorded as missing rather than
        # silently skipped, so a move shows up as a changed hash.
        hasher.update(relative.encode())
        hasher.update(
            _calculate_dir_hash(path).encode() if path.is_dir() else b"missing"
        )
    return hasher.hexdigest()[:16]


def _stack_hash(stack_dir: Path, extra_dirs: tuple = ()) -> str:
    """The stack directory's hash, with those of the extra directories it includes."""
    dir_hash = _calculate_dir_hash(stack_dir)
    for extra in extra_dirs:
        dir_hash += " " + _calculate_dir_hash(stack_dir.parent / extra)
    return dir_hash


def _has_changed(
    stack_dir: Path,
    bucket: str,
    prefix_and_version: str,
    region: str,
    extra_dirs: tuple = (),
) -> bool:
    """Check if a stack directory has changed since last publish."""
    checksum_file = stack_dir / ".checksum"
    dir_hash = _stack_hash(stack_dir, extra_dirs)
    combined = f"{bucket} {prefix_and_version} {region} {dir_hash}"
    current_checksum = hashlib.sha256(combined.encode()).hexdigest()

    if checksum_file.exists():
        previous_checksum = checksum_file.read_text().strip()
        if current_checksum == previous_checksum:
            return False

    return True


def _update_checksum(
    stack_dir: Path,
    bucket: str,
    prefix_and_version: str,
    region: str,
    extra_dirs: tuple = (),
) -> None:
    """Save the current checksum for a stack directory."""
    checksum_file = stack_dir / ".checksum"
    dir_hash = _stack_hash(stack_dir, extra_dirs)
    combined = f"{bucket} {prefix_and_version} {region} {dir_hash}"
    current_checksum = hashlib.sha256(combined.encode()).hexdigest()
    checksum_file.write_text(current_checksum + "\n")


# ──────────────────────────────────────────────────────────────
# Git working-tree safety check
# ──────────────────────────────────────────────────────────────
# BUILD_SCRIPT stacks, and the AI stack's web UI bundle, package their source
# with `git ls-files`, which excludes untracked files and produces broken
# bundles. Fail fast if any untracked files exist under such a stack's
# directory (override with allow_untracked=True).

def _list_untracked_files(directory: Path) -> list[str]:
    """Return untracked-but-not-ignored files under ``directory``.

    Uses ``git ls-files --others --exclude-standard`` so the result honours
    .gitignore. Returns an empty list if the directory is not in a git repo
    or if there are no untracked files.
    """
    if not directory.exists() or not directory.is_dir():
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "ls-files", "--others", "--exclude-standard"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as err:
        logger.debug("Could not run 'git ls-files --others' under %s: %s", directory, err)
        return []
    if proc.returncode != 0:
        # Directory is not inside a git repo, or git reported an error.
        logger.debug(
            "git ls-files --others under %s failed (rc=%s): %s",
            directory,
            proc.returncode,
            proc.stderr.strip(),
        )
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


#: The package types whose stacks bundle sources with ``git ls-files``.
_GIT_LS_FILES_PACKAGE_TYPES = (StackPackageType.BUILD_SCRIPT, StackPackageType.AI_STACK)


def _git_untracked_preflight(
    project_dir: Path,
    stacks_to_publish: list[StackDefinition],
    *,
    allow_untracked: bool,
) -> None:
    """Abort the publish if a stack bundled with ``git ls-files`` has untracked files.

    That is a BUILD_SCRIPT stack, and lma-ai-stack (AI_STACK), whose web UI bundle
    the Makefile copies with ``git ls-files``.

    Raises:
        LMAPublishError: when any targeted such stack has untracked files in its
            directory and ``allow_untracked`` is False.
    """
    offenders: list[tuple[str, list[str]]] = []
    for stack_def in stacks_to_publish:
        if stack_def.package_type not in _GIT_LS_FILES_PACKAGE_TYPES:
            continue
        stack_dir = project_dir / stack_def.name
        untracked = _list_untracked_files(stack_dir)
        if untracked:
            offenders.append((stack_def.name, untracked))

    if not offenders:
        return

    # Build a readable, actionable error message.
    lines = [
        "Refusing to publish: the following stack(s) contain untracked files "
        "that would be EXCLUDED from the deployed source bundle (the stack "
        "Makefile uses `git ls-files`):",
        "",
    ]
    total = 0
    display_cap = 25  # avoid walls of text for bigger additions
    for stack_name, files in offenders:
        lines.append(f"  {stack_name}:")
        for rel in files[:display_cap]:
            lines.append(f"    - {rel}")
        if len(files) > display_cap:
            lines.append(f"    … {len(files) - display_cap} more")
        total += len(files)
    lines.extend(
        [
            "",
            f"Resolve by staging the new files before publishing ({total} total), e.g.:",
            "  git add <paths above>",
            "",
            "Then retry the publish/deploy. You do NOT need to commit — a staged",
            "path is enough for `git ls-files` to pick it up.",
            "",
            "To override (NOT recommended, produces an incomplete bundle):",
            "  lma publish --allow-untracked … / lma deploy --from-code --allow-untracked …",
            "  or PublishConfig(allow_untracked=True) programmatically.",
        ]
    )
    message = "\n".join(lines)

    if allow_untracked:
        logger.warning("%s", message)
        return

    raise LMAPublishError(message)


# ──────────────────────────────────────────────────────────────
# Publisher — main publish orchestrator
# ──────────────────────────────────────────────────────────────

def resolve_govcloud(requested: bool, region: str) -> bool:
    """Whether a publish to ``region`` produces the GovCloud templates.

    Always in a GovCloud Region, where the commercial templates cannot deploy;
    elsewhere when asked for (to build and check them from a commercial account).
    A GovCloud Region other than the supported one is refused.
    """
    if region.startswith(govcloud_rules.GOVCLOUD_REGION_PREFIX):
        if region != govcloud_rules.SUPPORTED_REGION:
            raise LMAValidationError(
                f"LMA supports AWS GovCloud (US) in {govcloud_rules.SUPPORTED_REGION} only, not "
                f"{region}: {region} does not offer Amazon Translate, Amazon Comprehend, Amazon "
                "Transcribe language identification and redaction, or Amazon Bedrock AgentCore, "
                "which LMA uses. See docs/govcloud-deployment.md."
            )
        return True
    return bool(requested)


class Publisher:
    """Orchestrates building and publishing LMA artifacts to S3."""

    def __init__(self, client: LMAClient) -> None:
        self._client = client
        # The Region being published to. publish() sets it from
        # PublishConfig.region, so the S3 and CloudFormation clients, the
        # artifact URLs and the packaging subprocesses all use the same Region
        # whatever the client's session, profile or environment default is.
        self._region: str | None = None
        # Whether this publish also produces the GovCloud templates (publish()).
        self._govcloud = False
        self._validating_govcloud = False
        self._govcloud_ui_bundle: str | None = None

    @property
    def _target_region(self) -> str:
        return self._region or self._client.region

    @property
    def _s3(self):
        return self._client.session.client("s3", region_name=self._target_region)

    @property
    def _cfn(self):
        return self._client.session.client("cloudformation", region_name=self._target_region)

    def publish(
        self,
        config: PublishConfig,
        progress_callback: Callable[[str, str], None] | None = None,
    ) -> PublishResult:
        """Execute the full publish workflow.

        Args:
            config: Publish configuration.
            progress_callback: Optional callback(stack_name, message) for progress.

        Returns:
            PublishResult with outcomes for each stack.
        """
        start_time = time.time()

        # Resolve project directory
        project_dir = Path(config.project_dir).resolve()
        if not (project_dir / "lma-main.yaml").exists():
            raise LMAPublishError(
                f"Not an LMA project directory: {project_dir} (lma-main.yaml not found)"
            )

        # Resolve version
        version = config.version
        if not version:
            version_file = project_dir / "VERSION"
            if version_file.exists():
                version = version_file.read_text().strip()
            else:
                raise LMAPublishError("VERSION file not found and no version specified.")

        # Resolve bucket and prefix
        bucket = f"{config.bucket_basename}-{config.region}"
        prefix = config.prefix.rstrip("/")
        prefix_and_version = f"{prefix}/{version}"
        region = config.region
        self._region = region
        self._govcloud = resolve_govcloud(config.govcloud, region)
        self._govcloud_ui_bundle = None

        # Check prerequisites
        if progress_callback:
            progress_callback("prerequisites", "Checking prerequisites...")
        try:
            image_builder_mode = remote_image_builder.resolve_mode(config.image_builder)
        except remote_image_builder.RemoteBuildError as error:
            raise LMAValidationError(str(error)) from error
        self._image_builder_mode = image_builder_mode
        self._tar_builder = None
        self._tar_builder_resolved = False
        errors = list(dict.fromkeys(check_prerequisites(image_builder_mode)))
        if errors:
            raise LMAPublishError(
                "Prerequisites not met:\n" + "\n".join(f"  • {e}" for e in errors)
            )

        # Ensure S3 bucket exists
        if progress_callback:
            progress_callback("s3", f"Ensuring bucket '{bucket}' exists...")
        self._ensure_bucket(bucket, region)

        # Create temp directory
        tmpdir = Path(tempfile.mkdtemp(prefix="lma-publish-"))
        logger.info("Using temp dir: %s", tmpdir)

        # Determine which stacks to publish
        if config.stacks:
            # Validate requested stack names
            valid_names = {s.name for s in STACK_DEFINITIONS}
            invalid = set(config.stacks) - valid_names
            if invalid:
                raise LMAValidationError(
                    f"Unknown stack(s): {', '.join(sorted(invalid))}. "
                    f"Valid stacks: {', '.join(sorted(valid_names))}"
                )
            stacks_to_publish = [s for s in STACK_DEFINITIONS if s.name in config.stacks]
        else:
            stacks_to_publish = STACK_DEFINITIONS

        # See _git_untracked_preflight() — fail fast so untracked files don't
        # get silently excluded from the `git ls-files`-based source bundle.
        if progress_callback:
            progress_callback("git", "Checking for untracked files...")
        _git_untracked_preflight(
            project_dir,
            stacks_to_publish,
            allow_untracked=config.allow_untracked,
        )

        # Track S3 locations for main template substitution
        vp_microvm_src_s3_location = ""
        vp_launcher_s3_key = ""
        artifact_bucket = ""
        browser_ext_package_s3_key = ""
        desktop_macos_package_s3_key = ""
        desktop_windows_package_s3_key = ""
        asr_microvm_src_s3_location = ""
        asr_launcher_s3_key = ""
        asr_image_source_s3_key = ""

        # Publish each stack
        stack_results: list[StackPublishResult] = []
        for stack_def in stacks_to_publish:
            stack_start = time.time()
            stack_dir = project_dir / stack_def.name

            if not stack_dir.exists():
                stack_results.append(StackPublishResult(
                    stack_name=stack_def.name,
                    success=False,
                    message=f"Directory not found: {stack_dir}",
                ))
                continue

            # Change detection
            if (
                stack_def.supports_change_detection
                and not config.force
                and not _has_changed(
                    stack_dir, bucket, prefix_and_version, region, stack_def.extra_hash_dirs
                )
            ):
                # Even when skipped, compute S3 locations needed for main template tokens
                if stack_def.name == "lma-browser-extension-stack":
                    content_hash = _calculate_dir_hash(stack_dir)
                    browser_ext_package_s3_key = (
                        f"{prefix_and_version}/{stack_def.name}/ext-{content_hash}.zip"
                    )

                if progress_callback:
                    progress_callback(stack_def.name, "Skipped (unchanged)")
                stack_results.append(StackPublishResult(
                    stack_name=stack_def.name,
                    success=True,
                    skipped=True,
                    message="Unchanged since last publish",
                ))
                continue

            if progress_callback:
                progress_callback(stack_def.name, "Packaging...")

            try:
                result = self._publish_stack(
                    stack_def=stack_def,
                    project_dir=project_dir,
                    bucket=bucket,
                    bucket_basename=config.bucket_basename,
                    prefix_and_version=prefix_and_version,
                    region=region,
                    version=version,
                    tmpdir=tmpdir,
                    force=config.force,
                )

                # Capture source locations for main template
                if stack_def.name == "lma-virtual-participant-stack" and result.get("vp_microvm_src_s3_location"):
                    vp_microvm_src_s3_location = result["vp_microvm_src_s3_location"]
                if stack_def.name == "lma-virtual-participant-stack" and result.get("vp_launcher_s3_key"):
                    vp_launcher_s3_key = result["vp_launcher_s3_key"]
                    artifact_bucket = result.get("artifact_bucket", "")
                if stack_def.name == "lma-browser-extension-stack" and result.get("browser_ext_package_s3_key"):
                    browser_ext_package_s3_key = result["browser_ext_package_s3_key"]
                    artifact_bucket = artifact_bucket or bucket
                if stack_def.name == "lma-desktop-capture-app-stack" and result.get("desktop_macos_package_s3_key"):
                    desktop_macos_package_s3_key = result["desktop_macos_package_s3_key"]
                    desktop_windows_package_s3_key = result.get("desktop_windows_package_s3_key", "")
                    artifact_bucket = artifact_bucket or bucket
                if stack_def.name == "lma-asr-microvm-stack" and result.get("asr_microvm_src_s3_location"):
                    asr_microvm_src_s3_location = result["asr_microvm_src_s3_location"]
                    asr_launcher_s3_key = result.get("asr_launcher_s3_key", "")
                    asr_image_source_s3_key = result.get("asr_image_source_s3_key", "")
                    artifact_bucket = artifact_bucket or result.get("artifact_bucket", "")

                duration = time.time() - stack_start
                stack_results.append(StackPublishResult(
                    stack_name=stack_def.name,
                    success=True,
                    message=result.get("message", "Published successfully"),
                    s3_template_url=result.get("s3_template_url", ""),
                    duration_seconds=round(duration, 1),
                ))

                # Update checksum on success
                if stack_def.supports_change_detection:
                    _update_checksum(
                        stack_dir, bucket, prefix_and_version, region, stack_def.extra_hash_dirs
                    )

                if progress_callback:
                    progress_callback(stack_def.name, f"Done ({duration:.1f}s)")

            except Exception as e:
                duration = time.time() - stack_start
                logger.error("Failed to publish %s: %s", stack_def.name, e)
                stack_results.append(StackPublishResult(
                    stack_name=stack_def.name,
                    success=False,
                    message=str(e),
                    duration_seconds=round(duration, 1),
                ))
                if progress_callback:
                    progress_callback(stack_def.name, f"FAILED: {e}")

        # The release's third-party sources, before the main template: a publish
        # whose sources are incomplete does not replace lma-main.yaml.
        if progress_callback:
            progress_callback("sources", "Uploading the third-party sources...")
        sources_start = time.time()
        try:
            document = self._publish_release_sources(project_dir, bucket, prefix_and_version, version)
            sources_ok = True
            stack_results.append(StackPublishResult(
                stack_name="sources",
                success=True,
                message=f"{len(document['packages'])} packages in {prefix_and_version}/sources/",
                duration_seconds=round(time.time() - sources_start, 1),
            ))
            if progress_callback:
                progress_callback("sources", f"Done ({time.time() - sources_start:.1f}s)")
        except LMAPublishError as error:
            sources_ok = False
            logger.error("Third-party sources: %s", error)
            stack_results.append(StackPublishResult(
                stack_name="sources", success=False, message=str(error),
                duration_seconds=round(time.time() - sources_start, 1),
            ))
            if progress_callback:
                progress_callback("sources", f"FAILED: {error}")

        # Package main template
        if progress_callback:
            progress_callback("lma-main", "Packaging main template...")

        if sources_ok:
            main_result = self._publish_main_template(
                project_dir=project_dir,
                bucket=bucket,
                prefix=prefix,
                prefix_and_version=prefix_and_version,
                region=region,
                version=version,
                vp_microvm_src_s3_location=vp_microvm_src_s3_location,
                vp_launcher_s3_key=vp_launcher_s3_key,
                artifact_bucket=artifact_bucket,
                browser_ext_package_s3_key=browser_ext_package_s3_key,
                desktop_macos_package_s3_key=desktop_macos_package_s3_key,
                desktop_windows_package_s3_key=desktop_windows_package_s3_key,
                asr_microvm_src_s3_location=asr_microvm_src_s3_location,
                asr_launcher_s3_key=asr_launcher_s3_key,
                asr_image_source_s3_key=asr_image_source_s3_key,
                tmpdir=tmpdir,
            )
        else:
            main_result = {"success": False, "error": "the third-party sources are incomplete"}

        govcloud_url = ""
        govcloud_summary: list[str] = []
        stacks_ok = all(r.success for r in stack_results) and main_result["success"]
        if self._govcloud and stacks_ok:
            if progress_callback:
                progress_callback("lma-main-govcloud", "Transforming the templates for AWS GovCloud (US)...")
            try:
                govcloud = self._publish_govcloud(bucket, region, prefix, prefix_and_version)
                govcloud_url = govcloud.template_url
                govcloud_summary = govcloud.summary_lines()
                for line in govcloud_summary:
                    logger.info("GovCloud: %s", line)
                if progress_callback:
                    progress_callback("lma-main-govcloud", "Done (GovCloud templates linted and uploaded)")
            except govcloud_publish.GovCloudPublishError as error:
                logger.error("GovCloud transform failed: %s", error)
                main_result = {**main_result, "success": False, "error": str(error)}
                stack_results.append(StackPublishResult(
                    stack_name="lma-main-govcloud", success=False, message=str(error),
                ))
                if progress_callback:
                    progress_callback("lma-main-govcloud", f"FAILED: {error}")

        # Set public ACLs if requested
        if config.public:
            if progress_callback:
                progress_callback("acl", "Setting public read ACLs...")
            self._set_public_acls(bucket, prefix_and_version, prefix)
            if govcloud_url:
                self._s3.put_object_acl(
                    ACL="public-read", Bucket=bucket,
                    Key=f"{prefix}/{govcloud_publish.GOVCLOUD_MAIN_TEMPLATE}",
                )

        # Cleanup
        shutil.rmtree(tmpdir, ignore_errors=True)

        total_duration = time.time() - start_time
        all_success = all(r.success for r in stack_results) and main_result["success"]
        template_url = main_result.get("template_url", "")
        console_domain = (
            "console.amazonaws-us-gov.com"
            if region.startswith(govcloud_rules.GOVCLOUD_REGION_PREFIX)
            else "console.aws.amazon.com"
        )
        console_url = (
            f"https://{region}.{console_domain}/cloudformation/home"
            f"?region={region}#/stacks/create/review"
            # The GovCloud template deploys only in a GovCloud Region.
            f"?templateURL={govcloud_url if console_domain != 'console.aws.amazon.com' else template_url}"
            "&stackName=LMA"
        )
        cli_command = (
            f"aws cloudformation deploy --region {region} "
            f"--template-file {tmpdir / 'lma-main.yaml'} "
            f"--capabilities CAPABILITY_NAMED_IAM CAPABILITY_AUTO_EXPAND "
            f"--stack-name LMA --parameter-overrides AdminEmail='jdoe+admin@example.com'"
        )

        return PublishResult(
            success=all_success,
            bucket=bucket,
            prefix=prefix_and_version,
            region=region,
            version=version,
            template_url=template_url,
            console_url=console_url,
            cli_deploy_command=cli_command,
            stack_results=stack_results,
            duration_seconds=round(total_duration, 1),
            message="Publish completed successfully" if all_success else "Publish completed with errors",
            govcloud_template_url=govcloud_url,
            govcloud_summary=govcloud_summary,
        )

    def _publish_govcloud(self, bucket: str, region: str, prefix: str, prefix_and_version: str):
        """Transform the uploaded templates for GovCloud, lint them and upload them."""

        def validate(url: str) -> None:
            # Only a GovCloud Region's CloudFormation is asked: elsewhere the
            # template is for another partition, and the lint gate has checked it.
            if not region.startswith(govcloud_rules.GOVCLOUD_REGION_PREFIX):
                return
            self._validating_govcloud = True
            try:
                self._validate_template(url)
            finally:
                self._validating_govcloud = False

        return govcloud_publish.publish_govcloud(
            s3=self._s3,
            bucket=bucket,
            region=region,
            prefix=prefix,
            prefix_and_version=prefix_and_version,
            options=govcloud_rules.TransformOptions(ui_bundle=self._govcloud_ui_bundle),
            validate=validate,
        )

    def _publish_release_sources(
        self, project_dir: Path, bucket: str, prefix_and_version: str, version: str
    ) -> dict:
        """Upload every third-party source the spec lists to ``<prefix>/<version>/sources/``.

        First the npm lockfiles the spec names are checked (the web UI's packages are
        found there, not in an image); then each source is fetched or taken from the
        local cache, checked against its pinned SHA-256, and uploaded once, with
        ``sources/SOURCES-MANIFEST.json``. Runs on every publish, whichever stacks it
        rebuilds, so every release prefix (commercial or GovCloud) holds them all.
        The ACL step below covers them like the images.
        """
        try:
            spec = sources_spec.load_spec(project_dir)
            problems = sources_detect.check_listings(spec, project_dir)
            if problems:
                raise sources_spec.SourcesError("; ".join(problems))
            return sources_collect.publish_sources(
                self._s3,
                bucket,
                prefix_and_version,
                spec,
                project_dir,
                project_dir / SOURCES_CACHE_DIR,
                version,
                log=lambda line: logger.info("%s", line),
            )
        except sources_spec.SourcesError as error:
            raise LMAPublishError(f"third-party sources: {error}") from error

    # ── S3 helpers ────────────────────────────────────────────

    def _ensure_bucket(self, bucket: str, region: str) -> None:
        """Create S3 bucket if it doesn't exist."""
        try:
            self._s3.head_bucket(Bucket=bucket)
            logger.info("Using existing bucket: %s", bucket)
        except botocore.exceptions.ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code in ("404", "NoSuchBucket"):
                logger.info("Creating S3 bucket: %s", bucket)
                create_kwargs: dict[str, Any] = {"Bucket": bucket}
                if region != "us-east-1":
                    create_kwargs["CreateBucketConfiguration"] = {
                        "LocationConstraint": region
                    }
                self._s3.create_bucket(**create_kwargs)
                self._s3.put_bucket_versioning(
                    Bucket=bucket,
                    VersioningConfiguration={"Status": "Enabled"},
                )
            else:
                raise LMAPublishError(f"Cannot access S3 bucket '{bucket}': {e}") from e

    # ── Per-stack publish handlers ────────────────────────────

    def _publish_stack(
        self,
        stack_def: StackDefinition,
        project_dir: Path,
        bucket: str,
        bucket_basename: str,
        prefix_and_version: str,
        region: str,
        version: str,
        tmpdir: Path,
        force: bool = False,
    ) -> dict[str, Any]:
        """Publish a single stack based on its definition."""
        handlers = {
            StackPackageType.ZIP_AND_UPLOAD: self._publish_zip_and_upload,
            StackPackageType.ZIP_WITH_TOKEN_REPLACE: self._publish_zip_with_token_replace,
            StackPackageType.ZIP_APP_SRC_WITH_TOKEN_REPLACE: self._publish_zip_app_src_with_token_replace,
            StackPackageType.CFN_PACKAGE: self._publish_cfn_package,
            StackPackageType.DELEGATE_SCRIPT: self._publish_delegate_script,
            StackPackageType.BUILD_SCRIPT: self._publish_build_script,
            StackPackageType.HASH_AND_PACKAGE: self._publish_hash_and_package,
            StackPackageType.ASR_MICROVM: self._publish_asr_microvm,
            StackPackageType.CONTAINER_IMAGE: self._publish_container_image_stack,
            StackPackageType.AI_STACK: self._publish_ai_stack,
            StackPackageType.LAMBDA_ZIPS: self._publish_lambda_zips,
        }
        handler = handlers.get(stack_def.package_type)
        if not handler:
            raise LMAPublishError(f"Unknown package type: {stack_def.package_type}")
        return handler(
            stack_def=stack_def,
            project_dir=project_dir,
            bucket=bucket,
            bucket_basename=bucket_basename,
            prefix_and_version=prefix_and_version,
            region=region,
            version=version,
            tmpdir=tmpdir,
            force=force,
        )

    # ── Container images ──────────────────────────────────────

    def _publish_container_images(
        self, *, stack_def, project_dir: Path, bucket: str, prefix_and_version: str, force: bool
    ) -> dict[str, str]:
        """Build the stack's images and upload them; the template tokens to stamp.

        The images are built with ``docker buildx`` into one local OCI layout
        (reused when their sources have not changed, unless ``force``), and the
        blobs they need are uploaded to ``<prefix>/<version>/images/`` with an
        image list named by its own SHA-256. The stack's ImageBootstrap reads that
        list and copies the images into the stack's repository at deployment.
        """
        stack_dir = project_dir / stack_def.name
        specs = []
        for key, context, platform in CONTAINER_IMAGES[stack_def.name]:
            context_dir = stack_dir / context
            build_args = {}
            if stack_def.name == "lma-virtual-participant-stack":
                # Recorded in the image's /srv/build-info.json. A content hash
                # rather than the commit, so that an unchanged backend is not
                # rebuilt for a commit elsewhere in the repository.
                build_args = {
                    "BUILD_SOURCE": "publish",
                    "GIT_COMMIT": _calculate_dir_hash(context_dir),
                }
            if key in DEPLOY_TIME_COMPONENTS:
                build_args.update(DEPLOY_TIME_COMPONENTS[key][1])
                # Rebuilding a release whose Debian pins have a newer security
                # update (backend/scripts/deploy_time_debs.py stops otherwise).
                if os.environ.get(STALE_DEBIAN_PINS_VARIABLE):
                    build_args[STALE_DEBIAN_PINS_VARIABLE] = os.environ[STALE_DEBIAN_PINS_VARIABLE]
            specs.append(
                image_build.ImageSpec(
                    key=key,
                    context=context_dir,
                    platform=platform,
                    build_args=build_args,
                    stacks=(stack_def.name,),
                    soci=key in SOCI_IMAGES,
                )
            )
        layout_dir = project_dir / IMAGE_LAYOUT_DIR
        try:
            records = image_build.build_images(
                specs,
                layout_dir,
                no_cache=force,
                log=lambda line: logger.info("%s", line),
                tar_builder=self._image_tar_builder(bucket),
            )
            for key, record in records.items():
                if key in DEPLOY_TIME_COMPONENTS:
                    check_published_without_components(
                        layout_dir, record["digest"], stack_dir / DEPLOY_TIME_COMPONENTS[key][0], key
                    )
                else:
                    check_runtime_image(layout_dir, record["digest"], key)
            unmapped = sorted(set(records) - set(SOURCES_IMAGE_GROUPS))
            if unmapped:
                raise LMAPublishError(
                    f"{stack_def.name}: SOURCES_IMAGE_GROUPS names no third-party-sources.json group for "
                    f"{', '.join(unmapped)}"
                )
            for group in sorted({SOURCES_IMAGE_GROUPS[key] for key in records}):
                check_shipped_sources(
                    project_dir,
                    group,
                    layout_dir=layout_dir,
                    images={
                        key: record["digest"]
                        for key, record in records.items()
                        if SOURCES_IMAGE_GROUPS[key] == group
                    },
                )
            list_path, list_sha256 = image_build.write_image_list(
                layout_dir, records.values(), stack_def.name
            )
            uploaded = image_build.upload_layout(
                self._s3,
                bucket,
                f"{prefix_and_version}/images",
                layout_dir,
                list(records.values()),
                list_path,
                list_sha256,
                log=lambda line: logger.info("%s", line),
            )
            code = image_bootstrap_inline.yaml_scalar(
                image_bootstrap_inline.build_inline_code(project_dir)
            )
        except (image_build.ImageBuildError, image_bootstrap_inline.InlineBuildError) as error:
            raise LMAPublishError(f"{stack_def.name}: {error}") from error
        logger.info(
            "%s: %d image(s), %d of %d blobs uploaded (%.1f MB), list %s",
            stack_def.name,
            len(records),
            uploaded.blobs_uploaded,
            uploaded.blobs_total,
            uploaded.bytes_uploaded / 1e6,
            uploaded.manifest_key,
        )
        prefix = _images_read_prefix(prefix_and_version)
        tokens = {
            image_bootstrap_inline.PLACEHOLDER: code,
            "<IMAGES_SOURCE_BUCKET_TOKEN>": bucket,
            "<IMAGES_READ_PREFIX_TOKEN>": prefix,
            "<IMAGES_MANIFEST_KEY_TOKEN>": uploaded.manifest_key,
            "<IMAGES_MANIFEST_SHA256_TOKEN>": uploaded.manifest_sha256,
        }
        for key in records:
            if key in DEPLOY_TIME_COMPONENTS:
                tokens[DEPLOY_TIME_COMPONENTS_TOKEN] = deploy_time_components_scalar(
                    stack_dir / DEPLOY_TIME_COMPONENTS[key][0], key
                )
        return {
            "digests": {key: record["digest"] for key, record in records.items()},
            "tokens": tokens,
        }

    def _image_tar_builder(self, bucket: str):
        """Where this publish builds an image: ``None`` for local Docker, else CodeBuild.

        Decided once per publish, from the ``image_builder`` setting and whether
        Docker with buildx works here. Nothing is created in AWS until an image
        actually needs building (an image reused from the cache needs none).
        """
        if not getattr(self, "_tar_builder_resolved", False):
            mode = getattr(self, "_image_builder_mode", "auto")
            local_problem = None
            if mode != "remote":
                local_problem = _check_docker_running() or image_build.check_buildx()
            self._tar_builder = remote_image_builder.tar_builder_for(
                mode,
                region=self._target_region,
                bucket=bucket,
                local_problem=local_problem,
                docker_installed=shutil.which("docker") is not None,
                log=lambda line: logger.info("%s", line),
                session=self._client.session,
            )
            self._tar_builder_resolved = True
        return self._tar_builder

    @classmethod
    def _stamp_images(cls, text: str, images: dict, where: str) -> str:
        """``text`` with the image digests and bootstrap tokens filled in."""
        stamped, used = image_build.stamp_image_digests(text, images["digests"], where)
        unused = sorted(set(images["digests"]) - used)
        if unused:
            raise LMAPublishError(f"{where} names no image {', '.join(unused)} it built")
        return cls._stamp_tokens(stamped, images["tokens"], where)

    def _publish_container_image_stack(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, version, tmpdir, force=False, **_kw
    ) -> dict:
        """Build the stack's image, and upload its template stamped with the digest.

        For lma-websocket-transcriber-stack, whose template has no Lambda code of
        its own to package: its one function, the image bootstrap, is inline.
        """
        images = self._publish_container_images(
            stack_def=stack_def,
            project_dir=project_dir,
            bucket=bucket,
            prefix_and_version=prefix_and_version,
            force=force,
        )
        deployment_dir = project_dir / stack_def.name / (stack_def.deployment_subdir or ".")
        text = (deployment_dir / stack_def.template_file).read_text(encoding="utf-8")
        text = self._stamp_images(text, images, stack_def.name)
        out = tmpdir / f"{stack_def.name}-template.yaml"
        out.write_text(text, encoding="utf-8")
        # lma-main.yaml names this template under a version subdirectory.
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/{version}/template.yaml"
        self._s3.upload_file(str(out), bucket, s3_template_key)
        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)
        return {
            "s3_template_url": https_url,
            "message": f"Image {', '.join(sorted(images['digests'].values()))} published",
        }

    def _publish_zip_and_upload(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, tmpdir, force=False, **_kw
    ) -> dict:
        """Publish lma-virtual-participant-stack: its ECS image, MicroVM build context
        and MicroVM launcher, and its template stamped with the image's digest."""
        stack_dir = project_dir / stack_def.name
        content_hash = _calculate_dir_hash(stack_dir)
        skip_dirs = {"node_modules", "build", "dist", ".git", "__pycache__"}

        # The container image the ECS launch types run, built here rather than
        # while the stack deploys; the stack's ImageBootstrap copies it.
        images = self._publish_container_images(
            stack_def=stack_def,
            project_dir=project_dir,
            bucket=bucket,
            prefix_and_version=prefix_and_version,
            force=force,
        )

        # The MicroVM build context, for VPLaunchType=MICROVM, where Lambda
        # builds the image (VPMicrovmImage). CreateMicrovmImage requires the
        # Dockerfile at the ROOT of the zip and codeArtifact takes only a URI,
        # so backend/ is packaged rooted at backend/.
        microvm_zip_filename = f"microvm-{content_hash}.zip"
        microvm_zip_path = tmpdir / microvm_zip_filename
        backend_dir = stack_dir / "backend"
        vp_microvm_src_s3_location = ""
        if backend_dir.is_dir():
            with zipfile.ZipFile(microvm_zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, dirs, files in os.walk(backend_dir):
                    dirs[:] = [d for d in dirs if d not in skip_dirs]
                    for fname in files:
                        fpath = Path(root) / fname
                        zf.write(fpath, fpath.relative_to(backend_dir))
            s3_microvm_key = f"{prefix_and_version}/{stack_def.name}/{microvm_zip_filename}"
            vp_microvm_src_s3_location = f"{bucket}/{s3_microvm_key}"
            logger.info(
                "Uploading %s to s3://%s", microvm_zip_filename, vp_microvm_src_s3_location
            )
            self._s3.upload_file(str(microvm_zip_path), bucket, s3_microvm_key)

        # The MicroVM launcher Lambda deployment package.
        #
        # It cannot be inline `Code: ZipFile` — that is a single file capped at
        # 4 KB, and the handler imports microvm_client.py (which exists because
        # the Lambda runtime's bundled botocore has no lambda-microvms service
        # model). The VP stack is plain CloudFormation with no SAM transform, so
        # CodeUri is not available either; hence an explicit S3 zip.
        launcher_dir = stack_dir / "lambda_functions" / "microvm_launcher"
        vp_launcher_s3_key = ""
        if launcher_dir.is_dir():
            launcher_zip = tmpdir / f"microvm-launcher-{content_hash}.zip"
            with zipfile.ZipFile(launcher_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for fpath in sorted(launcher_dir.rglob("*")):
                    if fpath.is_file() and "__pycache__" not in fpath.parts:
                        zf.write(fpath, fpath.relative_to(launcher_dir))
            vp_launcher_s3_key = (
                f"{prefix_and_version}/{stack_def.name}/{launcher_zip.name}"
            )
            logger.info("Uploading %s to s3://%s/%s", launcher_zip.name, bucket, vp_launcher_s3_key)
            self._s3.upload_file(str(launcher_zip), bucket, vp_launcher_s3_key)

        # Upload the template, stamped with the image digest and its bootstrap.
        text = (stack_dir / stack_def.template_file).read_text(encoding="utf-8")
        template_out = tmpdir / f"{stack_def.name}-template.yaml"
        template_out.write_text(self._stamp_images(text, images, stack_def.name), encoding="utf-8")
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/template.yaml"
        self._s3.upload_file(str(template_out), bucket, s3_template_key)

        # Validate template
        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)

        return {
            "vp_microvm_src_s3_location": vp_microvm_src_s3_location,
            "vp_launcher_s3_key": vp_launcher_s3_key,
            "artifact_bucket": bucket,
            "s3_template_url": https_url,
            "message": f"Image {', '.join(sorted(images['digests'].values()))} published",
        }

    # ── The AI stack ──────────────────────────────────────────

    def _publish_ai_stack(
        self, *, stack_def, project_dir, bucket, bucket_basename, prefix_and_version, region, version,
        tmpdir, force=False, **_kw
    ) -> dict:
        """Publish lma-ai-stack: its functions, web UI and templates.

        Every Python function its templates package from a local directory is
        built here (``lambda_build``): a container image for ``PackageType:
        Image``, uploaded with the other images as an OCI layout, or a zip,
        uploaded under the hash of its bytes. The templates are stamped into
        ``lma-ai-stack/out/`` (digests, zip locations, the image bootstrap,
        the bootstrap parameter defaults), from where their other local
        artifacts (AppSync code, state machine definitions, the schema) still
        resolve, and ``sam package`` uploads those and the nested templates.
        """
        stack_dir = project_dir / stack_def.name
        deployment_dir = stack_dir / (stack_def.deployment_subdir or "deployment")
        out_dir = stack_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        release_prefix = f"{prefix_and_version}/{stack_def.name}"
        s3_prefix = f"{release_prefix}/{version}"
        log = lambda line: logger.info("%s", line)  # noqa: E731

        # 1. The functions.
        try:
            packages = lambda_build.discover(deployment_dir)
            builder = self._lambda_builder(stack_dir, project_dir, bucket, force, packages, log, stack_def.name)
            built = builder.build(packages, project_dir / IMAGE_LAYOUT_DIR)
            layout_dir = project_dir / IMAGE_LAYOUT_DIR
            records = list(built.images.values())
            # The AI stack builds every Lambda image, so all of the group's images are read.
            check_shipped_sources(
                project_dir,
                SOURCES_LAMBDA_GROUP,
                layout_dir=layout_dir,
                images={key: record["digest"] for key, record in built.images.items()},
                zips=built.zips,
            )
            list_path, list_sha256 = image_build.write_image_list(
                layout_dir, records, stack_def.name
            )
            uploaded = image_build.upload_layout(
                self._s3,
                bucket,
                f"{prefix_and_version}/images",
                layout_dir,
                records,
                list_path,
                list_sha256,
                log=log,
            )
            code = image_bootstrap_inline.yaml_scalar(
                image_bootstrap_inline.build_inline_code(project_dir)
            )
        except (
            lambda_build.LambdaBuildError,
            image_build.ImageBuildError,
            image_bootstrap_inline.InlineBuildError,
        ) as error:
            raise LMAPublishError(f"{stack_def.name}: {error}") from error
        logger.info(
            "%s: %d image(s) for %d function(s), %d of %d blobs uploaded (%.1f MB)",
            stack_def.name,
            len(records),
            sum(1 for p in packages if p.kind == "image"),
            uploaded.blobs_uploaded,
            uploaded.blobs_total,
            uploaded.bytes_uploaded / 1e6,
        )
        zip_uris: dict[str, str] = {}
        for ref, path in built.zips.items():
            key = f"{s3_prefix}/functions/{path.name}"
            head = image_build._head(self._s3, bucket, key)  # noqa: SLF001
            if head is None or int(head.get("ContentLength", -1)) != path.stat().st_size:
                self._s3.upload_file(str(path), bucket, key)
            zip_uris[ref] = f"s3://{bucket}/{key}"

        # 2. The web UI (the Makefile's ui-bundle target), uploaded beside the template.
        ui_bundle = self._build_ui_bundle(stack_dir, version, region)
        self._s3.upload_file(str(ui_bundle), bucket, f"{s3_prefix}/{ui_bundle.name}")
        if getattr(self, "_govcloud", False):
            # The GovCloud web UI is served under the REST API's stage path.
            gov_bundle = self._build_ui_bundle(
                stack_dir, version, region, base=f"/{govcloud_rules.API_STAGE}/"
            )
            self._s3.upload_file(str(gov_bundle), bucket, f"{s3_prefix}/{gov_bundle.name}")
            self._govcloud_ui_bundle = gov_bundle.name

        # 3. The stamped templates.
        images = {
            "digests": {key: record["digest"] for key, record in built.images.items()},
            "tokens": {
                image_bootstrap_inline.PLACEHOLDER: code,
                "<IMAGES_SOURCE_BUCKET_TOKEN>": bucket,
                "<IMAGES_READ_PREFIX_TOKEN>": _images_read_prefix(prefix_and_version),
                "<IMAGES_MANIFEST_KEY_TOKEN>": uploaded.manifest_key,
                "<IMAGES_MANIFEST_SHA256_TOKEN>": uploaded.manifest_sha256,
            },
        }
        used: set = set()
        for name in (stack_def.template_file, *AI_NESTED_TEMPLATES):
            text = (deployment_dir / name).read_text(encoding="utf-8")
            text = _with_zip_locations(text, name, zip_uris)
            text = _with_local_nested_templates(text)
            if name == stack_def.template_file:
                text = _with_ai_stack_release_values(
                    text,
                    bucket_basename=bucket_basename,
                    release_prefix=release_prefix,
                    version=version,
                    ui_bundle=ui_bundle.name,
                    edge_auth_code_hash=_edge_auth_code_hash(stack_dir),
                )
            try:
                text, keys = image_build.stamp_image_digests(text, images["digests"], name)
            except image_build.ImageBuildError as error:
                raise LMAPublishError(f"{stack_def.name}: {error}") from error
            used |= keys
            text = self._stamp_tokens(text, images["tokens"], name)
            (out_dir / name).write_text(text, encoding="utf-8")
        unused = sorted(set(images["digests"]) - used)
        if unused:
            raise LMAPublishError(f"{stack_def.name}: no template names the images {', '.join(unused)}")

        # 4. sam package the stamped parent (it packages the nested templates too).
        packaged = tmpdir / f"{stack_def.name}-packaged.yaml"
        self._run_command(
            [
                "sam", "package",
                "--template-file", str(out_dir / stack_def.template_file),
                "--output-template-file", str(packaged),
                "--s3-bucket", bucket,
                "--s3-prefix", s3_prefix,
                "--region", region,
                # Required by sam package for any template with an image function.
                # Nothing is pushed to it: every ImageUri is already a digest in the
                # stack's own repository, which sam package leaves as it is
                # (nor does it check the host, so the suffix needs no partition).
                "--image-repository", f"000000000000.dkr.ecr.{region}.amazonaws.com/lma-not-pushed",
            ],
            cwd=str(out_dir),
            desc=f"sam package {stack_def.name}",
            region=region,
        )
        _refuse_unresolved_tokens(packaged.read_text(encoding="utf-8"), stack_def.name)
        s3_template_key = f"{s3_prefix}/template.yaml"
        self._s3.upload_file(str(packaged), bucket, s3_template_key)
        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)
        return {
            "s3_template_url": https_url,
            "message": (
                f"{len(records)} images, {len(zip_uris)} zips, "
                f"{uploaded.bytes_uploaded / 1e6:.1f} MB uploaded"
            ),
        }

    @staticmethod
    def _stamp_tokens(text: str, tokens: dict, where: str) -> str:
        """``text`` with the image bootstrap's tokens filled in, refused if any is left."""
        for token, value in tokens.items():
            # The bootstrap code is a quoted scalar of its own; replace the token
            # with any quotes a YAML tool may have put around it.
            if token == image_bootstrap_inline.PLACEHOLDER:
                pattern = re.escape(token)
                text = re.sub(
                    rf"'{pattern}'|\"{pattern}\"|{pattern}", lambda _m, code=value: code, text
                )
            else:
                text = text.replace(token, value)
        _refuse_unresolved_tokens(text, where)
        return text

    def _build_ui_bundle(self, stack_dir: Path, version: str, region: str, base: str = "") -> Path:
        """Build (or reuse) the web UI zip with the Makefile's ui-bundle target.

        ``base`` is the path the UI is served under (``UI_BASE``); empty for the
        root, as behind CloudFront.
        """
        command = ["make", "--no-print-directory", "ui-bundle", f"RELEASE_VERSION={version}"]
        if base:
            command.append(f"UI_BASE={base}")
        result = self._run_command(
            command,
            cwd=str(stack_dir),
            desc="build the web UI",
            region=region,
            timeout=1800,
        )
        lines = [l for l in result.stdout.splitlines() if l.startswith("UI_BUNDLE_FILE=")]
        if not lines:
            raise LMAPublishError("build the web UI: make ui-bundle printed no UI_BUNDLE_FILE")
        path = Path(lines[-1].split("=", 1)[1].strip())
        if not path.is_file():
            raise LMAPublishError(f"build the web UI: {path} was not written")
        return path

    def _publish_asr_microvm(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, tmpdir, **_kw
    ) -> dict:
        """Zip the ASR MicroVM image source and its Lambdas (lma-asr-microvm-stack).

        The image source zip is rooted at ``source/`` because CreateMicrovmImage
        requires the Dockerfile at the ROOT of the artifact and codeArtifact takes
        only a URI, so a subdirectory cannot be pointed at. The stack's custom
        resource rewrites this zip per deployment with the selected model, so what
        is published here is the model-agnostic build context.

        The zip holds only ASR_IMAGE_SOURCE_PATHS and is named by
        _asr_image_hash, so its file name changes only when what the image or
        its model.env is built from does (the S3 key also carries the version;
        AsrImageSource keys the image on the zip's contents). Each
        Lambda zip is named by the hash of the files it holds.
        """
        stack_dir = project_dir / stack_def.name

        def zip_files(root: Path, files: list[Path], zip_path: Path) -> None:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fpath in files:
                    zf.write(fpath, fpath.relative_to(root))

        source_dir = stack_dir / stack_def.source_dir
        if not source_dir.is_dir():
            raise LMAPublishError(f"ASR MicroVM source directory not found: {source_dir}")
        image_hash = _asr_image_hash(stack_dir, source_dir)
        source_zip = tmpdir / f"asr-microvm-src-{image_hash}.zip"
        zip_files(source_dir, _asr_image_source_files(source_dir), source_zip)
        source_key = f"{prefix_and_version}/{stack_def.name}/{source_zip.name}"
        logger.info("Uploading %s to s3://%s/%s", source_zip.name, bucket, source_key)
        self._s3.upload_file(str(source_zip), bucket, source_key)

        lambda_keys: dict[str, str] = {}
        for function_name, result_key in (
            ("asr_launcher", "asr_launcher_s3_key"),
            ("asr_image_source", "asr_image_source_s3_key"),
        ):
            function_dir = stack_dir / "lambda_functions" / function_name
            if not function_dir.is_dir():
                raise LMAPublishError(f"ASR Lambda directory not found: {function_dir}")
            function_files = _walk_files(function_dir)
            function_hash = _files_hash(function_dir, function_files)
            function_zip = tmpdir / f"{function_name.replace('_', '-')}-{function_hash}.zip"
            zip_files(function_dir, function_files, function_zip)
            key = f"{prefix_and_version}/{stack_def.name}/{function_zip.name}"
            logger.info("Uploading %s to s3://%s/%s", function_zip.name, bucket, key)
            self._s3.upload_file(str(function_zip), bucket, key)
            lambda_keys[result_key] = key

        template_path = stack_dir / stack_def.template_file
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/template.yaml"
        self._s3.upload_file(str(template_path), bucket, s3_template_key)

        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)

        return {
            "asr_microvm_src_s3_location": f"{bucket}/{source_key}",
            "artifact_bucket": bucket,
            "s3_template_url": https_url,
            "message": f"Zipped and uploaded ({source_zip.name})",
            **lambda_keys,
        }

    def _publish_zip_with_token_replace(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, version, tmpdir, **_kw
    ) -> dict:
        """Build the browser extension and upload it, unconfigured, with its template.

        A version-stamped copy of the stack directory is built with ``npm run
        build``, and its ``build/`` output is zipped without ``lma_config.json``:
        each stack adds its own at deployment (``package_stamper``), so nothing
        is built while a stack deploys.
        """
        stack_dir = project_dir / stack_def.name
        content_hash = _calculate_dir_hash(stack_dir)
        zip_filename = f"ext-{content_hash}.zip"

        # Copy to temp dir for token replacement
        temp_stack_dir = tmpdir / f"{stack_def.name}-temp"
        skip_dirs = {"node_modules", "build", "dist", ".git", "__pycache__"}
        shutil.copytree(stack_dir, temp_stack_dir, ignore=shutil.ignore_patterns(*skip_dirs))

        # Replace the version tokens in key files. The manifest's `version` takes
        # <CHROME_VERSION_TOKEN>, because Chrome accepts only dotted integers there
        # (see chrome_extension_version); its `version_name` takes the full version.
        replacements = {
            "<CHROME_VERSION_TOKEN>": chrome_extension_version(version),
            "<VERSION_TOKEN>": version,
        }
        token_files = ["package.json", "public/manifest.json", "template.yaml"]
        for rel_path in token_files:
            fpath = temp_stack_dir / rel_path
            if fpath.exists():
                content = fpath.read_text()
                for token, value in replacements.items():
                    content = content.replace(token, value)
                fpath.write_text(content)
        template_path = temp_stack_dir / stack_def.template_file
        template_path.write_text(_with_package_stamper_code(template_path.read_text(), project_dir))

        # npm install, as the in-stack build did: `npm ci` refuses a lockfile
        # that a dependency update left without a nested entry.
        self._build_browser_extension(temp_stack_dir, region)
        build_dir = temp_stack_dir / "build"
        if not (build_dir / "manifest.json").is_file():
            raise LMAPublishError(f"npm run build produced no build/manifest.json in {temp_stack_dir}")

        zip_path = tmpdir / zip_filename
        _zip_tree(build_dir, zip_path, skip_files={"lma_config.json"})

        s3_zip_key = f"{prefix_and_version}/{stack_def.name}/{zip_filename}"
        logger.info("Uploading %s to s3://%s/%s", zip_filename, bucket, s3_zip_key)
        self._s3.upload_file(str(zip_path), bucket, s3_zip_key)

        # Upload token-replaced template
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/template.yaml"
        _refuse_unresolved_tokens(template_path.read_text(), stack_def.name)
        self._s3.upload_file(str(template_path), bucket, s3_template_key)

        # Validate template
        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)

        # Cleanup temp copy
        shutil.rmtree(temp_stack_dir, ignore_errors=True)

        return {
            "browser_ext_package_s3_key": s3_zip_key,
            "s3_template_url": https_url,
            "message": f"Built and uploaded ({zip_filename})",
        }

    def _build_browser_extension(self, directory: Path, region: str) -> None:
        """``npm install`` and ``npm run build`` in ``directory`` (tests replace this)."""
        self._run_command(
            ["npm", "install", "--no-audit", "--no-fund"],
            cwd=str(directory),
            desc="npm install (browser extension)",
            region=region,
        )
        self._run_command(
            ["npm", "run", "build"],
            cwd=str(directory),
            desc="npm run build (browser extension)",
            region=region,
        )

    def _publish_zip_app_src_with_token_replace(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, version, tmpdir, **_kw
    ) -> dict:
        """Zip each platform's desktop app source, and upload the zips and the template.

        Used by lma-desktop-capture-app-stack, whose downloadable app sources
        live under ``source/macos/`` and ``source/windows/`` (kept apart from the
        stack's template.yaml so the template is not shipped in the download).
        ``<VERSION_TOKEN>`` is replaced throughout. Each zip is rooted at its
        platform directory and holds no ``lma-config.json``: each stack adds its
        own at deployment (``package_stamper``).
        """
        stack_dir = project_dir / stack_def.name
        src_dir = (stack_dir / stack_def.source_dir).resolve()
        if not src_dir.is_dir():
            raise LMAPublishError(f"App source dir not found: {src_dir}")

        content_hash = _calculate_dir_hash(src_dir)

        # Copy source to a temp dir for token replacement (skip build artifacts
        # and any local/dev secrets so they never ship in the public download).
        temp_src_dir = tmpdir / f"{stack_def.name}-src"
        skip_dirs = {".build", "build", ".git", "__pycache__", "node_modules"}
        skip_files = {".env.local", "lma-config.json", ".DS_Store"}
        shutil.copytree(
            src_dir, temp_src_dir,
            ignore=shutil.ignore_patterns(*skip_dirs, *skip_files),
        )

        # Replace <VERSION_TOKEN> anywhere it appears in text files (e.g. the
        # install scripts / README reference the versioned zip name).
        for root, dirs, files in os.walk(temp_src_dir):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for fname in files:
                fpath = Path(root) / fname
                try:
                    content = fpath.read_text()
                except (UnicodeDecodeError, OSError):
                    continue  # binary/unreadable — leave as-is
                if "<VERSION_TOKEN>" in content:
                    fpath.write_text(content.replace("<VERSION_TOKEN>", version))

        # One zip per platform. The Windows client also leaves bin/ and obj/
        # behind when built locally; neither belongs in the download.
        keys: dict[str, str] = {}
        platforms = (("macos", set()), ("windows", {"bin", "obj"}))
        for platform_name, extra_skip in platforms:
            platform_dir = temp_src_dir / platform_name
            if not platform_dir.is_dir():
                continue
            zip_path = tmpdir / f"{platform_name}-{content_hash}.zip"
            _zip_tree(platform_dir, zip_path, skip_dirs=skip_dirs | extra_skip)
            key = f"{prefix_and_version}/{stack_def.name}/{zip_path.name}"
            logger.info("Uploading %s to s3://%s/%s", zip_path.name, bucket, key)
            self._s3.upload_file(str(zip_path), bucket, key)
            keys[platform_name] = key
        if "macos" not in keys:
            raise LMAPublishError(f"No macos/ client under {src_dir}")

        # Upload the stack template (with VERSION token replaced).
        template_src = stack_dir / stack_def.template_file
        template_out = tmpdir / f"{stack_def.name}-template.yaml"
        text = template_src.read_text().replace("<VERSION_TOKEN>", version)
        text = _with_package_stamper_code(text, project_dir)
        _refuse_unresolved_tokens(text, stack_def.name)
        template_out.write_text(text)
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/template.yaml"
        self._s3.upload_file(str(template_out), bucket, s3_template_key)

        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)

        shutil.rmtree(temp_src_dir, ignore_errors=True)

        return {
            "desktop_macos_package_s3_key": keys["macos"],
            "desktop_windows_package_s3_key": keys.get("windows", ""),
            "s3_template_url": https_url,
            "message": f"Zipped {', '.join(sorted(keys))} app source and uploaded",
        }

    def _lambda_builder(self, stack_dir, project_dir, bucket, force, packages, log, stack_name):
        """The ``lambda_build.Builder`` for a stack's packages, on the local Docker or
        the remote image builder."""
        # The mode is decided here; nothing is created in AWS unless an image
        # actually needs building (see _image_tar_builder).
        tar_builder = self._image_tar_builder(bucket) if packages else None
        return lambda_build.Builder(
            stack_dir,
            project_dir / LAMBDA_WORK_DIR,
            no_cache=force,
            log=log,
            tar_builder=tar_builder,
            # A remote build waits on CodeBuild, not this host, so more run at once.
            workers=lambda_build.REMOTE_BUILD_WORKERS if tar_builder else lambda_build.BUILD_WORKERS,
            stack_name=stack_name,
        )

    def _publish_lambda_zips(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, tmpdir, force=False, **_kw
    ) -> dict:
        """Build a plain template's Python functions and layers, then package it.

        Each local ``Code`` or ``Content`` directory is built as a zip by
        ``lambda_build`` (in the Lambda Python base image, so every module has
        python3.12 bytecode whatever Python this host runs), on the local Docker or
        the remote image builder as the AI stack's are. A copy of the template that
        names the zips goes through ``aws cloudformation package``, which uploads
        each zip as it is.
        """
        stack_dir = project_dir / stack_def.name
        template_path = stack_dir / stack_def.template_file
        log = lambda line: logger.info("%s", line)  # noqa: E731
        try:
            found = lambda_build.discover_template_zips(template_path, stack_def.name)
            packages = list({id(p): p for p in found.values()}.values())
            builder = self._lambda_builder(stack_dir, project_dir, bucket, force, packages, log, stack_def.name)
            built = builder.build(packages, project_dir / IMAGE_LAYOUT_DIR)
        except (lambda_build.LambdaBuildError, image_build.ImageBuildError) as error:
            raise LMAPublishError(f"{stack_def.name}: {error}") from error
        check_shipped_sources(project_dir, SOURCES_LAMBDA_GROUP, zips=built.zips, complete=False)
        paths = {
            logical_id: built.zips[f"{package.template}:{package.logical_id}"].resolve()
            for logical_id, package in found.items()
        }
        text = _with_local_artifacts(
            template_path.read_text(encoding="utf-8"), stack_def.template_file, paths
        )
        work_dir = tmpdir / f"{stack_def.name}-stamped"
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / stack_def.template_file).write_text(text, encoding="utf-8")
        output_file = tmpdir / f"{stack_def.name}-{stack_def.template_file}"
        cmd = [
            "aws", "cloudformation", "package",
            "--template-file", stack_def.template_file,
            "--output-template-file", str(output_file),
            "--s3-bucket", bucket,
            "--s3-prefix", f"{prefix_and_version}/{stack_def.name}",
            "--region", region,
        ]
        self._run_command(cmd, cwd=str(work_dir), desc=f"cfn package {stack_def.name}", region=region)
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/template.yaml"
        self._s3.upload_file(str(output_file), bucket, s3_template_key)
        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)
        return {
            "s3_template_url": https_url,
            "message": f"{len(packages)} zip(s) for {len(found)} function(s) and layer(s); packaged and validated",
        }

    def _publish_cfn_package(self, *, stack_def, project_dir, bucket, prefix_and_version, region, tmpdir, **_kw) -> dict:
        """Package with `aws cloudformation package`."""
        if stack_def.deployment_subdir:
            work_dir = project_dir / stack_def.name / stack_def.deployment_subdir
        else:
            work_dir = project_dir / stack_def.name

        template_file = stack_def.template_file
        output_file = tmpdir / template_file
        s3_prefix = f"{prefix_and_version}/{stack_def.name}"

        cmd = [
            "aws", "cloudformation", "package",
            "--template-file", template_file,
            "--output-template-file", str(output_file),
            "--s3-bucket", bucket,
            "--s3-prefix", s3_prefix,
            "--region", region,
        ]
        self._run_command(cmd, cwd=str(work_dir), desc=f"cfn package {stack_def.name}", region=region)

        # Upload packaged template
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/template.yaml"
        self._s3.upload_file(str(output_file), bucket, s3_template_key)

        # Validate
        https_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}"
        self._validate_template(https_url)

        return {"s3_template_url": https_url, "message": "Packaged and validated"}

    def _publish_delegate_script(self, *, stack_def, project_dir, bucket, prefix_and_version, region, tmpdir, **_kw) -> dict:
        """Delegate to stack's own publish.sh."""
        stack_dir = project_dir / stack_def.name
        script = stack_dir / stack_def.delegate_script

        if not script.exists():
            raise LMAPublishError(f"Delegate script not found: {script}")

        script.chmod(0o755)
        cmd = [str(script), bucket, prefix_and_version, region]
        self._run_command(
            cmd,
            cwd=str(stack_dir),
            desc=f"delegate {stack_def.name}",
            region=region,
            # A GovCloud publish validates the GovCloud copy of the template instead.
            extra_env=(
                {"LMA_SKIP_TEMPLATE_VALIDATION": "1"}
                if getattr(self, "_govcloud", False)
                and region.startswith(govcloud_rules.GOVCLOUD_REGION_PREFIX)
                else None
            ),
        )

        return {"message": f"Delegated to {stack_def.delegate_script}"}

    def _publish_build_script(
        self, *, stack_def, project_dir, bucket, bucket_basename, prefix_and_version, region, version, tmpdir, **_kw
    ) -> dict:
        """Run a stack's build script. No stack definition uses one at present."""
        stack_dir = project_dir / stack_def.name
        deployment_dir = stack_dir / (stack_def.deployment_subdir or "deployment")
        script = deployment_dir / stack_def.build_script

        if not script.exists():
            raise LMAPublishError(f"Build script not found: {script}")

        # Clean previous output
        out_dir = stack_dir / "out"
        if out_dir.exists():
            shutil.rmtree(out_dir)

        script.chmod(0o755)
        s3_prefix = f"{prefix_and_version}/{stack_def.name}"
        cmd = [str(script), bucket_basename, s3_prefix, version, region]
        self._run_command(cmd, cwd=str(deployment_dir), desc=f"build {stack_def.name}", region=region)

        return {"message": f"Built via {stack_def.build_script}"}

    def _publish_hash_and_package(
        self, *, stack_def, project_dir, bucket, prefix_and_version, region, tmpdir, **_kw
    ) -> dict:
        """cfn package the template, then write the source hash into the packaged copy.

        The hash is a property of the stack's seeding custom resource, so a change
        to the seeded content changes a property and CloudFormation re-runs the
        seeder. It is written into the packaged output in ``tmpdir`` rather than
        into the tracked template, so publishing leaves the checkout unmodified.
        """
        stack_dir = project_dir / stack_def.name
        deployment_dir = stack_dir / (stack_def.deployment_subdir or "deployment")
        source_dir = (deployment_dir / stack_def.hash_source_dir).resolve() if stack_def.hash_source_dir else stack_dir

        # Compute hash of source
        content_hash = _calculate_dir_hash(source_dir)
        logger.info("Source hash for %s: %s", stack_def.name, content_hash)

        # cfn package the tracked template as-is. It is packaged in place, not
        # from a copy, because its local artifact paths are relative to it.
        output_file = tmpdir / stack_def.template_file
        s3_prefix = f"{prefix_and_version}/{stack_def.name}"
        cmd = [
            "aws", "cloudformation", "package",
            "--template-file", stack_def.template_file,
            "--output-template-file", str(output_file),
            "--s3-bucket", bucket,
            "--s3-prefix", s3_prefix,
            "--region", region,
        ]
        self._run_command(cmd, cwd=str(deployment_dir), desc=f"cfn package {stack_def.name}", region=region)

        _inject_source_hash(output_file, stack_def.hash_template_field, content_hash)

        # Upload
        s3_path = stack_def.s3_template_path or f"{stack_def.template_file}"
        s3_template_key = f"{prefix_and_version}/{stack_def.name}/{s3_path}"
        self._s3.upload_file(str(output_file), bucket, s3_template_key)

        return {
            "s3_template_url": f"https://s3.{region}.amazonaws.com/{bucket}/{s3_template_key}",
            "message": f"Hashed ({content_hash}), packaged and uploaded",
        }

    # ── Main template ─────────────────────────────────────────

    def _publish_main_template(
        self,
        project_dir: Path,
        bucket: str,
        prefix: str,
        prefix_and_version: str,
        region: str,
        version: str,
        vp_microvm_src_s3_location: str,
        vp_launcher_s3_key: str,
        artifact_bucket: str,
        browser_ext_package_s3_key: str = "",
        desktop_macos_package_s3_key: str = "",
        desktop_windows_package_s3_key: str = "",
        asr_microvm_src_s3_location: str = "",
        asr_launcher_s3_key: str = "",
        asr_image_source_s3_key: str = "",
        tmpdir: Path = None,
    ) -> dict[str, Any]:
        """Replace tokens in lma-main.yaml, upload, and validate."""
        main_template_path = project_dir / "lma-main.yaml"
        content = main_template_path.read_text()

        # ISO 8601 UTC timestamp — the format the AI stack's template is stamped with
        # so the value rendered in the Cognito welcome email footer is consistent
        # with the BuildDateTime shown in the UI nav panel.
        build_date_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        replacements = {
            "<ARTIFACT_BUCKET_TOKEN>": bucket,
            "<ARTIFACT_PREFIX_TOKEN>": prefix_and_version,
            "<VERSION_TOKEN>": version,
            "<REGION_TOKEN>": region,
            "<BROWSER_EXTENSION_PACKAGE_S3_KEY_TOKEN>": browser_ext_package_s3_key,
            "<DESKTOP_CAPTURE_APP_MACOS_PACKAGE_S3_KEY_TOKEN>": desktop_macos_package_s3_key,
            "<DESKTOP_CAPTURE_APP_WINDOWS_PACKAGE_S3_KEY_TOKEN>": desktop_windows_package_s3_key,
            "<VIRTUAL_PARTICIPANT_MICROVM_SRC_S3_LOCATION_TOKEN>": vp_microvm_src_s3_location,
            "<VIRTUAL_PARTICIPANT_LAUNCHER_S3_KEY_TOKEN>": vp_launcher_s3_key,
            "<ASR_MICROVM_SRC_S3_LOCATION_TOKEN>": asr_microvm_src_s3_location,
            "<ASR_MICROVM_LAUNCHER_S3_KEY_TOKEN>": asr_launcher_s3_key,
            "<ASR_MICROVM_IMAGE_SOURCE_S3_KEY_TOKEN>": asr_image_source_s3_key,
            "<ARTIFACT_BUCKET_NAME_TOKEN>": artifact_bucket,
            "<BUILD_DATE_TIME_TOKEN>": build_date_time,
            "<CONFIGURATION_SEED_HASH_TOKEN>": calculate_configuration_seed_hash(project_dir),
        }
        for token, value in replacements.items():
            content = content.replace(token, value)

        # Write to temp
        output_path = tmpdir / "lma-main.yaml"
        output_path.write_text(content)

        # Upload
        s3_key = f"{prefix}/lma-main.yaml"
        self._s3.upload_file(str(output_path), bucket, s3_key)

        # Validate
        template_url = f"https://s3.{region}.amazonaws.com/{bucket}/{s3_key}"
        try:
            self._validate_template(template_url)
            return {"success": True, "template_url": template_url}
        except LMAPublishError as e:
            return {"success": False, "template_url": template_url, "error": str(e)}

    # ── Utilities ─────────────────────────────────────────────

    def _validate_template(self, template_url: str) -> None:
        """Validate a CloudFormation template URL.

        Skipped for the commercial templates of a publish in a GovCloud Region:
        they declare resource types that Region lacks, and the GovCloud copies
        made from them are linted for it and validated there instead. A
        ``--govcloud`` publish in a commercial Region validates the commercial
        templates as usual (the GovCloud copies are linted only).
        """
        if (
            getattr(self, "_govcloud", False)
            and self._target_region.startswith(govcloud_rules.GOVCLOUD_REGION_PREFIX)
            and not getattr(self, "_validating_govcloud", False)
        ):
            logger.info("GovCloud publish: not validating the commercial template %s", template_url)
            return
        try:
            self._cfn.validate_template(TemplateURL=template_url)
        except botocore.exceptions.ClientError as e:
            raise LMAPublishError(f"Template validation failed: {e}") from e

    def _set_public_acls(self, bucket: str, prefix_and_version: str, prefix: str) -> None:
        """Set public-read ACLs on all published artifacts."""
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix_and_version):
            for obj in page.get("Contents", []):
                self._s3.put_object_acl(ACL="public-read", Bucket=bucket, Key=obj["Key"])

        # Also the main template
        self._s3.put_object_acl(
            ACL="public-read", Bucket=bucket, Key=f"{prefix}/lma-main.yaml"
        )

    @staticmethod
    def _run_command(
        cmd: list[str],
        cwd: str | None = None,
        desc: str = "",
        timeout: int = 1200,
        region: str | None = None,
        extra_env: dict | None = None,
    ) -> subprocess.CompletedProcess:
        """Run a shell command, raising LMAPublishError on failure.

        When ``region`` is given, AWS_REGION and AWS_DEFAULT_REGION are set to
        it in the child's environment, so the AWS CLI, SAM CLI and any SDK the
        build scripts run use the target Region rather than the caller's
        environment or profile default (SAM CLI, for one, writes the Region it
        resolves into the nested TemplateURLs it packages).

        Automatically sets DOCKER_DEFAULT_PLATFORM=linux/amd64 on Apple Silicon
        Macs to ensure Lambda-compatible container builds.
        """
        import platform as _platform

        logger.info("Running: %s (cwd=%s)", " ".join(cmd), cwd)

        env = os.environ.copy()
        env.update(extra_env or {})
        if region:
            env["AWS_REGION"] = region
            env["AWS_DEFAULT_REGION"] = region
        # On Apple Silicon (arm64) Macs, Lambda containers need linux/amd64
        if _platform.system() == "Darwin" and _platform.machine() == "arm64":
            env.setdefault("DOCKER_DEFAULT_PLATFORM", "linux/amd64")
            # Also set SAM CLI to use container for correct architecture
            env.setdefault("SAM_CLI_CONTAINER_CONNECTION_TIMEOUT", "60")

        try:
            result = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
            if result.returncode != 0:
                stderr = result.stderr.strip() or result.stdout.strip()
                raise LMAPublishError(
                    f"Command failed ({desc}): {stderr}"
                )
            return result
        except subprocess.TimeoutExpired:
            raise LMAPublishError(f"Command timed out ({desc}): {' '.join(cmd)}")
        except FileNotFoundError:
            raise LMAPublishError(f"Command not found ({desc}): {cmd[0]}")
