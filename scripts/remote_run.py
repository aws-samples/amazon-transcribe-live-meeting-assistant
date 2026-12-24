#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Run CPU-heavy LMA work on CodeBuild in a development account instead of on this host.

A port of the IDP repository's remote gate runner (``scripts/remote_gate.py`` there),
extended with a deploy mode. ``scripts/ci/cfn/remote-runner.yml`` deploys two
CodeBuild projects; ``docs/remote-runner.md`` describes the design, the measurements
and how broad the deploy project's role is.

* **gate** (``run``; ``make remote TARGET=...``) runs a make target or any command
  from this working tree with no AWS credentials in its environment, as GitHub CI
  does: test suites, lint, ``make docker-build-check*``.
* **deploy** (``deploy``; ``make remote-deploy STACK=... PREFIX=...``) runs
  ``lma deploy --from-code .`` (or, after ``--``, any command such as ``lma publish``
  or ``./publish.sh``) with a role that can deploy LMA stacks in that account. By
  default the remote build ends once CloudFormation has accepted the stack
  operation, and this client waits for the stack from here, so the CodeBuild meter
  does not run through the 35-40 minute CloudFormation phase.

What a run does:

1. **Packages the working tree**: the files ``git ls-files`` lists that are present,
   plus untracked files git does not ignore, as a deterministic tarball. Paths under
   ``.git``, ``.venv``, ``.aws-sam`` or any ``node_modules`` are never packaged.
   Every path HEAD or the index holds that is not uploaded is recorded and removed
   on the remote side, so the remote working tree holds exactly the uploaded files.
2. **Packages the history the remote cannot fetch**: a git bundle of the commits
   reachable from HEAD and not from ``upstream_ref`` (``github/develop``).
3. **Uploads** both with ``meta.json`` (HEAD, branch, mode, Region, the command) as
   one zip under ``sources/<run id>/`` and **starts a build** on the mode's project.
4. **Streams the build log** to stdout, then **downloads the result files** into
   ``scratch/remote-runs/<run id>/`` (``scratch/`` is ignored by git, so a later run
   does not upload them).
5. **Exits with the command's exit code**, read from the run's ``exit_code`` file.
   With no such file there is no verdict, and the client says so and exits 2
   (configuration), 123 (the client failed), 124 (timed out), 125 (the command did
   not run to completion) or 130 (stopped or interrupted). A deploy that waits
   locally exits 0 only when the stack ends in ``CREATE_COMPLETE`` or
   ``UPDATE_COMPLETE``, and 1 when it ends in any other state.

Credentials come from the ``default`` profile; the client removes the ambient
``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY``/``AWS_SESSION_TOKEN`` first, and
refuses to run unless ``sts get-caller-identity`` returns the configured account.

Usage::

    python3 scripts/remote_run.py configure --account <id> --region us-west-2
    make remote TARGET="test-ui"
    python3 scripts/remote_run.py run -- python3 -m pytest scripts/ci -q
    make remote-deploy STACK=LMA-Dev PREFIX=lma-dev [ADMIN_EMAIL=you@example.com]
    python3 scripts/remote_run.py deploy -- lma publish --bucket-basename b --prefix p --region us-west-2
    python3 scripts/remote_run.py package --output scratch/tree.tar.gz   # inspect only
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import secrets
import shlex
import signal
import stat
import subprocess  # noqa: S404 - fixed git argv lists, no shell
import sys
import tarfile
import tempfile
import time
import traceback
import zipfile
from dataclasses import MISSING, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

DEFAULT_CONFIG = Path.home() / ".config" / "lma-remote-runner" / "config.json"
BUILD_SCRIPT = Path(__file__).resolve().parent / "ci" / "remote_runner_build.sh"
DEFAULT_STACK = "lma-remote-runner"
DEFAULT_PROFILE = "default"
DEFAULT_UPSTREAM_REF = "github/develop"
DEFAULT_TIMEOUT_MINUTES = 120
#: The deploy project's own timeout; a --remote-wait deploy runs through the stack.
DEFAULT_DEPLOY_TIMEOUT_MINUTES = 180
#: Queueing allowed by the projects (QueuedTimeoutInMinutes) plus the log tail.
DEADLINE_MARGIN_MINUTES = 30 + 15
#: The client's own limit on waiting for a stack after a deploy build ends.
DEFAULT_STACK_WAIT_MINUTES = 120
#: The largest tarball a run uploads. A tree past this almost always holds a build
#: output git does not know to ignore; ``package`` shows what it is.
MAX_TARBALL_BYTES = 1024 * 1024 * 1024
#: Where downloaded results go, relative to the repository root.
RESULTS_DIR = Path("scratch") / "remote-runs"

