# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Build a publish-time container image in AWS CodeBuild, for a host with no Docker.

``lma publish`` builds the websocket transcriber and Virtual Participant images with
``docker buildx`` (``images.py``). A publishing host with no Docker installed (under
``auto``), or any host under ``remote``, such as a CI runner with no daemon, builds
them here instead: in AWS CodeBuild, in the account
and Region it publishes to. The result is the same OCI tarball a local build writes,
built by the same ``docker buildx build`` command on ``linux/amd64``, and
``images.Store`` imports it as it would a local one, so the image list, the template
digests and the stacks are exactly as after a local build. Ported, smaller, from the
GenAI IDP accelerator's remote arm64 builder.

What it creates, the first time, in the publishing account and Region, named from
:data:`DEFAULT_NAME` (``LMA_REMOTE_IMAGE_BUILDER_NAME`` overrides it):

* a CloudWatch Logs group ``/aws/codebuild/<name>``, kept :data:`LOG_RETENTION_DAYS`
  days;
* an IAM role ``<name>-<region>`` that only CodeBuild can assume, and only for this
  project in this account (``aws:SourceAccount``, ``aws:SourceArn``). Its inline
  policies allow writing that log group and, for each artifacts bucket it is used
  with, reading ``<STAGING_PREFIX>/*/input/*`` and writing
  ``<STAGING_PREFIX>/*/output/*`` of that bucket; nothing else. With
  ``LMA_REMOTE_IMAGE_BUILDER_ROLE_ARN`` the builder uses that role as it is and makes
  no IAM call;
* a CodeBuild project ``<name>``: ``LINUX_CONTAINER``, the Amazon Linux x86_64
  standard image, privileged (Docker runs BuildKit), no source and no artifacts of
  its own, with the buildspec :data:`BUILDSPEC`.

Each carries the tag ``lma:remote-image-builder=<name>``, and the builder refuses to
use or change a resource of that name without it. They are kept between publishes:
they cost nothing while idle, and the log group keeps a failed build's log.

Per build: the build context is uploaded to
``s3://<bucket>/<STAGING_PREFIX>/<token>/input/`` (the token carries 128 random
bits), one build runs ``run.sh`` from it, the log is printed as it arrives, and the
tarball and ``result.json`` are downloaded from ``.../output/`` and checked against
each other. The staged objects are deleted whether or not the build succeeded, and a
build still running when the publish stops is stopped.

The Dockerfile's ``RUN`` steps run in BuildKit containers on Docker's bridge inside
the build. ``run.sh`` rejects their traffic to the CodeBuild credentials endpoint and
the instance metadata service before it creates the builder, and refuses to build if
it cannot.
"""

from __future__ import annotations

import collections
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import signal
import tarfile
import threading
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import images as image_build

DEFAULT_NAME = "lma-publish-images"
NAME_VARIABLE = "LMA_REMOTE_IMAGE_BUILDER_NAME"
ROLE_VARIABLE = "LMA_REMOTE_IMAGE_BUILDER_ROLE_ARN"
#: An IAM managed policy set as the builder role's permissions boundary, for accounts
#: that require one on every role.
BOUNDARY_VARIABLE = "LMA_REMOTE_IMAGE_BUILDER_PERMISSIONS_BOUNDARY_ARN"
_POLICY_ARN = re.compile(r"^arn:aws[a-z-]*:iam::(\d{12}|aws):policy/[\w+=,.@/-]+$")
COMPUTE_VARIABLE = "LMA_REMOTE_IMAGE_BUILDER_COMPUTE_TYPE"
#: How ``lma publish`` chooses where an image is built: ``auto``, ``local`` or ``remote``.
MODE_VARIABLE = "LMA_IMAGE_BUILDER"
MODES = ("auto", "local", "remote")
DEFAULT_COMPUTE_TYPE = "BUILD_GENERAL1_LARGE"
BUILD_IMAGE = "aws/codebuild/amazonlinux-x86_64-standard:5.0"
#: The BuildKit image the remote builder runs: the version ``buildx`` creates locally.
#: Pulled anonymously from Docker Hub, pinned by digest: BuildKit has no mirror on
#: public.ecr.aws (checked December 2026). A pull that hits Docker Hub's anonymous
#: rate limit fails the build with Docker's message, in the build's log.
BUILDKIT_IMAGE = "moby/buildkit:v0.35.2@sha256:806a47f64ca083ba5729962932a9a5221cce2caf09948e20e671161835091f0c"
BUILDX_RELEASE = "0.39.1"
BUILDX_SHA256_AMD64 = "903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4"
BUILD_TIMEOUT_MINUTES = 60
QUEUED_TIMEOUT_MINUTES = 30
LOG_RETENTION_DAYS = 14
STAGING_PREFIX = "lma-remote-image-builds"
TAG_KEY = "lma:remote-image-builder"
POLL_SECONDS = 10
ROLE_PROPAGATION_ATTEMPTS = 12
ROLE_PROPAGATION_SECONDS = 5
LOG_TAIL_LINES = 30
LOG_OVERLAP_MS = 10_000
RESULT_SCHEMA_VERSION = 1
#: The CodeBuild container credentials endpoint and the instance metadata service.
BLOCKED_ADDRESSES = ("169.254.170.2/32", "169.254.169.254/32")

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
_ROLE_ARN = re.compile(r"^arn:aws[a-z-]*:iam::\d{12}:role/[\w+=,.@/-]+$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

PUBLISHER_PERMISSIONS = (
    "codebuild:BatchGetProjects, CreateProject, UpdateProject, StartBuild, "
    "BatchGetBuilds and StopBuild on the project; logs:CreateLogGroup, TagResource, "
    "ListTagsForResource, PutRetentionPolicy and FilterLogEvents on its log group; "
    "iam:GetRole, CreateRole, TagRole, UpdateAssumeRolePolicy, PutRolePolicy and PassRole on "
    "its role (only iam:PassRole when LMA_REMOTE_IMAGE_BUILDER_ROLE_ARN names a "
    f"role made in advance); s3:PutObject, GetObject and DeleteObject under {STAGING_PREFIX}/ "
    "of the artifacts bucket"
)

#: The project's buildspec. Per build, the environment names the input and output.
BUILDSPEC = """\
version: 0.2
env:
  shell: bash
phases:
  build:
    commands:
      - |
        set -euo pipefail
        for name in LMA_INPUT_URI LMA_INPUT_SHA256 LMA_OUTPUT_URI; do
          if [ -z "${!name:-}" ]; then echo "$name is not set" >&2; exit 1; fi
        done
        # A role just created can take a few seconds to be usable.
        for attempt in 1 2 3 4 5 6; do
          if aws s3 cp --only-show-errors "$LMA_INPUT_URI" /tmp/lma-input.tar.gz; then break; fi
          if [ "$attempt" = 6 ]; then exit 1; fi
          sleep 10
        done
        echo "$LMA_INPUT_SHA256  /tmp/lma-input.tar.gz" | sha256sum -c -
        rm -rf /tmp/lma-build && mkdir -p /tmp/lma-build
        tar -xzf /tmp/lma-input.tar.gz -C /tmp/lma-build
        bash /tmp/lma-build/run.sh
        aws s3 cp --only-show-errors /tmp/lma-build/out/image.oci.tar "$LMA_OUTPUT_URI/image.oci.tar"
        aws s3 cp --only-show-errors /tmp/lma-build/out/result.json "$LMA_OUTPUT_URI/result.json"
"""

#: Writes ``result.json`` from the exported tarball, inside the build.
RESULT_SCRIPT = """\
import hashlib, json, sys

tar_path, out_path = sys.argv[1], sys.argv[2]
digest = hashlib.sha256()
size = 0
with open(tar_path, "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        digest.update(chunk)
        size += len(chunk)
result = {"schemaVersion": 1, "tarSha256": digest.hexdigest(), "tarBytes": size}
with open(out_path, "w") as handle:
    json.dump(result, handle, sort_keys=True)
print("LMA_REMOTE_RESULT " + json.dumps(result, sort_keys=True))
"""


class RemoteBuildError(image_build.ImageBuildError):
    """A remote image build could not be set up, run or collected."""


class _Terminated(BaseException):
    """SIGTERM arrived during a remote build: not an error any caller may absorb."""


def _q(value: str) -> str:
    return shlex.quote(value)


def _error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", ""))
    return ""


def run_script(spec: image_build.ImageSpec, no_cache: bool) -> str:
    """``run.sh``: the build's commands, every value shell-quoted."""
    command = image_build.buildx_command(
        spec, Path("/tmp/lma-build/out/image.oci.tar"), no_cache
    )
    # The same command a local build runs, on the remote builder and the uploaded context.
    command[command.index("--builder") + 1] = "lma-remote"
    command[command.index("--file") + 1] = "/tmp/lma-build/Dockerfile"
    command[-1] = "/tmp/lma-build/context"
    lines = [
        "#!/bin/bash",
        "# Generated by lma_sdk/_core/remote_image_builder.py for one remote image build.",
        "set -euo pipefail",
        "echo "
        + _q(f"remote build of {spec.key} for {spec.platform} on")
        + ' "$(uname -m)"',
        "docker version --format 'Docker {{.Server.Version}}'",
        # The build's own containers run on Docker's bridge; reject their traffic to
        # the credentials endpoint and IMDS, or refuse to build.
        *(
            f"iptables -I DOCKER-USER -d {address} -j REJECT || "
            '{ echo "cannot block the build containers from '
            f"{address}; refusing to build" + '" >&2; exit 1; }'
            for address in BLOCKED_ADDRESSES
        ),
        # The IPv6 metadata address: refuse only if the bridge carries IPv6 and the
        # rule cannot be installed.
        "if ! ip6tables -I DOCKER-USER -d fd00:ec2::254/128 -j REJECT; then "
        "if [ \"$(docker network inspect bridge --format '{{.EnableIPv6}}')\" != false ]; then "
        'echo "cannot block the build containers from the IPv6 metadata address; '
        'refusing to build" >&2; exit 1; fi; '
        "echo 'note: no IPv6 rule installed; the bridge carries no IPv6'; fi",
        "if ! docker buildx version >/dev/null 2>&1; then",
        f"  url=https://github.com/docker/buildx/releases/download/v{BUILDX_RELEASE}"
        f"/buildx-v{BUILDX_RELEASE}.linux-amd64",
        '  mkdir -p "$HOME/.docker/cli-plugins"',
        '  curl -fsSL --retry 3 -o /tmp/docker-buildx "$url"',
        f'  echo "{BUILDX_SHA256_AMD64}  /tmp/docker-buildx" | sha256sum -c -',
        '  install -m 0755 /tmp/docker-buildx "$HOME/.docker/cli-plugins/docker-buildx"',
        "fi",
        "docker buildx version",
        "docker buildx create --name lma-remote --driver docker-container --driver-opt "
        + _q(f"image={BUILDKIT_IMAGE}")
        + " >/dev/null",
        "docker buildx inspect --bootstrap lma-remote",
        "mkdir -p /tmp/lma-build/out",
        shlex.join(command),
        *(_soci_lines() if spec.soci else []),
        "python3 /tmp/lma-build/result.py /tmp/lma-build/out/image.oci.tar "
        "/tmp/lma-build/out/result.json",
    ]
    return "\n".join(lines) + "\n"


def _soci_lines() -> list:
    """Add the SOCI index in the build, as a Linux host's publish does after its own."""
    release = image_build.SOCI_RELEASE
    name = f"soci-snapshotter-{release}-linux-amd64-static.tar.gz"
    return [
        f"curl -fsSL --retry 3 -o /tmp/soci.tar.gz https://github.com/awslabs/soci-snapshotter/releases/download/v{release}/{name}",
        f'echo "{image_build.SOCI_TARBALL_SHA256["amd64"]}  /tmp/soci.tar.gz" | sha256sum -c -',
        "tar -xzf /tmp/soci.tar.gz -C /tmp soci",
        "/tmp/soci convert --standalone --format oci-archive /tmp/lma-build/out/image.oci.tar "
        "/tmp/lma-build/out/image-soci.tar",
        "mv /tmp/lma-build/out/image-soci.tar /tmp/lma-build/out/image.oci.tar",
    ]


def stage_input(spec: image_build.ImageSpec, no_cache: bool, path: Path) -> str:
    """Write the build input (run.sh, result.py, Dockerfile, context); its SHA-256."""
    import gzip

    with tempfile.TemporaryDirectory(dir=Path(path).parent) as scratch:
        context = Path(scratch) / "context.tar.gz"
        image_build.write_context_tarball(spec, context)
        with tarfile.open(context, "r:gz") as source, open(path, "wb") as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as zipped:
                with tarfile.open(fileobj=zipped, mode="w|") as archive:
                    for name, data, mode in (
                        ("run.sh", run_script(spec, no_cache).encode(), 0o755),
                        ("result.py", RESULT_SCRIPT.encode(), 0o644),
                    ):
                        info = tarfile.TarInfo(name)
                        info.size, info.mode, info.mtime = len(data), mode, 0
                        archive.addfile(info, io.BytesIO(data))
                    for member in source:
                        archive.addfile(
                            member,
                            source.extractfile(member) if member.isfile() else None,
                        )
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def read_result(raw: bytes, build_id: str) -> dict:
    where = f"CodeBuild build {build_id}: result.json"
    try:
        document = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise RemoteBuildError(f"{where} is not JSON: {error}") from None
    if (
        not isinstance(document, dict)
        or document.get("schemaVersion") != RESULT_SCHEMA_VERSION
    ):
        raise RemoteBuildError(
            f"{where} is not a schemaVersion {RESULT_SCHEMA_VERSION} result"
        )
    if not _HEX64.match(str(document.get("tarSha256", ""))):
        raise RemoteBuildError(f"{where}: tarSha256 is not 64 hex digits")
    size = document.get("tarBytes")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise RemoteBuildError(f"{where}: tarBytes {size!r} is not a positive integer")
    return document


def verify_download(path: Path, result: dict, build_id: str) -> None:
    """Refuse a downloaded tarball whose bytes are not the ones the build reported."""
    size = Path(path).stat().st_size
    if size != result["tarBytes"]:
        raise RemoteBuildError(
            f"CodeBuild build {build_id}: the downloaded image is {size} bytes, and the "
            f"build reported {result['tarBytes']}"
        )
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    if hasher.hexdigest() != result["tarSha256"]:
        raise RemoteBuildError(
            f"CodeBuild build {build_id}: the downloaded image does not hash to the "
            "SHA-256 the build reported"
        )


def resolve_mode(
    value: str | None = None, environ: Mapping[str, str] | None = None
) -> str:
    """The image builder mode: ``value``, else ``LMA_IMAGE_BUILDER``, else ``auto``."""
    environ = os.environ if environ is None else environ
    mode = (value or environ.get(MODE_VARIABLE) or "auto").strip().lower()
    if mode not in MODES:
        raise RemoteBuildError(
            f"image builder {mode!r} is not one of {', '.join(MODES)} (set by "
            f"--image-builder or {MODE_VARIABLE})"
        )
    return mode


class CodeBuildImageBuilder:
    """Builds one image at a time in CodeBuild; an ``images.TarBuilder``."""

    def __init__(
        self,
        region: str,
        bucket: str,
        *,
        session: Any = None,
        clients: Mapping[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
        log: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = POLL_SECONDS,
    ):
        environ = os.environ if environ is None else environ
        self.region = region
        self.bucket = bucket
        self.name = (environ.get(NAME_VARIABLE) or DEFAULT_NAME).strip()
        if not _NAME.match(self.name):
            raise RemoteBuildError(
                f"{NAME_VARIABLE} {self.name!r} must start with a letter and hold at most "
                "40 letters, digits, '-' or '_'"
            )
        self.compute_type = (
            environ.get(COMPUTE_VARIABLE) or DEFAULT_COMPUTE_TYPE
        ).strip()
        managed = (environ.get(ROLE_VARIABLE) or "").strip()
        if managed and not _ROLE_ARN.match(managed):
            raise RemoteBuildError(
                f"{ROLE_VARIABLE} {managed!r} is not an IAM role ARN"
            )
        self.managed_role_arn = managed or None
        boundary = (environ.get(BOUNDARY_VARIABLE) or "").strip()
        if boundary and not _POLICY_ARN.match(boundary):
            raise RemoteBuildError(
                f"{BOUNDARY_VARIABLE} {boundary!r} is not an IAM managed policy ARN"
            )
        self.permissions_boundary = boundary or None
        self._session = session
        self._clients = dict(clients or {})
        self.log = log
        self._sleep = sleep
        self._clock = clock
        self._poll = poll_seconds
        self._ready = False
        self._identity: tuple | None = None

    # ------------------------------------------------------------------ names

    @property
    def role_name(self) -> str:
        return f"{self.name}-{self.region}"

    @property
    def log_group(self) -> str:
        return f"/aws/codebuild/{self.name}"

    def _client(self, service: str) -> Any:
        if service not in self._clients:
            import boto3

            session = self._session or boto3.session.Session(region_name=self.region)
            self._clients[service] = session.client(service, region_name=self.region)
        return self._clients[service]

    def _account(self) -> tuple:
        if self._identity is None:
            parts = self._client("sts").get_caller_identity()["Arn"].split(":")
            self._identity = (parts[4], parts[1])
        return self._identity

    def _arn(self, service: str, resource: str) -> str:
        account, partition = self._account()
        return f"arn:{partition}:{service}:{self.region}:{account}:{resource}"

    @property
    def project_arn(self) -> str:
        return self._arn("codebuild", f"project/{self.name}")

    def _tags(self) -> dict:
        return {TAG_KEY: self.name, "lma:created-by": "lma-publish"}

    def _owned(self, tags: Mapping[str, str], what: str) -> bool:
        if tags.get(TAG_KEY) == self.name:
            return True
        raise RemoteBuildError(
            f"{what} already exists and was not created by the remote image builder (it "
            f"has no {TAG_KEY}={self.name} tag), so it is left alone. Choose another name "
            f"with {NAME_VARIABLE}, or remove it"
        )

    def _denied(self, error: Exception, doing: str) -> RemoteBuildError:
        if _error_code(error) in (
            "AccessDenied",
            "AccessDeniedException",
            "UnauthorizedOperation",
        ):
            return RemoteBuildError(
                f"the remote image builder could not {doing}: {error}. Building the "
                "container images in CodeBuild needs, in the publishing account: "
                f"{PUBLISHER_PERMISSIONS}. Grant them, or publish from a host with Docker "
                "and buildx"
            )
        return RemoteBuildError(f"the remote image builder could not {doing}: {error}")

    # ------------------------------------------------------------- policies

    def trust_policy(self) -> dict:
        account, _ = self._account()
        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "codebuild.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                    "Condition": {
                        "StringEquals": {"aws:SourceAccount": account},
                        "ArnLike": {"aws:SourceArn": self.project_arn},
                    },
                }
            ],
        }

    def logs_policy(self) -> dict:
        group = self._arn("logs", f"log-group:{self.log_group}")
        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                    "Resource": [group, f"{group}:*"],
                }
            ],
        }

    def staging_policy_name(self) -> str:
        return "staging-" + hashlib.sha256(self.bucket.encode()).hexdigest()[:16]

    def staging_policy(self) -> dict:
        _, partition = self._account()
        objects = f"arn:{partition}:s3:::{self.bucket}/{STAGING_PREFIX}"
        return {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": "s3:GetObject",
                    "Resource": f"{objects}/*/input/*",
                },
                {
                    "Effect": "Allow",
                    "Action": "s3:PutObject",
                    "Resource": f"{objects}/*/output/*",
                },
            ],
        }

    def project_definition(self, role_arn: str) -> dict:
        return {
            "name": self.name,
            "description": (
                "Builds one container image for lma publish on a host with no Docker "
                "(remote image builder). Created and reused by the publish; safe to delete."
            ),
            "source": {"type": "NO_SOURCE", "buildspec": BUILDSPEC},
            "artifacts": {"type": "NO_ARTIFACTS"},
            "environment": {
                "type": "LINUX_CONTAINER",
                "image": BUILD_IMAGE,
                "computeType": self.compute_type,
                "privilegedMode": True,
                "imagePullCredentialsType": "CODEBUILD",
            },
            "serviceRole": role_arn,
            "timeoutInMinutes": BUILD_TIMEOUT_MINUTES,
            "queuedTimeoutInMinutes": QUEUED_TIMEOUT_MINUTES,
            "logsConfig": {
                "cloudWatchLogs": {"status": "ENABLED", "groupName": self.log_group},
                "s3Logs": {"status": "DISABLED"},
            },
        }

    # ---------------------------------------------------------------- ensure

    def ensure(self) -> None:
        """Create or update the log group, role and project; once per publish."""
        if self._ready:
            return
        self._ensure_log_group()
        role_arn = self.managed_role_arn or self._ensure_role()
        self._ensure_project(role_arn)
        self._ready = True

    def _ensure_log_group(self) -> None:
        from botocore.exceptions import ClientError

        logs = self._client("logs")
        try:
            logs.create_log_group(logGroupName=self.log_group, tags=self._tags())
            self.log(f"  remote image builder: created log group {self.log_group}")
        except ClientError as error:
            if _error_code(error) != "ResourceAlreadyExistsException":
                raise self._denied(
                    error, f"create log group {self.log_group}"
                ) from None
            try:
                tags = logs.list_tags_for_resource(
                    resourceArn=self._arn("logs", f"log-group:{self.log_group}")
                ).get("tags", {})
            except ClientError as inner:
                raise self._denied(
                    inner, f"read the tags of {self.log_group}"
                ) from None
            self._owned(tags, f"the log group {self.log_group}")
        try:
            logs.put_retention_policy(
                logGroupName=self.log_group, retentionInDays=LOG_RETENTION_DAYS
            )
        except ClientError as error:
            raise self._denied(
                error, f"set the retention of {self.log_group}"
            ) from None

    def _existing_role(self) -> dict | None:
        from botocore.exceptions import ClientError

        try:
            role = self._client("iam").get_role(RoleName=self.role_name)["Role"]
        except ClientError as error:
            if _error_code(error) == "NoSuchEntity":
                return None
            raise self._denied(error, f"read the IAM role {self.role_name}") from None
        self._owned(
            {t["Key"]: t["Value"] for t in role.get("Tags", [])},
            f"the IAM role {self.role_name}",
        )
        return role

    def _ensure_role(self) -> str:
        from botocore.exceptions import ClientError

        iam = self._client("iam")
        trust = json.dumps(self.trust_policy())
        role = self._existing_role()
        if role is None:
            try:
                role = iam.create_role(
                    RoleName=self.role_name,
                    AssumeRolePolicyDocument=trust,
                    Description=(
                        f"Service role of the lma publish remote image builder (CodeBuild "
                        f"project {self.name}): its own log group and staging prefix only"
                    ),
                    MaxSessionDuration=3600,
                    Tags=[{"Key": k, "Value": v} for k, v in self._tags().items()],
                    **(
                        {"PermissionsBoundary": self.permissions_boundary}
                        if self.permissions_boundary
                        else {}
                    ),
                )["Role"]
                self.log(f"  remote image builder: created IAM role {self.role_name}")
            except ClientError as error:
                if _error_code(error) != "EntityAlreadyExists":
                    raise self._denied(
                        error, f"create the IAM role {self.role_name}"
                    ) from None
                role = self._existing_role()
                if role is None:
                    raise self._denied(
                        error, f"create the IAM role {self.role_name}"
                    ) from None
        try:
            iam.update_assume_role_policy(RoleName=self.role_name, PolicyDocument=trust)
            iam.put_role_policy(
                RoleName=self.role_name,
                PolicyName="logs",
                PolicyDocument=json.dumps(self.logs_policy()),
            )
            iam.put_role_policy(
                RoleName=self.role_name,
                PolicyName=self.staging_policy_name(),
                PolicyDocument=json.dumps(self.staging_policy()),
            )
        except ClientError as error:
            raise self._denied(error, f"set the policies of {self.role_name}") from None
        return role["Arn"]

    def _project_is_ours(self) -> bool:
        from botocore.exceptions import ClientError

        try:
            found = (
                self._client("codebuild")
                .batch_get_projects(names=[self.name])
                .get("projects", [])
            )
        except ClientError as error:
            raise self._denied(
                error, f"read the CodeBuild project {self.name}"
            ) from None
        if not found:
            return False
        return self._owned(
            {t["key"]: t["value"] for t in found[0].get("tags", [])},
            f"the CodeBuild project {self.name}",
        )

    def _ensure_project(self, role_arn: str) -> None:
        from botocore.exceptions import ClientError

        codebuild = self._client("codebuild")
        definition = self.project_definition(role_arn)
        if self._project_is_ours():
            try:
                codebuild.update_project(**definition)
            except ClientError as error:
                raise self._denied(
                    error, f"update the CodeBuild project {self.name}"
                ) from None
            return
        tags = [{"key": k, "value": v} for k, v in self._tags().items()]
        for attempt in range(ROLE_PROPAGATION_ATTEMPTS):
            try:
                codebuild.create_project(**definition, tags=tags)
                self.log(
                    f"  remote image builder: created CodeBuild project {self.name}"
                )
                return
            except ClientError as error:
                # A role created moments ago is not yet assumable by CodeBuild.
                propagating = (
                    _error_code(error) == "InvalidInputException"
                    and "role" in str(error).lower()
                )
                if not propagating or attempt == ROLE_PROPAGATION_ATTEMPTS - 1:
                    raise self._denied(
                        error, f"create the CodeBuild project {self.name}"
                    ) from None
                self._sleep(ROLE_PROPAGATION_SECONDS)

    # ----------------------------------------------------------------- build

    def __call__(
        self, spec: image_build.ImageSpec, tar_path: Path, no_cache: bool
    ) -> None:
        """Build ``spec`` in CodeBuild and write its OCI tarball to ``tar_path``.

        While the build runs, SIGTERM (a CI job's script timeout) is turned into an
        exception, so the build is stopped and its staged objects are deleted as on
        any other failure.
        """
        if threading.current_thread() is not threading.main_thread():
            return self._build(spec, tar_path, no_cache)

        def terminated(_signum: int, _frame: Any) -> None:
            raise _Terminated

        previous = signal.signal(signal.SIGTERM, terminated)
        try:
            return self._build(spec, tar_path, no_cache)
        except _Terminated:
            # The build was stopped and its objects deleted by _build's cleanup.
            # End the publish, as SIGTERM would have, rather than let a caller
            # carry on with the next stack.
            self.log(
                f"  remote image builder: terminated while {spec.key} was building"
            )
            raise SystemExit(128 + signal.SIGTERM) from None
        finally:
            signal.signal(signal.SIGTERM, previous)

    def _build(
        self, spec: image_build.ImageSpec, tar_path: Path, no_cache: bool
    ) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        self.ensure()
        token = (
            re.sub(r"[^A-Za-z0-9-]+", "-", spec.key).strip("-")[:40]
            + "-"
            + secrets.token_hex(16)
        )
        base = f"{STAGING_PREFIX}/{token}"
        input_key = f"{base}/input/build-input.tar.gz"
        output_prefix = f"{base}/output"
        staged = [
            input_key,
            f"{output_prefix}/image.oci.tar",
            f"{output_prefix}/result.json",
        ]
        build_id = None
        finished = False
        try:
            with tempfile.TemporaryDirectory(dir=Path(tar_path).parent) as scratch:
                staged_input = Path(scratch) / "build-input.tar.gz"
                input_sha = stage_input(spec, no_cache, staged_input)
                self.log(
                    f"  remote image builder: uploading {staged_input.stat().st_size / 1e6:.1f} MB "
                    f"of build input for {spec.key} to s3://{self.bucket}/{input_key}"
                )
                try:
                    self._client("s3").upload_file(
                        str(staged_input), self.bucket, input_key
                    )
                except (ClientError, BotoCoreError) as error:
                    raise self._denied(
                        error, f"upload the build input to {input_key}"
                    ) from None
            build_id = self._start(input_key, input_sha, output_prefix)
            self.log(
                f"  remote image builder: CodeBuild build {build_id} started for {spec.key} "
                f"({self.compute_type})"
            )
            build, tail = self._wait(build_id, spec.key)
            finished = True
            if build.get("buildStatus") != "SUCCEEDED":
                raise RemoteBuildError(_failure(build, spec.key, tail, self.log_group))
            self._collect(build_id, output_prefix, Path(tar_path))
        finally:
            if build_id and not finished:
                try:
                    self._client("codebuild").stop_build(id=build_id)
                    self.log(
                        f"  remote image builder: stopped CodeBuild build {build_id}"
                    )
                except (ClientError, BotoCoreError) as error:
                    self.log(
                        f"  remote image builder: could not stop CodeBuild build {build_id}; "
                        f"stop it with `aws codebuild stop-build --id {build_id}`: {error}"
                    )
            self._delete_staged(staged)

    def _start(self, input_key: str, input_sha: str, output_prefix: str) -> str:
        from botocore.exceptions import ClientError

        environment = [
            ("LMA_INPUT_URI", f"s3://{self.bucket}/{input_key}"),
            ("LMA_INPUT_SHA256", input_sha),
            ("LMA_OUTPUT_URI", f"s3://{self.bucket}/{output_prefix}"),
        ]
        try:
            started = self._client("codebuild").start_build(
                projectName=self.name,
                environmentVariablesOverride=[
                    {"name": n, "value": v, "type": "PLAINTEXT"} for n, v in environment
                ],
            )
        except ClientError as error:
            raise self._denied(error, f"start a build of {self.name}") from None
        return started["build"]["id"]

    def _wait(self, build_id: str, key: str) -> tuple:
        from botocore.exceptions import ClientError

        codebuild = self._client("codebuild")
        deadline = (
            self._clock() + (BUILD_TIMEOUT_MINUTES + QUEUED_TIMEOUT_MINUTES + 10) * 60
        )
        tail: collections.deque = collections.deque(maxlen=LOG_TAIL_LINES)
        cursor: dict = {}
        while True:
            try:
                builds = codebuild.batch_get_builds(ids=[build_id]).get("builds", [])
            except ClientError as error:
                raise self._denied(error, f"read CodeBuild build {build_id}") from None
            if not builds:
                raise RemoteBuildError(
                    f"CodeBuild build {build_id} of {key} is not found"
                )
            build = builds[0]
            self._tail_logs(build, cursor, tail, key)
            if build.get("buildComplete"):
                break
            if self._clock() > deadline:
                raise RemoteBuildError(
                    f"CodeBuild build {build_id} of {key} did not finish in time"
                )
            self._sleep(self._poll)
        self._tail_logs(build, cursor, tail, key)
        return build, tail

    def _tail_logs(
        self, build: dict, cursor: dict, tail: collections.deque, key: str
    ) -> None:
        """Print the build's new log lines; quiet until the stream exists."""
        from botocore.exceptions import ClientError

        stream = (build.get("logs") or {}).get("streamName")
        group = (build.get("logs") or {}).get("groupName") or self.log_group
        if not stream:
            return
        seen: set = cursor.setdefault("seen", set())
        start = max(0, int(cursor.get("timestamp", 0)) - LOG_OVERLAP_MS)
        try:
            pages = (
                self._client("logs")
                .get_paginator("filter_log_events")
                .paginate(logGroupName=group, logStreamNames=[stream], startTime=start)
            )
            for page in pages:
                for event in page.get("events", []):
                    if event.get("eventId") in seen:
                        continue
                    seen.add(event.get("eventId"))
                    cursor["timestamp"] = max(
                        int(cursor.get("timestamp", 0)),
                        int(event.get("timestamp") or 0),
                    )
                    for line in str(event.get("message", "")).rstrip("\n").splitlines():
                        tail.append(line)
                        self.log(f"  [codebuild {key}] {line}")
        except ClientError as error:
            if _error_code(error) != "ResourceNotFoundException" and not cursor.get(
                "warned"
            ):
                cursor["warned"] = True
                self.log(f"  remote image builder: cannot read the build log: {error}")

    def _collect(self, build_id: str, output_prefix: str, tar_path: Path) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        s3 = self._client("s3")
        try:
            raw = s3.get_object(Bucket=self.bucket, Key=f"{output_prefix}/result.json")[
                "Body"
            ].read()
        except ClientError as error:
            raise RemoteBuildError(
                f"CodeBuild build {build_id} succeeded but its result.json cannot be read: {error}"
            ) from None
        result = read_result(raw, build_id)
        self.log(
            f"  remote image builder: downloading {result['tarBytes'] / 1e6:.1f} MB from build {build_id}"
        )
        try:
            s3.download_file(
                self.bucket, f"{output_prefix}/image.oci.tar", str(tar_path)
            )
        except (ClientError, BotoCoreError) as error:
            raise RemoteBuildError(
                f"CodeBuild build {build_id} succeeded but its image cannot be downloaded: {error}"
            ) from None
        verify_download(tar_path, result, build_id)

    def _delete_staged(self, keys: list) -> None:
        """Delete the staged objects; a failure never hides the build's own outcome."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            self._client("s3").delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True},
            )
        except (ClientError, BotoCoreError) as error:
            self.log(
                f"  remote image builder: could not delete staged objects under "
                f"s3://{self.bucket}/{STAGING_PREFIX}/: {error}"
            )


def _failure(build: dict, key: str, tail: collections.deque, group: str) -> str:
    failed = [
        phase
        for phase in build.get("phases", [])
        if phase.get("phaseStatus") not in (None, "SUCCEEDED")
    ]
    where = failed[0].get("phaseType", "?") if failed else "?"
    stream = (build.get("logs") or {}).get("streamName", "")
    shown = "\n".join(tail) or "(no log lines)"
    return (
        f"the remote build of {key} (CodeBuild build {build.get('id')}) ended "
        f"{build.get('buildStatus')} in phase {where}. Last lines of its log:\n{shown}\n"
        f"The whole log is in log group {group}, stream {stream}"
    )


def tar_builder_for(
    mode: str,
    *,
    region: str,
    bucket: str,
    local_problem: str | None,
    docker_installed: bool = True,
    log: Callable[[str], None] = print,
    **options: Any,
) -> Callable | None:
    """The tar builder ``images.build_images`` should use: ``None`` means local Docker.

    ``local_problem`` says why local Docker cannot build (``None`` when it can), and
    ``docker_installed`` whether the ``docker`` command exists at all. ``auto`` builds
    locally when it can, and in CodeBuild only on a host with no Docker installed: a
    Docker that is installed but stopped, or lacks buildx, is an error to fix rather
    than a reason to create AWS resources. ``local`` refuses any host that cannot
    build; ``remote`` always uses CodeBuild.
    """
    if mode == "remote":
        return CodeBuildImageBuilder(region, bucket, log=log, **options)
    if not local_problem:
        return None
    if mode == "auto" and not docker_installed:
        log(
            f"  {local_problem} Building the container images in AWS CodeBuild instead."
        )
        return CodeBuildImageBuilder(region, bucket, log=log, **options)
    raise RemoteBuildError(
        f"{local_problem} Fix Docker, or set {MODE_VARIABLE}=remote (or --image-builder "
        "remote) to build the images in AWS CodeBuild in the publishing account"
    )


__all__ = [
    "BUILDSPEC",
    "DEFAULT_NAME",
    "MODES",
    "MODE_VARIABLE",
    "CodeBuildImageBuilder",
    "RemoteBuildError",
    "read_result",
    "resolve_mode",
    "run_script",
    "stage_input",
    "tar_builder_for",
    "verify_download",
]