#: Path components never put in the tarball, whatever git reports. Matched against
#: whole components at any depth, never as a prefix.
NEVER_PACKAGED_PARTS = frozenset({".git", ".venv", ".aws-sam", "node_modules"})

#: Credential variables that outrank a named profile in boto3.
AMBIENT_CREDENTIALS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)

MODES = ("gate", "deploy")

COMPUTE_TYPES = (
    "BUILD_GENERAL1_MEDIUM",
    "BUILD_GENERAL1_LARGE",
    "BUILD_GENERAL1_XLARGE",
    "BUILD_GENERAL1_2XLARGE",
)

EXIT_CONFIG = 2
EXIT_CLIENT_ERROR = 123
EXIT_TIMEOUT = 124
EXIT_REMOTE_SETUP = 125
EXIT_INTERRUPTED = 130

#: The client's exit code for a build that ended without recording the command's
#: exit code, by the build's final status. Anything else without one is 125.
NO_VERDICT_EXIT = {"TIMED_OUT": EXIT_TIMEOUT, "STOPPED": EXIT_INTERRUPTED}

#: The artifact name the build's results are uploaded under.
ARTIFACT_NAME = "results"

#: How long a build must sit in QUEUED before the client says it is queued.
QUEUE_REPORT_SECONDS = 30.0

TERMINAL_STATUSES = {"SUCCEEDED", "FAILED", "FAULT", "TIMED_OUT", "STOPPED"}

#: Stack states a deploy may end in and still count as a success.
STACK_SUCCESS = {"CREATE_COMPLETE", "UPDATE_COMPLETE"}


class RemoteRunError(Exception):
    """A problem that stops the run before a verdict exists."""


# --------------------------------------------------------------------- packaging


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _git_z(repo: Path, *args: str) -> list[str]:
    return [p for p in _git(repo, *args, "-z").split("\0") if p]


def repo_root(start: Path) -> Path:
    try:
        return Path(_git(start, "rev-parse", "--show-toplevel").strip())
    except subprocess.CalledProcessError as error:
        raise RemoteRunError(f"{start} is not inside a git working tree") from error


def _never_packaged(rel: str) -> bool:
    return any(part in NEVER_PACKAGED_PARTS for part in PurePosixPath(rel).parts)


@dataclass
class TreeListing:
    """The files a run uploads, and the tracked files that are missing."""

    files: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)


def list_tree(repo: Path) -> TreeListing:
    """``git ls-files`` that are present, plus untracked files git does not ignore.

    ``deleted`` is every path HEAD or the index holds that is not uploaded: a file
    removed from the working tree, a file removed with ``git rm``, and the old name
    of a ``git mv``. The remote side checks HEAD out and then removes these, so its
    tree holds exactly the uploaded files. Reading only the index here would miss
    the staged cases, because ``git ls-files`` no longer lists them while HEAD does.
    """
    tracked = set(_git_z(repo, "ls-files"))
    untracked = set(_git_z(repo, "ls-files", "--others", "--exclude-standard"))
    in_head = set(_git_z(repo, "ls-tree", "-r", "--name-only", "HEAD"))
    listing = TreeListing()
    for rel in sorted(tracked | untracked):
        if _never_packaged(rel):
            continue
        path = repo / rel
        if not os.path.lexists(path):
            continue
        if path.is_dir() and not path.is_symlink():
            # A gitlink (submodule) or a nested repository: nothing to copy.
            continue
        listing.files.append(rel)
        if rel in untracked:
            listing.untracked.append(rel)
    uploaded = set(listing.files)
    for rel in sorted((in_head | tracked) - uploaded):
        path = repo / rel
        if _never_packaged(rel) or (path.is_dir() and not path.is_symlink()):
            continue
        listing.deleted.append(rel)
    return listing


def build_tarball(repo: Path, files: Iterable[str], mtime: int) -> bytes:
    """A gzipped tar of ``files``, byte-identical for an identical tree.

    Every member gets owner 0:0 with no names, mode 0755 or 0644 by the executable
    bit, and ``mtime``; the gzip header carries no name and no timestamp. The
    remote side extracts with ``--touch``, so the mtime recorded here only has to
    be stable, not meaningful.
    """
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for rel in sorted(files):
            path = repo / rel
            info = tarfile.TarInfo(rel)
            info.mtime = mtime
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                info.type = tarfile.SYMTYPE
                info.linkname = os.readlink(path)
                info.mode = 0o777
                tar.addfile(info)
                continue
            info.mode = 0o755 if st.st_mode & stat.S_IXUSR else 0o644
            data = path.read_bytes()
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    compressed = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=compressed, mtime=0) as gz:
        gz.write(raw.getvalue())
    return compressed.getvalue()


@dataclass
class Package:
    tarball: bytes
    bundle: bytes | None
    meta: dict[str, Any]


def _ref_exists(repo: Path, ref: str) -> bool:
    return (
        subprocess.run(  # noqa: S603 - fixed argv
            [
                "git",
                "-C",
                str(repo),
                "rev-parse",
                "--verify",
                "--quiet",
                f"{ref}^{{commit}}",
            ],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def history_bundle(repo: Path, upstream_ref: str) -> bytes | None:
    """The commits reachable from HEAD and not from ``upstream_ref``, or None."""
    if not _ref_exists(repo, upstream_ref):
        raise RemoteRunError(
            f"{upstream_ref} does not exist in {repo}; the remote clones the public "
            "repository and needs a ref it also has. Run `git fetch github develop`, "
            "or pass --upstream-ref <a ref the public repository has>."
        )
    is_ancestor = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", "HEAD", upstream_ref],
        capture_output=True,
        check=False,
    )
    if is_ancestor.returncode == 0:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "history.bundle"
        subprocess.run(  # noqa: S603 - fixed argv
            [
                "git",
                "-C",
                str(repo),
                "bundle",
                "create",
                "--quiet",
                str(target),
                "HEAD",
                "--not",
                upstream_ref,
            ],
            check=True,
            capture_output=True,
        )
        return target.read_bytes()


def make_package(
    repo: Path,
    argv: list[str],
    env: dict[str, str],
    upstream_ref: str,
    mode: str = "gate",
    region: str = "",
) -> Package:
    listing = list_tree(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    branch = subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", str(repo), "symbolic-ref", "--short", "-q", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    commit_time = int(_git(repo, "log", "-1", "--format=%ct", "HEAD").strip())
    dirty = bool(_git(repo, "status", "--porcelain").strip())
    tarball = build_tarball(repo, listing.files, commit_time)
    if len(tarball) > MAX_TARBALL_BYTES:
        raise RemoteRunError(
            f"the working tree packs to {len(tarball) / 2**20:.0f} MiB, over the "
            f"{MAX_TARBALL_BYTES / 2**20:.0f} MiB limit; run `remote_run.py package` "
            "and look for an unignored build output"
        )
    meta = {
        "head": head,
        "branch": branch,
        "dirty": dirty,
        "argv": argv,
        "env": env,
        "deleted": listing.deleted,
        "untracked": listing.untracked,
        "file_count": len(listing.files),
        "upstream_ref": upstream_ref,
        "mode": mode,
        "region": region,
    }
    return Package(tarball, history_bundle(repo, upstream_ref), meta)


def source_zip(package: Package, build_script: Path = BUILD_SCRIPT) -> bytes:
    """The upload: the tree, its history, its metadata, and the build script.

    The build script is this client's copy, so a tree that predates it (an older
    branch, or a checkout of a release) runs the same way as a current one.
    """
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("meta.json", json.dumps(package.meta, indent=2, sort_keys=True))
        zf.writestr("remote_runner_build.sh", build_script.read_bytes())
        zf.writestr("worktree.tar.gz", package.tarball)
        if package.bundle is not None:
            zf.writestr("history.bundle", package.bundle)
    return out.getvalue()


# ------------------------------------------------------------------ configuration


@dataclass(frozen=True)
class Config:
    account: str
    region: str
    gate_project: str
    deploy_project: str
    bucket: str
    log_group: str
    profile: str = DEFAULT_PROFILE
    upstream_ref: str = DEFAULT_UPSTREAM_REF

    @classmethod
    def load(cls, path: Path) -> Config:
        if not path.is_file():
            raise RemoteRunError(
                f"no configuration at {path}; run `python3 scripts/remote_run.py "
                "configure --account <dev account id> --region <region>` once"
            )
        data = json.loads(path.read_text(encoding="utf-8"))
        missing = [
            k for k, f in cls.__dataclass_fields__.items() if k not in data and f.default is MISSING
        ]
        if missing:
            raise RemoteRunError(
                f"{path} lacks {', '.join(missing)}; run `remote_run.py configure` again"
            )
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})

    def project_for(self, mode: str) -> str:
        return self.deploy_project if mode == "deploy" else self.gate_project


def _session(profile: str, region: str) -> Any:
    import boto3  # noqa: PLC0415 - only the commands that call AWS need it

    for name in AMBIENT_CREDENTIALS:
        os.environ.pop(name, None)
    return boto3.Session(profile_name=profile, region_name=region)


def check_account(sts: Any, expected: str) -> None:
    actual = sts.get_caller_identity()["Account"]
    if actual != expected:
        raise RemoteRunError(
            f"the credentials are for account {actual}, not the configured "
            f"account {expected}; refusing to run"
        )


# -------------------------------------------------------------------------- run


@dataclass
class Clients:
    s3: Any
    codebuild: Any
    logs: Any
    sts: Any
    cloudformation: Any = None


def _write_stdout(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    sys.stdout.flush()


def _write_stderr(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def new_run_id(head: str) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return f"{stamp}-{head[:10]}-{secrets.token_hex(3)}"


def stream_logs(
    clients: Clients,
    config: Config,
    build_id: str,
    deadline: float,
    out: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = 5.0,
) -> dict[str, Any]:
    """Print the build's log as it arrives; the final build record.

    Raises :class:`TimeoutError` at ``deadline``. After the build ends the log is
    read until two consecutive reads return nothing, because CloudWatch delivers
    the last lines a few seconds after CodeBuild reports the status.
    """
    token: str | None = None
    stream: str | None = None
    quiet_reads_after_end = 0
    reported_queue = False
    queued_since: float | None = None
    build: dict[str, Any] = {}
    while True:
        build = clients.codebuild.batch_get_builds(ids=[build_id])["builds"][0]
        # Every build passes through QUEUED for a second or so; only a build that
        # stays there is waiting behind the concurrency limit.
        if build.get("currentPhase") == "QUEUED":
            queued_since = clock() if queued_since is None else queued_since
        if (
            queued_since is not None
            and not reported_queue
            and build.get("currentPhase") == "QUEUED"
            and clock() - queued_since >= QUEUE_REPORT_SECONDS
        ):
            reported_queue = True
            out(
                "remote-runner: the build is queued behind the project's concurrent-build "
                "limit; it starts when another run ends, or fails after the queue timeout"
            )
        done = build.get("buildStatus") in TERMINAL_STATUSES
        stream = stream or build.get("logs", {}).get("streamName")
        got = 0
        if stream:
            while True:
                kwargs: dict[str, Any] = {
                    "logGroupName": config.log_group,
                    "logStreamName": stream,
                    "startFromHead": True,
                }
                if token:
                    kwargs["nextToken"] = token
                try:
                    page = clients.logs.get_log_events(**kwargs)
                except clients.logs.exceptions.ResourceNotFoundException:
                    break
                events = page.get("events", [])
                for event in events:
                    out(event["message"])
                got += len(events)
                new_token = page.get("nextForwardToken")
                if not events or new_token == token:
                    token = new_token
                    break
                token = new_token
        if done:
            quiet_reads_after_end = quiet_reads_after_end + 1 if got == 0 else 0
            if quiet_reads_after_end >= 2 or not stream:
                return build
        if clock() > deadline:
            raise TimeoutError(build_id)
        sleep(poll_seconds)


def artifacts_override(bucket: str, run_id: str) -> dict[str, str]:
    """Where the build uploads its results: ``runs/<run id>/<ARTIFACT_NAME>/``."""
    return {
        "type": "S3",
        "location": bucket,
        "path": f"runs/{run_id}",
        "name": ARTIFACT_NAME,
        "packaging": "NONE",
        "namespaceType": "NONE",
    }


def results_prefix(run_id: str) -> str:
    """The S3 prefix :func:`artifacts_override` makes CodeBuild write to."""
    override = artifacts_override("", run_id)
    return f"{override['path']}/{override['name']}/"


def download_results(clients: Clients, config: Config, run_id: str, dest: Path) -> dict[str, bytes]:
    """Every result object of the run, written under ``dest``; small ones returned.

    A key that would land outside ``dest`` (an absolute or ``..`` path) is not
    written.
    """
    prefix = results_prefix(run_id)
    small: dict[str, bytes] = {}
    paginator = clients.s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=config.bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            rel = obj["Key"][len(prefix) :]
            if not rel or rel.endswith("/"):
                continue
            target = (dest / rel).resolve()
            if dest.resolve() not in target.parents:
                continue
            body = clients.s3.get_object(Bucket=config.bucket, Key=obj["Key"])["Body"].read()
            if rel in ("exit_code", "failed_in", "phases.tsv"):
                small[rel] = body
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
    return small


def exit_code_of(small: dict[str, bytes], build: dict[str, Any]) -> int:
    """The gate's exit code, from the run's ``exit_code`` file.

    With no file there is no verdict, whatever the build's status says: a build
    that timed out is 124, one that was stopped is 130, and anything else (it
    failed before the command ran, or the upload did not happen) is 125. A
    ``SUCCEEDED`` build with no file is also 125, because only the file says the
    command ran.
    """
    raw = small.get("exit_code", b"").strip()
    if raw.isdigit():
        return int(raw)
    return NO_VERDICT_EXIT.get(build.get("buildStatus", ""), EXIT_REMOTE_SETUP)


#: The line every non-verdict exit prints, which is how a caller that sees only
#: `make`'s exit status of 2 tells a non-verdict from a failed gate.
NO_VERDICT_LINE = "this is not a verdict on the command"


def _no_verdict(err: Callable[[str], None], code: int, message: str) -> int:
    err(f"remote-runner: {message} (exit {code}); {NO_VERDICT_LINE}")
    return code


def _stop(clients: Clients, build_id: str, err: Callable[[str], None]) -> None:
    try:
        clients.codebuild.stop_build(id=build_id)
    except Exception as error:  # noqa: BLE001 - best effort; the caller reports
        err(f"remote-runner: could not stop {build_id}: {error}; stop it by hand")


def run(
    clients: Clients,
    config: Config,
    repo: Path,
    argv: list[str],
    env: dict[str, str],
    timeout_minutes: int,
    compute_type: str | None,
    mode: str = "gate",
    region: str = "",
    out: Callable[[str], None] | None = None,
    err: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Run ``argv`` remotely on the ``mode`` project; the command's exit code."""
    out = out or _write_stdout
    err = err or _write_stderr
    if mode not in MODES:
        raise RemoteRunError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")
    check_account(clients.sts, config.account)
    package = make_package(
        repo, argv, env, config.upstream_ref, mode=mode, region=region or config.region
    )
    run_id = new_run_id(package.meta["head"])
    body = source_zip(package)
    key = f"sources/{run_id}/source.zip"
    project = config.project_for(mode)
    err(
        f"remote-runner: {mode} run {run_id}: HEAD {package.meta['head'][:12]} "
        f"({'dirty' if package.meta['dirty'] else 'clean'}), "
        f"{package.meta['file_count']} files, {len(body) / 2**20:.1f} MiB, "
        f"$ {shlex.join(argv)}"
    )
    try:
        clients.s3.put_object(Bucket=config.bucket, Key=key, Body=body)
    except Exception as error:  # noqa: BLE001 - an upload failure is not a verdict
        return _no_verdict(
            err, EXIT_CLIENT_ERROR, f"could not upload the tree: {error}; no build started"
        )
    start: dict[str, Any] = {
        "projectName": project,
        "sourceTypeOverride": "S3",
        "sourceLocationOverride": f"{config.bucket}/{key}",
        "artifactsOverride": artifacts_override(config.bucket, run_id),
        "timeoutInMinutesOverride": timeout_minutes,
    }
    if compute_type:
        start["computeTypeOverride"] = compute_type
    try:
        build_id = clients.codebuild.start_build(**start)["build"]["id"]
    except Exception as error:  # noqa: BLE001 - a refused start is not a verdict
        return _no_verdict(err, EXIT_CLIENT_ERROR, f"could not start a build: {error}")
    err(f"remote-runner: build {build_id}")
    started = clock()
    # The build's own timeout ends it; this margin covers queueing and the log tail.
    deadline = started + (timeout_minutes + DEADLINE_MARGIN_MINUTES) * 60
    dest = repo / RESULTS_DIR / run_id
    try:
        build = stream_logs(clients, config, build_id, deadline, out, sleep=sleep, clock=clock)
        small = download_results(clients, config, run_id, dest)
    except TimeoutError:
        _stop(clients, build_id, err)
        return _no_verdict(
            err, EXIT_TIMEOUT, f"no result after {timeout_minutes} min; stopped {build_id}"
        )
    except KeyboardInterrupt:
        _stop(clients, build_id, err)
        return _no_verdict(err, EXIT_INTERRUPTED, f"interrupted; stopped {build_id}")
    except Exception as error:  # noqa: BLE001 - any AWS failure here is not a verdict
        _stop(clients, build_id, err)
        return _no_verdict(
            err, EXIT_CLIENT_ERROR, f"lost contact with {build_id}: {error}; stopped it"
        )
    code = exit_code_of(small, build)
    elapsed = clock() - started
    err(
        f"remote-runner: build {build.get('buildStatus')} on "
        f"{build.get('environment', {}).get('computeType', '?')}, "
        f"{elapsed / 60:.1f} min from start; results in {dest}"
    )
    if "exit_code" not in small:
        return _no_verdict(err, code, "the build recorded no exit code")
    return code


# ------------------------------------------------------------------ stack wait


def _stack(cfn: Any, stack_name: str) -> dict[str, Any] | None:
    try:
        return cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    except Exception as error:  # noqa: BLE001 - botocore's ClientError, by message
        if "does not exist" in str(error):
            return None
        raise


def failed_events(cfn: Any, stack_name: str, limit: int = 10, max_pages: int = 20) -> list[str]:
    """The newest ``*_FAILED`` events of the stack, oldest first, as lines.

    A rollback writes many more events than one page holds, so the pages are read
    newest first until ``limit`` failures are found or ``max_pages`` are read.
    """
    lines: list[str] = []
    token: str | None = None
    try:
        for _ in range(max_pages):
            kwargs: dict[str, Any] = {"StackName": stack_name}
            if token:
                kwargs["NextToken"] = token
            page = cfn.describe_stack_events(**kwargs)
            for event in page.get("StackEvents", []):
                if str(event.get("ResourceStatus", "")).endswith("_FAILED"):
                    lines.append(
                        f"  {event.get('LogicalResourceId')} {event.get('ResourceStatus')}: "
                        f"{event.get('ResourceStatusReason', '')}"
                    )
                if len(lines) >= limit:
                    return list(reversed(lines))
            token = page.get("NextToken")
            if not token:
                break
    except Exception:  # noqa: BLE001 - only a diagnostic
        pass
    return list(reversed(lines))


def refuse_a_busy_stack(cfn: Any, stack_name: str) -> None:
    """Refuse a deploy to a stack that already has an operation in progress.

    ``lma deploy`` without ``--wait`` answers such a stack with a hint and exit 0,
    and the stack wait would then report the other operation's outcome as this
    deploy's, so the client stops before building anything.
    """
    stack = _stack(cfn, stack_name)
    if stack is not None and stack["StackStatus"].endswith("_IN_PROGRESS"):
        raise RemoteRunError(
            f"{stack_name} is {stack['StackStatus']}; wait for that operation to end, "
            "then deploy again"
        )


def wait_for_stack(
    cfn: Any,
    stack_name: str,
    timeout_minutes: int,
    err: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_seconds: float = 30.0,
) -> int:
    """Wait until the stack leaves ``*_IN_PROGRESS``; 0 on success, 1 otherwise.

    The remote ``lma deploy`` has already started the operation (or found nothing to
    change), so a stack that is already complete counts as done.
    """
    started = clock()
    deadline = started + timeout_minutes * 60
    last = ""
    while True:
        stack = _stack(cfn, stack_name)
        if stack is None:
            err(f"remote-runner: stack {stack_name} does not exist")
            return 1
        status = stack["StackStatus"]
        if status != last:
            err(f"remote-runner: {stack_name} {status} ({(clock() - started) / 60:.1f} min)")
            last = status
        if not status.endswith("_IN_PROGRESS"):
            if status in STACK_SUCCESS:
                return 0
            for line in failed_events(cfn, stack_name):
                err(line)
            return 1
        if clock() > deadline:
            return _no_verdict(
                err,
                EXIT_TIMEOUT,
                f"{stack_name} still {status} after {timeout_minutes} min; the stack "
                "operation continues",
            )
        sleep(poll_seconds)


# -------------------------------------------------------------------------- CLI


def _parse_env(pairs: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise RemoteRunError(f"--env takes KEY=VALUE, not {pair!r}")
        env[key] = value
    return env


def command_for(target: str | None, rest: list[str]) -> list[str]:
    """The remote command: ``make <target...>`` or an explicit argv."""
    if target and rest:
        raise RemoteRunError("give --target or a command after --, not both")
    if rest:
        return rest
    if target:
        return ["make", *shlex.split(target)]
    raise RemoteRunError('nothing to run: give --target "<make target>" or a command after --')


def deploy_command(
    stack_name: str,
    region: str,
    prefix: str | None,
    admin_email: str | None,
    parameters: list[str],
    remote_wait: bool,
    extra: list[str],
) -> list[str]:
    """The ``lma deploy --from-code .`` argv a deploy run executes remotely."""
    if not stack_name:
        raise RemoteRunError("--stack-name is required (or give a command after --)")
    if stack_name == DEFAULT_STACK:
        raise RemoteRunError(f"{DEFAULT_STACK} is the runner's own stack")
    argv = ["lma", "deploy", "--from-code", ".", "--stack-name", stack_name]
    argv += ["--region", region]
    if prefix:
        argv += ["--prefix", prefix]
    if admin_email:
        argv += ["--admin-email", admin_email]
    for parameter in parameters:
        argv += ["--parameter", parameter]
    if remote_wait:
        argv.append("--wait")
    return argv + extra


def _rest(command: list[str]) -> list[str]:
    rest = list(command)
    if rest and rest[0] == "--":
        rest = rest[1:]
    return rest


def _clients(config: Config, region: str | None = None) -> Clients:
    from botocore.config import Config as BotoConfig  # noqa: PLC0415

    session = _session(config.profile, config.region)
    # Standard retry mode retries throttling and transient errors with backoff, so
    # an hour-long run does not end on one dropped poll.
    boto = BotoConfig(retries={"mode": "standard", "max_attempts": 10})
    return Clients(
        s3=session.client("s3", config=boto),
        codebuild=session.client("codebuild", config=boto),
        logs=session.client("logs", config=boto),
        sts=session.client("sts", config=boto),
        cloudformation=session.client(
            "cloudformation", region_name=region or config.region, config=boto
        ),
    )


def _load_config(args: argparse.Namespace) -> Config:
    config = Config.load(args.config)
    if getattr(args, "upstream_ref", None):
        config = Config(**{**config.__dict__, "upstream_ref": args.upstream_ref})
    return config


#: The runner's template, which ``configure --create-if-missing`` deploys.
RUNNER_TEMPLATE = Path(__file__).resolve().parent / "ci" / "cfn" / "remote-runner.yml"
#: How long ``configure --create-if-missing`` waits for the stack to be created.
CREATE_WAIT_MINUTES = 20


def ensure_runner_stack(
    cfn: Any,
    stack_name: str,
    template: Path = RUNNER_TEMPLATE,
    log: Callable[[str], None] = _write_stderr,
    wait_minutes: int = CREATE_WAIT_MINUTES,
) -> dict[str, Any]:
    """The runner stack, created from ``template`` first when it does not exist.

    An existing stack is only read, never updated: a stack that is there is used
    as it is, so a run cannot change the runner other runs depend on. A stack in a
    state other than ``CREATE_COMPLETE`` or ``UPDATE_COMPLETE`` is refused.
    """
    stack = _stack(cfn, stack_name)
    if stack is None:
        log(f"remote-runner: {stack_name} does not exist here; creating it from {template.name}")
        cfn.create_stack(
            StackName=stack_name,
            TemplateBody=template.read_text(encoding="utf-8"),
            Capabilities=["CAPABILITY_NAMED_IAM"],
            OnFailure="DELETE",
            Tags=[{"Key": "Purpose", "Value": "lma-remote-runner"}],
        )
        cfn.get_waiter("stack_create_complete").wait(
            StackName=stack_name,
            WaiterConfig={"Delay": 15, "MaxAttempts": max(1, wait_minutes * 4)},
        )
        stack = _stack(cfn, stack_name)
    status = (stack or {}).get("StackStatus", "missing")
    if status not in STACK_SUCCESS:
        raise RemoteRunError(
            f"{stack_name} is {status}; it must be CREATE_COMPLETE or UPDATE_COMPLETE"
        )
    return stack


def _configure(args: argparse.Namespace) -> int:
    session = _session(args.profile, args.region)
    sts = session.client("sts")
    account = sts.get_caller_identity()["Account"] if args.account == "auto" else args.account
    check_account(sts, account)
    cfn = session.client("cloudformation")
    if args.create_if_missing:
        stack = ensure_runner_stack(cfn, args.stack_name)
    else:
        stack = cfn.describe_stacks(StackName=args.stack_name)["Stacks"][0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    config = Config(
        account=account,
        region=args.region,
        gate_project=outputs["GateProjectName"],
        deploy_project=outputs["DeployProjectName"],
        bucket=outputs["StagingBucketName"],
        log_group=outputs["LogGroupName"],
        profile=args.profile,
        upstream_ref=args.upstream_ref,
    )
    args.config.parent.mkdir(parents=True, exist_ok=True)
    args.config.write_text(json.dumps(config.__dict__, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.config}")
    return 0


def _run(args: argparse.Namespace) -> int:
    config = _load_config(args)
    # `make remote` passes TARGET through the environment, because a make recipe
    # cannot quote a value that itself holds quotes.
    target = args.target or os.environ.get("REMOTE_RUN_TARGET") or None
    argv = command_for(target, _rest(args.command))
    return run(
        _clients(config),
        config,
        repo_root(args.repo),
        argv,
        _parse_env(args.env),
        args.timeout_minutes,
        args.compute_type,
        mode="gate",
    )


def _deploy(args: argparse.Namespace) -> int:
    config = _load_config(args)
    region = args.region or config.region
    rest = _rest(args.command)
    custom = bool(rest) and not args.stack_name
    if custom:
        argv = rest
    else:
        argv = deploy_command(
            args.stack_name,
            region,
            args.prefix,
            args.admin_email,
            args.parameter,
            args.remote_wait,
            rest,
        )
    clients = _clients(config, region)
    if not custom:
        check_account(clients.sts, config.account)
        refuse_a_busy_stack(clients.cloudformation, args.stack_name)
    code = run(
        clients,
        config,
        repo_root(args.repo),
        argv,
        _parse_env(args.env),
        args.timeout_minutes,
        args.compute_type,
        mode="deploy",
        region=region,
    )
    if code != 0 or custom or args.remote_wait or args.no_wait:
        return code
    _write_stderr(
        f"remote-runner: the build has handed {args.stack_name} to CloudFormation; "
        "waiting for it from here"
    )
    try:
        return wait_for_stack(
            clients.cloudformation, args.stack_name, args.stack_wait_minutes, _write_stderr
        )
    except KeyboardInterrupt:
        return _no_verdict(
            _write_stderr,
            EXIT_INTERRUPTED,
            f"interrupted; the {args.stack_name} stack operation continues",
        )


def _package(args: argparse.Namespace) -> int:
    repo = repo_root(args.repo)
    listing = list_tree(repo)
    head_time = int(_git(repo, "log", "-1", "--format=%ct", "HEAD").strip())
    data = build_tarball(repo, listing.files, head_time)
    args.output.write_bytes(data)
    print(
        f"{len(listing.files)} files ({len(listing.untracked)} untracked), "
        f"{len(listing.deleted)} deleted, {len(data) / 2**20:.1f} MiB -> {args.output}"
    )
    return 0


def _common_run_options(parser: argparse.ArgumentParser, timeout: int) -> None:
    parser.add_argument("--timeout-minutes", type=int, default=timeout)
    parser.add_argument(
        "--compute-type",
        choices=COMPUTE_TYPES,
        help="override the project's compute type for this run",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="set a variable in the remote command's environment (repeatable; "
        "never a credential: it is written to the staging bucket)",
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="any path in the worktree")
    parser.add_argument("--upstream-ref", help="override the configured upstream ref")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- <command...>")


def _interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("LMA_REMOTE_RUNNER_CONFIG", DEFAULT_CONFIG)),
        help=f"client configuration (default {DEFAULT_CONFIG})",
    )
    sub = parser.add_subparsers(dest="command_name", required=True)

    configure = sub.add_parser("configure", help="record the account and the stack's outputs")
    configure.add_argument(
        "--account",
        required=True,
        help="the development account id, or `auto` for the credentials' own account",
    )
    configure.add_argument(
        "--create-if-missing",
        action="store_true",
        help="create the runner stack from scripts/ci/cfn/remote-runner.yml if it does not "
        "exist (an existing stack is never updated)",
    )
    configure.add_argument("--region", required=True)
    configure.add_argument("--stack-name", default=DEFAULT_STACK)
    configure.add_argument("--profile", default=DEFAULT_PROFILE)
    configure.add_argument("--upstream-ref", default=DEFAULT_UPSTREAM_REF)
    configure.set_defaults(func=_configure)

    run_parser = sub.add_parser("run", help="gate mode: run a command remotely, no AWS credentials")
    run_parser.add_argument("--target", help="make target and arguments, e.g. 'test-ui'")
    _common_run_options(run_parser, DEFAULT_TIMEOUT_MINUTES)
    run_parser.set_defaults(func=_run)

    deploy = sub.add_parser(
        "deploy",
        help="deploy mode: lma deploy --from-code . remotely (or the command after --)",
    )
    deploy.add_argument("--stack-name", help="the LMA stack to create or update")
    deploy.add_argument("--region", help="the Region to deploy to (default: the runner's)")
    deploy.add_argument("--prefix", help="S3 key prefix for the artifacts (lma deploy --prefix)")
    deploy.add_argument("--admin-email", help="required when the stack does not exist yet")
    deploy.add_argument(
        "--parameter",
        "-p",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="a stack parameter override (repeatable)",
    )
    deploy.add_argument(
        "--remote-wait",
        action="store_true",
        help="wait for the stack inside the build (billed) instead of from here",
    )
    deploy.add_argument(
        "--no-wait",
        action="store_true",
        help="return once CloudFormation has accepted the operation",
    )
    deploy.add_argument("--stack-wait-minutes", type=int, default=DEFAULT_STACK_WAIT_MINUTES)
    _common_run_options(deploy, DEFAULT_DEPLOY_TIMEOUT_MINUTES)
    deploy.set_defaults(func=_deploy)

    package = sub.add_parser("package", help="write the tarball a run would upload, and stop")
    package.add_argument("--output", type=Path, required=True)
    package.add_argument("--repo", type=Path, default=Path.cwd())
    package.set_defaults(func=_package)

    args = parser.parse_args(argv)
    # A CI job's script timeout ends the client with SIGTERM. Raised as an
    # interrupt, it stops the build (see run) instead of leaving it running.
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        return args.func(args)
    except RemoteRunError as error:
        return _no_verdict(_write_stderr, EXIT_CONFIG, str(error))
    except Exception:  # noqa: BLE001 - exit 1 would read as a command failure
        traceback.print_exc()
        return _no_verdict(_write_stderr, EXIT_CLIENT_ERROR, "the client failed")
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
