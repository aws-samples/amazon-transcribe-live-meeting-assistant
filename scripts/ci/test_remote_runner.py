# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Tests for the LMA remote runner (``scripts/remote_run.py`` and its template).

Two properties carry the tool. The upload must be the working tree a local run
would test -- every tracked file that is present, every untracked file git does not
ignore, nothing git ignores, no dependency or build directory, and the same bytes
for the same tree. And the client's exit status must be the remote command's, never a
setup failure or a timeout dressed as a verdict. Both are tested here with real git
repositories in a temporary directory and fake AWS clients; nothing reaches AWS.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import remote_run  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "feature/x")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitignore").write_text("ignored.txt\nbuild/\n*.log\n")
    (root / "tracked.py").write_text("print('hi')\n")
    (root / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (root / "run.sh").chmod(0o755)
    (root / "sub").mkdir()
    (root / "sub" / "doomed.txt").write_text("to be deleted\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _members(tarball: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        return {m.name: m for m in tar.getmembers()}


# ------------------------------------------------------------------ packaging


def test_listing_includes_untracked_and_drops_ignored(repo: Path) -> None:
    (repo / "new_module.py").write_text("x = 1\n")
    (repo / "ignored.txt").write_text("secret-ish build noise\n")
    (repo / "build").mkdir()
    (repo / "build" / "out.bin").write_bytes(b"\0" * 10)
    (repo / "debug.log").write_text("log\n")

    listing = remote_run.list_tree(repo)

    assert "new_module.py" in listing.files
    assert listing.untracked == ["new_module.py"]
    for ignored in ("ignored.txt", "build/out.bin", "debug.log"):
        assert ignored not in listing.files
    assert {"tracked.py", "run.sh", ".gitignore", "sub/doomed.txt"} <= set(listing.files)


def test_dependency_and_build_directories_are_never_packaged(repo: Path) -> None:
    # Not in .gitignore, so git lists them as untracked: the client must still not
    # upload them.
    for rel in (
        "node_modules/pkg/index.js",
        "src/ui/node_modules/a.js",
        ".aws-sam/x.json",
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    (repo / ".venv").symlink_to(repo / "sub")

    files = remote_run.list_tree(repo).files

    assert not [f for f in files if "node_modules" in f or f.startswith((".aws-sam", ".venv"))]


def test_deleted_tracked_files_are_recorded_not_packaged(repo: Path) -> None:
    (repo / "sub" / "doomed.txt").unlink()

    listing = remote_run.list_tree(repo)

    assert listing.deleted == ["sub/doomed.txt"]
    assert "sub/doomed.txt" not in listing.files


def test_modified_tracked_content_is_what_is_packaged(repo: Path) -> None:
    (repo / "tracked.py").write_text("print('edited')\n")
    listing = remote_run.list_tree(repo)

    tarball = remote_run.build_tarball(repo, listing.files, mtime=1_700_000_000)

    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        member = tar.extractfile("tracked.py")
        assert member is not None
        assert member.read() == b"print('edited')\n"


def test_tarball_is_deterministic(repo: Path, tmp_path: Path) -> None:
    (repo / "new_module.py").write_text("x = 1\n")
    listing = remote_run.list_tree(repo)
    first = remote_run.build_tarball(repo, listing.files, mtime=1_700_000_000)

    # Same content, different mtimes and listing order: same bytes.
    for rel in listing.files:
        (repo / rel).touch()
    second = remote_run.build_tarball(repo, list(reversed(listing.files)), mtime=1_700_000_000)

    assert first == second


def test_tarball_normalises_ownership_and_modes(repo: Path) -> None:
    (repo / "link").symlink_to("tracked.py")
    listing = remote_run.list_tree(repo)

    members = _members(remote_run.build_tarball(repo, listing.files, mtime=42))

    assert list(members) == sorted(members)
    assert members["run.sh"].mode == 0o755
    assert members["tracked.py"].mode == 0o644
    assert members["link"].issym() and members["link"].linkname == "tracked.py"
    for info in members.values():
        assert (info.uid, info.gid, info.uname, info.gname, info.mtime) == (
            0,
            0,
            "",
            "",
            42,
        )


def test_package_records_head_branch_dirty_and_needs_no_bundle_at_the_upstream(
    repo: Path,
) -> None:
    _git(repo, "update-ref", "refs/remotes/github/develop", "HEAD")
    clean = remote_run.make_package(repo, ["make", "test"], {}, "github/develop")
    assert clean.meta["head"] == _git(repo, "rev-parse", "HEAD").strip()
    assert clean.meta["branch"] == "feature/x"
    assert clean.meta["dirty"] is False
    assert clean.bundle is None

    (repo / "tracked.py").write_text("changed\n")
    assert remote_run.make_package(repo, ["true"], {}, "github/develop").meta["dirty"] is True


def test_package_bundles_only_commits_the_upstream_lacks(repo: Path, tmp_path: Path) -> None:
    _git(repo, "update-ref", "refs/remotes/github/develop", "HEAD")
    (repo / "tracked.py").write_text("local commit\n")
    _git(repo, "commit", "-q", "-am", "local only")

    package = remote_run.make_package(repo, ["true"], {}, "github/develop")

    assert package.bundle is not None
    bundle = tmp_path / "h.bundle"
    bundle.write_bytes(package.bundle)
    heads = _git(repo, "bundle", "list-heads", str(bundle))
    assert package.meta["head"] in heads
    # One prerequisite: the upstream commit, which the remote clone has.
    verify = subprocess.run(
        ["git", "-C", str(repo), "bundle", "verify", str(bundle)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr


def test_package_refuses_an_upstream_ref_that_does_not_exist(repo: Path) -> None:
    with pytest.raises(remote_run.RemoteRunError, match="does not exist"):
        remote_run.make_package(repo, ["true"], {}, "github/develop")


def test_source_zip_carries_meta_tarball_and_bundle(repo: Path) -> None:
    package = remote_run.Package(b"tar", b"bundle", {"head": "abc", "argv": ["true"]})
    with zipfile.ZipFile(io.BytesIO(remote_run.source_zip(package))) as zf:
        assert sorted(zf.namelist()) == [
            "history.bundle",
            "meta.json",
            "remote_runner_build.sh",
            "worktree.tar.gz",
        ]
        assert json.loads(zf.read("meta.json"))["argv"] == ["true"]


def test_command_for() -> None:
    with pytest.raises(remote_run.RemoteRunError, match="nothing to run"):
        remote_run.command_for(None, [])
    assert remote_run.command_for("coverage-all-cicd COVERAGE_ARGS='--only scripts'", []) == [
        "make",
        "coverage-all-cicd",
        "COVERAGE_ARGS=--only scripts",
    ]
    assert remote_run.command_for(None, ["python3", "x.py"]) == ["python3", "x.py"]
    with pytest.raises(remote_run.RemoteRunError):
        remote_run.command_for("lint", ["python3"])


def test_staged_deletions_and_renames_are_recorded(repo: Path) -> None:
    _git(repo, "rm", "-q", "sub/doomed.txt")
    _git(repo, "mv", "tracked.py", "renamed.py")

    listing = remote_run.list_tree(repo)

    assert listing.deleted == ["sub/doomed.txt", "tracked.py"]
    assert "renamed.py" in listing.files
    assert "tracked.py" not in listing.files


def test_tarball_modes_are_normalised_from_the_executable_bit(repo: Path) -> None:
    (repo / "group_writable.txt").write_text("x\n")
    (repo / "group_writable.txt").chmod(0o664)
    (repo / "private.txt").write_text("x\n")
    (repo / "private.txt").chmod(0o600)
    (repo / "group_exec.sh").write_text("x\n")
    (repo / "group_exec.sh").chmod(0o775)
    listing = remote_run.list_tree(repo)

    members = _members(remote_run.build_tarball(repo, listing.files, mtime=42))

    assert members["group_writable.txt"].mode == 0o644
    assert members["private.txt"].mode == 0o644
    assert members["group_exec.sh"].mode == 0o755


def test_gzip_header_carries_no_timestamp(repo: Path) -> None:
    listing = remote_run.list_tree(repo)

    tarball = remote_run.build_tarball(repo, listing.files, mtime=42)

    # RFC 1952: bytes 4-7 are MTIME. Two builds in the same second would match
    # even with a clock-derived value, so the bytes are checked directly.
    assert tarball[4:8] == b"\0\0\0\0"


# ------------------------------------------------------- run and exit codes


class _NotFound(Exception):
    pass


class FakeCodeBuild:
    def __init__(self, statuses: list[str], fail_on_poll: int | None = None) -> None:
        self.statuses = statuses
        self.started: dict[str, Any] = {}
        self.stopped: list[str] = []
        self.polls = 0
        self.fail_on_poll = fail_on_poll

    def start_build(self, **kwargs: Any) -> dict[str, Any]:
        self.started = kwargs
        return {"build": {"id": "lma-remote-runner-gate:1"}}

    def batch_get_builds(self, ids: list[str]) -> dict[str, Any]:
        self.polls += 1
        if self.fail_on_poll == self.polls:
            raise RuntimeError("ThrottlingException: Rate exceeded")
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {
            "builds": [
                {
                    "id": ids[0],
                    "buildStatus": status,
                    "logs": {"streamName": "s1"},
                    "environment": {"computeType": "BUILD_GENERAL1_LARGE"},
                }
            ]
        }

    def stop_build(self, id: str) -> None:  # noqa: A002
        self.stopped.append(id)


class FakeS3:
    """Holds a run's result files where CodeBuild would put them.

    CodeBuild writes S3 artifacts with packaging NONE and namespace NONE under
    ``<path>/<name>/``. The fake reads that layout from the ``artifactsOverride``
    the client actually passed, independently of the client's own download
    prefix, so a client that downloads from anywhere else finds nothing. Other
    runs' results sit in the same bucket, as they do in the real one.
    """

    def __init__(self, codebuild: FakeCodeBuild, results: dict[str, bytes]) -> None:
        self.codebuild = codebuild
        self.results = results
        self.put: dict[str, bytes] = {}

    def _objects(self) -> dict[str, bytes]:
        objects = {"runs/another-run/results/exit_code": b"0"}
        override = self.codebuild.started.get("artifactsOverride")
        if override and (override["packaging"], override["namespaceType"]) == (
            "NONE",
            "NONE",
        ):
            base = f"{override['path']}/{override['name']}/"
            objects.update({base + rel: body for rel, body in self.results.items()})
        return objects

    def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803
        self.put[Key] = Body

    def get_paginator(self, _name: str) -> Any:
        s3 = self

        class _Paginator:
            def paginate(self, Bucket: str, Prefix: str) -> list[dict[str, Any]]:  # noqa: N803
                keys = [k for k in s3._objects() if k.startswith(Prefix)]
                return [{"Contents": [{"Key": k} for k in keys]}]

        return _Paginator()

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        return {"Body": io.BytesIO(self._objects()[Key])}


class FakeLogs:
    """Serves ``pages`` one per call, then empty pages."""

    class exceptions:  # noqa: N801 - mirrors the boto3 client attribute
        ResourceNotFoundException = _NotFound

    def __init__(self, pages: list[list[str]]) -> None:
        self.pages = list(pages)
        self.calls = 0

    def get_log_events(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        lines = self.pages.pop(0) if self.pages else []
        return {
            "events": [{"message": m} for m in lines],
            "nextForwardToken": f"t{self.calls}" if lines else kwargs.get("nextToken"),
        }


class FakeSts:
    def __init__(self, account: str) -> None:
        self.account = account

    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": self.account}


CONFIG = remote_run.Config(
    account="111122223333",
    region="us-west-2",
    gate_project="lma-remote-runner-gate",
    deploy_project="lma-remote-runner-deploy",
    bucket="lma-remote-runner-111122223333-us-west-2",
    log_group="lma-remote-runner-builds",
)


def _clients(
    results: dict[str, bytes],
    statuses: list[str],
    account: str = "111122223333",
    log_pages: list[list[str]] | None = None,
    fail_on_poll: int | None = None,
) -> Any:
    codebuild = FakeCodeBuild(statuses, fail_on_poll=fail_on_poll)
    return remote_run.Clients(
        s3=FakeS3(codebuild, results),
        codebuild=codebuild,
        logs=FakeLogs(log_pages if log_pages is not None else [["line one\n", "line two\n"]]),
        sts=FakeSts(account),
    )


def _run(repo: Path, clients: Any, **kwargs: Any) -> tuple[int, list[str], list[str]]:
    _git(repo, "update-ref", "refs/remotes/github/develop", "HEAD")
    out: list[str] = []
    err: list[str] = []
    code = remote_run.run(
        clients,
        CONFIG,
        repo,
        ["make", "test"],
        {},
        kwargs.pop("timeout", 60),
        None,
        out=out.append,
        err=err.append,
        sleep=lambda _s: None,
        **kwargs,
    )
    return code, out, err


@pytest.mark.parametrize("remote_rc", [0, 1, 2, 3, 125])
def test_exit_code_is_the_remote_commands(repo: Path, remote_rc: int) -> None:
    clients = _clients(
        {
            "exit_code": f"{remote_rc}\n".encode(),
            "files/test-reports/junit.xml": b"<x/>",
        },
        ["IN_PROGRESS", "SUCCEEDED" if remote_rc == 0 else "FAILED"],
    )

    code, out, err = _run(repo, clients)

    assert code == remote_rc
    assert out == ["line one\n", "line two\n"]
    # A command that itself exits 125 is a verdict, not a setup failure.
    assert not any(remote_run.NO_VERDICT_LINE in line for line in err)
    run_dirs = list((repo / "scratch" / "remote-runs").iterdir())
    assert len(run_dirs) == 1
    assert (run_dirs[0] / "files" / "test-reports" / "junit.xml").read_bytes() == b"<x/>"


def test_another_runs_result_is_never_read(repo: Path) -> None:
    # The bucket holds another run's exit_code of 0; this run recorded none.
    clients = _clients({}, ["FAILED"])

    code, _, _ = _run(repo, clients)

    assert code == remote_run.EXIT_REMOTE_SETUP


def test_upload_and_build_use_one_run_id(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["SUCCEEDED"])

    _run(repo, clients)

    (key,) = clients.s3.put
    run_id = key.split("/")[1]
    started = clients.codebuild.started
    assert started["sourceLocationOverride"] == f"{CONFIG.bucket}/{key}"
    assert started["artifactsOverride"]["path"] == f"runs/{run_id}"
    assert started["timeoutInMinutesOverride"] == 60
    with zipfile.ZipFile(io.BytesIO(clients.s3.put[key])) as zf:
        assert json.loads(zf.read("meta.json"))["argv"] == ["make", "test"]


def test_two_runs_share_no_keys(repo: Path) -> None:
    first = _clients({"exit_code": b"0"}, ["SUCCEEDED"])
    second = _clients({"exit_code": b"0"}, ["SUCCEEDED"])
    _run(repo, first)
    _run(repo, second)
    assert set(first.s3.put).isdisjoint(second.s3.put)
    first_path = first.codebuild.started["artifactsOverride"]["path"]
    assert first_path != second.codebuild.started["artifactsOverride"]["path"]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("FAILED", remote_run.EXIT_REMOTE_SETUP),
        ("FAULT", remote_run.EXIT_REMOTE_SETUP),
        # Only the exit_code file says the command ran.
        ("SUCCEEDED", remote_run.EXIT_REMOTE_SETUP),
        ("TIMED_OUT", remote_run.EXIT_TIMEOUT),
        ("STOPPED", remote_run.EXIT_INTERRUPTED),
    ],
)
def test_no_exit_code_is_never_a_verdict(repo: Path, status: str, expected: int) -> None:
    clients = _clients({"failed_in": b"setup"}, ["IN_PROGRESS", status])

    code, _, err = _run(repo, clients)

    assert code == expected
    assert any(remote_run.NO_VERDICT_LINE in line for line in err)


def test_log_lines_that_arrive_after_the_build_ends_are_printed(repo: Path) -> None:
    # The build reports SUCCEEDED on the first poll, and CloudWatch delivers the
    # last line one empty read later.
    clients = _clients(
        {"exit_code": b"0"},
        ["SUCCEEDED"],
        log_pages=[["first\n"], [], [], ["late\n"]],
    )

    _, out, _ = _run(repo, clients)

    assert out == ["first\n", "late\n"]


def test_an_aws_error_mid_run_stops_the_build_and_is_not_a_verdict(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["IN_PROGRESS"], fail_on_poll=2)

    code, _, err = _run(repo, clients)

    assert code == remote_run.EXIT_CLIENT_ERROR
    assert clients.codebuild.stopped == ["lma-remote-runner-gate:1"]
    assert any("lost contact" in line and remote_run.NO_VERDICT_LINE in line for line in err)


def test_a_result_key_outside_the_run_directory_is_not_written(repo: Path, tmp_path: Path) -> None:
    clients = _clients(
        {"exit_code": b"0", "../../../escaped.txt": b"x", "files/ok.txt": b"y"},
        ["SUCCEEDED"],
    )

    _run(repo, clients)

    run_dir = next((repo / "scratch" / "remote-runs").iterdir())
    assert (run_dir / "files" / "ok.txt").read_bytes() == b"y"
    written = [p for p in tmp_path.rglob("escaped.txt")]
    assert written == []


def test_a_wrong_account_is_refused_before_anything_is_uploaded(repo: Path) -> None:
    clients = _clients({}, ["SUCCEEDED"], account="999999999999")

    with pytest.raises(remote_run.RemoteRunError, match="refusing"):
        _run(repo, clients)

    assert clients.s3.put == {}
    assert clients.codebuild.started == {}


def test_a_timeout_stops_the_build(repo: Path) -> None:
    clients = _clients({}, ["IN_PROGRESS"])
    ticks = iter(range(0, 10**9, 3600))

    code, _, err = _run(repo, clients, timeout=10, clock=lambda: float(next(ticks)))

    assert code == remote_run.EXIT_TIMEOUT
    assert any(remote_run.NO_VERDICT_LINE in line for line in err)
    assert clients.codebuild.stopped == ["lma-remote-runner-gate:1"]


def test_main_maps_a_configuration_problem_to_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = remote_run.main(["--config", str(tmp_path / "absent.json"), "run", "--target", "test"])
    assert code == remote_run.EXIT_CONFIG
    assert remote_run.NO_VERDICT_LINE in capsys.readouterr().err


def test_an_interrupt_stops_the_build_and_is_not_a_verdict(repo: Path) -> None:
    clients = _clients({}, ["IN_PROGRESS"])

    def interrupt(_s: float) -> None:
        raise KeyboardInterrupt

    _git(repo, "update-ref", "refs/remotes/github/develop", "HEAD")
    err: list[str] = []
    code = remote_run.run(
        clients,
        CONFIG,
        repo,
        ["make", "test"],
        {},
        60,
        None,
        out=lambda _s: None,
        err=err.append,
        sleep=interrupt,
    )

    assert code == remote_run.EXIT_INTERRUPTED
    assert clients.codebuild.stopped == ["lma-remote-runner-gate:1"]
    assert any(remote_run.NO_VERDICT_LINE in line for line in err)


def test_session_drops_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    import boto3

    seen: dict[str, Any] = {}

    def fake_session(**kwargs: Any) -> str:
        seen["kwargs"] = kwargs
        seen["env"] = {k: os.environ.get(k) for k in remote_run.AMBIENT_CREDENTIALS}
        return "session"

    for name in remote_run.AMBIENT_CREDENTIALS:
        monkeypatch.setenv(name, "AKIAIOSFODNN7EXAMPLE")
    monkeypatch.setattr(boto3, "Session", fake_session)

    assert remote_run._session("default", "us-west-2") == "session"
    assert seen["kwargs"] == {"profile_name": "default", "region_name": "us-west-2"}
    assert set(seen["env"].values()) == {None}


def test_make_remote_passes_a_quoted_target_intact(tmp_path: Path) -> None:
    # `python3` on PATH is a stand-in that records what the recipe ran.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "record.json"
    stand_in = bin_dir / "python3"
    stand_in.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"json.dump({{'argv': sys.argv[1:], 'target': os.environ.get('REMOTE_RUN_TARGET')}}, open({str(record)!r}, 'w'))\n"
    )
    stand_in.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    target = "coverage-all-cicd COVERAGE_ARGS='--only scripts'"

    subprocess.run(
        ["make", "-s", "-C", str(REPO_ROOT), "remote", f"TARGET={target}"],
        env=env,
        check=True,
        capture_output=True,
    )

    recorded = json.loads(record.read_text())
    assert recorded["argv"] == ["scripts/remote_run.py", "run"]
    assert recorded["target"] == target
    assert remote_run.command_for(recorded["target"], []) == [
        "make",
        "coverage-all-cicd",
        "COVERAGE_ARGS=--only scripts",
    ]


class _Refuses:
    """A client method that raises the way a denied or throttled AWS call does."""

    def __init__(self, message: str) -> None:
        self.message = message

    def __call__(self, **_kwargs: Any) -> Any:
        raise RuntimeError(self.message)


def test_a_failed_upload_starts_no_build_and_is_not_a_verdict(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["SUCCEEDED"])
    clients.s3.put_object = _Refuses("AccessDenied: s3:PutObject")

    code, _, err = _run(repo, clients)

    assert code == remote_run.EXIT_CLIENT_ERROR
    assert clients.codebuild.started == {}
    assert any("could not upload" in line and remote_run.NO_VERDICT_LINE in line for line in err)


def test_a_refused_start_is_not_a_verdict(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["SUCCEEDED"])
    clients.codebuild.start_build = _Refuses("AccountLimitExceededException")

    code, _, err = _run(repo, clients)

    assert code == remote_run.EXIT_CLIENT_ERROR
    assert any("could not start" in line and remote_run.NO_VERDICT_LINE in line for line in err)


def test_an_unexpected_client_error_is_not_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def explode(_args: Any) -> int:
        raise KeyError("boom")

    monkeypatch.setattr(remote_run, "_package", explode)

    code = remote_run.main(["package", "--output", str(tmp_path / "x.tar.gz")])

    assert code == remote_run.EXIT_CLIENT_ERROR
    assert remote_run.NO_VERDICT_LINE in capsys.readouterr().err


def test_a_queued_build_is_reported_once(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["IN_PROGRESS", "IN_PROGRESS", "SUCCEEDED"])
    original = clients.codebuild.batch_get_builds
    phases = iter(["QUEUED", "QUEUED", "BUILD"])

    def with_phase(ids: list[str]) -> dict[str, Any]:
        response = original(ids=ids)
        response["builds"][0]["currentPhase"] = next(phases, "COMPLETED")
        return response

    clients.codebuild.batch_get_builds = with_phase
    ticks = iter(range(0, 10**6, 60))

    _, out, _ = _run(repo, clients, clock=lambda: float(next(ticks)))

    assert sum("queued" in line for line in out) == 1


def test_the_moment_every_build_spends_queued_is_not_reported(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["IN_PROGRESS", "SUCCEEDED"])
    original = clients.codebuild.batch_get_builds
    phases = iter(["QUEUED", "BUILD"])

    def with_phase(ids: list[str]) -> dict[str, Any]:
        response = original(ids=ids)
        response["builds"][0]["currentPhase"] = next(phases, "COMPLETED")
        return response

    clients.codebuild.batch_get_builds = with_phase

    _, out, _ = _run(repo, clients, clock=lambda: 0.0)

    assert not any("queued" in line for line in out)


# ------------------------------------------------------------- deploy mode


def test_a_deploy_run_goes_to_the_deploy_project_and_records_mode_and_region(
    repo: Path,
) -> None:
    clients = _clients({"exit_code": b"0"}, ["SUCCEEDED"])

    code, _, _ = _run(repo, clients, mode="deploy", region="us-east-1")

    assert code == 0
    assert clients.codebuild.started["projectName"] == "lma-remote-runner-deploy"
    (key,) = clients.s3.put
    with zipfile.ZipFile(io.BytesIO(clients.s3.put[key])) as zf:
        meta = json.loads(zf.read("meta.json"))
    assert (meta["mode"], meta["region"]) == ("deploy", "us-east-1")


def test_a_gate_run_goes_to_the_gate_project(repo: Path) -> None:
    clients = _clients({"exit_code": b"0"}, ["SUCCEEDED"])

    _run(repo, clients)

    assert clients.codebuild.started["projectName"] == "lma-remote-runner-gate"
    (key,) = clients.s3.put
    with zipfile.ZipFile(io.BytesIO(clients.s3.put[key])) as zf:
        assert json.loads(zf.read("meta.json"))["mode"] == "gate"


def test_an_unknown_mode_is_refused_before_anything_is_uploaded(repo: Path) -> None:
    clients = _clients({}, ["SUCCEEDED"])

    with pytest.raises(remote_run.RemoteRunError, match="mode"):
        _run(repo, clients, mode="admin")

    assert clients.s3.put == {}


def test_deploy_command_builds_an_lma_from_code_deploy() -> None:
    argv = remote_run.deploy_command(
        "LMA-Dev",
        "us-west-2",
        "lma-dev",
        "dev@example.com",
        ["InstallDemoMode=true"],
        remote_wait=False,
        extra=["--fail-if-unchanged"],
    )

    assert argv == [
        "lma",
        "deploy",
        "--from-code",
        ".",
        "--stack-name",
        "LMA-Dev",
        "--region",
        "us-west-2",
        "--prefix",
        "lma-dev",
        "--admin-email",
        "dev@example.com",
        "--parameter",
        "InstallDemoMode=true",
        "--fail-if-unchanged",
    ]
    assert "--wait" in remote_run.deploy_command("S", "r", None, None, [], True, [])


@pytest.mark.parametrize("name", ["", remote_run.DEFAULT_STACK])
def test_deploy_command_refuses_no_stack_and_the_runners_own(name: str) -> None:
    with pytest.raises(remote_run.RemoteRunError):
        remote_run.deploy_command(name, "us-west-2", None, None, [], False, [])


class FakeCloudFormation:
    def __init__(self, statuses: list[str | None], events: list[dict[str, str]]) -> None:
        self.statuses = statuses
        self.events = events

    def describe_stacks(self, StackName: str) -> dict[str, Any]:  # noqa: N803
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status is None:
            raise RuntimeError(f"Stack with id {StackName} does not exist")
        return {"Stacks": [{"StackName": StackName, "StackStatus": status}]}

    def describe_stack_events(self, StackName: str) -> dict[str, Any]:  # noqa: N803
        return {"StackEvents": self.events}


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (["CREATE_IN_PROGRESS", "CREATE_IN_PROGRESS", "CREATE_COMPLETE"], 0),
        (["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_COMPLETE"], 0),
        # Nothing to change: the remote deploy found the stack complete.
        (["UPDATE_COMPLETE"], 0),
        (["CREATE_IN_PROGRESS", "ROLLBACK_IN_PROGRESS", "ROLLBACK_COMPLETE"], 1),
        (["UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE"], 1),
        ([None], 1),
    ],
)
def test_the_stack_wait_succeeds_only_on_a_completed_create_or_update(
    statuses: list[str | None], expected: int
) -> None:
    events = [
        {
            "LogicalResourceId": "AISTACK",
            "ResourceStatus": "CREATE_FAILED",
            "ResourceStatusReason": "boom",
        }
    ]
    err: list[str] = []

    code = remote_run.wait_for_stack(
        FakeCloudFormation(statuses, events), "LMA-Dev", 60, err.append, sleep=lambda _s: None
    )

    assert code == expected
    if expected and statuses[-1] is not None:
        assert any("AISTACK CREATE_FAILED: boom" in line for line in err)


def test_the_stack_wait_times_out_without_a_verdict() -> None:
    ticks = iter(range(0, 10**9, 3600))
    err: list[str] = []

    code = remote_run.wait_for_stack(
        FakeCloudFormation(["CREATE_IN_PROGRESS"], []),
        "LMA-Dev",
        10,
        err.append,
        sleep=lambda _s: None,
        clock=lambda: float(next(ticks)),
    )

    assert code == remote_run.EXIT_TIMEOUT
    assert any(remote_run.NO_VERDICT_LINE in line for line in err)


def test_results_go_under_an_ignored_directory() -> None:
    # A later run packages untracked files that git does not ignore, so downloaded
    # results must land somewhere git ignores.
    probe = REPO_ROOT / remote_run.RESULTS_DIR / "x" / "exit_code"
    ignored = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "check-ignore", "-q", str(probe)], check=False
    )
    assert ignored.returncode == 0


def test_make_remote_deploy_passes_the_stack_and_prefix(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "record.json"
    stand_in = bin_dir / "python3"
    stand_in.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"json.dump(sys.argv[1:], open({str(record)!r}, 'w'))\n"
    )
    stand_in.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    subprocess.run(
        ["make", "-s", "-C", str(REPO_ROOT), "remote-deploy", "STACK=LMA-X", "PREFIX=lma-x"],
        env=env,
        check=True,
        capture_output=True,
    )

    assert json.loads(record.read_text()) == [
        "scripts/remote_run.py",
        "deploy",
        "--stack-name",
        "LMA-X",
        "--prefix",
        "lma-x",
    ]


# ------------------------------------------------- template and build script

TEMPLATE = REPO_ROOT / "scripts" / "ci" / "cfn" / "remote-runner.yml"
BUILD = REPO_ROOT / "scripts" / "ci" / "remote_runner_build.sh"


def _template() -> dict[str, Any]:
    import yaml

    class _Loader(yaml.SafeLoader):
        pass

    def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
        if isinstance(node, yaml.ScalarNode):
            return {suffix: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {suffix: loader.construct_sequence(node, deep=True)}
        return {suffix: loader.construct_mapping(node, deep=True)}

    _Loader.add_multi_constructor("!", _tag)
    return yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506


def test_the_staging_bucket_is_private_encrypted_tls_only_and_expires() -> None:
    resources = _template()["Resources"]
    bucket = resources["StagingBucket"]["Properties"]
    assert set(bucket["PublicAccessBlockConfiguration"].values()) == {True}
    assert len(bucket["PublicAccessBlockConfiguration"]) == 4
    (rule,) = bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"]
    assert rule["ServerSideEncryptionByDefault"]["SSEAlgorithm"] in {"AES256", "aws:kms"}
    (lifecycle,) = bucket["LifecycleConfiguration"]["Rules"]
    assert lifecycle["Status"] == "Enabled" and "ExpirationInDays" in lifecycle
    (statement,) = resources["StagingBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Deny"
    assert statement["Condition"] == {"Bool": {"aws:SecureTransport": False}}


def test_the_projects_have_no_webhook_badge_or_other_trigger() -> None:
    resources = _template()["Resources"]
    projects = [r for r in resources.values() if r["Type"] == "AWS::CodeBuild::Project"]
    assert len(projects) == 2
    for project in projects:
        props = project["Properties"]
        assert props.get("BadgeEnabled") is False
        assert "Triggers" not in props
        assert props["Source"]["Type"] == "S3"
    assert not [r for r in resources.values() if r["Type"] == "AWS::Events::Rule"]


def test_only_the_deploy_role_holds_the_deploy_policy() -> None:
    resources = _template()["Resources"]
    gate = resources["GateRole"]["Properties"]["ManagedPolicyArns"]
    deploy = resources["DeployRole"]["Properties"]["ManagedPolicyArns"]
    assert gate == [{"Ref": "RunnerBasePolicy"}]
    assert {"Ref": "DeployPolicy"} in deploy
    assert "Policies" not in resources["GateRole"]["Properties"]
    for role, project in (("GateRole", "gate"), ("DeployRole", "deploy")):
        (statement,) = resources[role]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        assert statement["Condition"]["ArnLike"]["aws:SourceArn"]["Sub"].endswith(
            f":project/lma-remote-runner-{project}"
        )


def test_each_project_tells_the_build_script_its_own_mode() -> None:
    resources = _template()["Resources"]
    for name, mode in (("GateProject", "gate"), ("DeployProject", "deploy")):
        props = resources[name]["Properties"]
        variables = {v["Name"]: v["Value"] for v in props["Environment"]["EnvironmentVariables"]}
        assert variables["LMA_REMOTE_MODE"] == mode
        assert props["Name"] == f"lma-remote-runner-{mode}"
        assert "remote_runner_build.sh" in props["Source"]["BuildSpec"]


def test_the_build_script_refuses_an_upload_for_the_other_mode() -> None:
    text = BUILD.read_text(encoding="utf-8")
    assert '[ "$(meta mode)" = "$MODE" ] || setup_failed' in text
    # Gate mode removes every AWS variable; deploy keeps the role's credentials.
    assert 'AWS_*) [ "$MODE" = gate ] && unset "$name" ;;' in text


def test_the_template_names_no_account() -> None:
    import re

    assert not re.search(r"\b\d{12}\b", TEMPLATE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("status", ["CREATE_IN_PROGRESS", "UPDATE_ROLLBACK_IN_PROGRESS"])
def test_a_deploy_to_a_busy_stack_is_refused(status: str) -> None:
    with pytest.raises(remote_run.RemoteRunError, match=status):
        remote_run.refuse_a_busy_stack(FakeCloudFormation([status], []), "LMA-Dev")


@pytest.mark.parametrize("status", [None, "UPDATE_COMPLETE", "ROLLBACK_COMPLETE"])
def test_a_deploy_to_an_idle_or_new_stack_goes_ahead(status: str | None) -> None:
    remote_run.refuse_a_busy_stack(FakeCloudFormation([status], []), "LMA-Dev")


def test_the_busy_check_runs_before_anything_is_uploaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(CONFIG.__dict__))
    clients = _clients({"exit_code": b"0"}, ["SUCCEEDED"])
    clients.cloudformation = FakeCloudFormation(["UPDATE_IN_PROGRESS"], [])
    monkeypatch.setattr(remote_run, "_clients", lambda _config, _region=None: clients)

    code = remote_run.main(
        ["--config", str(config_path), "deploy", "--stack-name", "LMA-Dev", "--repo", str(tmp_path)]
    )

    assert code == remote_run.EXIT_CONFIG
    assert clients.s3.put == {}
    assert clients.codebuild.started == {}


def test_failed_events_are_found_past_the_first_page() -> None:
    class Paged:
        def describe_stack_events(
            self, StackName: str, NextToken: str | None = None
        ) -> dict[str, Any]:  # noqa: N803
            if NextToken is None:
                deletes = [
                    {"LogicalResourceId": f"R{i}", "ResourceStatus": "DELETE_COMPLETE"}
                    for i in range(100)
                ]
                return {"StackEvents": deletes, "NextToken": "page2"}
            failed = {
                "LogicalResourceId": "AISTACK",
                "ResourceStatus": "CREATE_FAILED",
                "ResourceStatusReason": "nested stack failed",
            }
            return {"StackEvents": [failed]}

    assert remote_run.failed_events(Paged(), "LMA-Dev") == [
        "  AISTACK CREATE_FAILED: nested stack failed"
    ]


def test_the_build_script_retries_only_a_lost_sam_port_race_in_deploy_mode() -> None:
    text = BUILD.read_text(encoding="utf-8")
    assert 'SAM_PORT_RACE="port is already allocated"' in text
    assert '[ "$rc" -ne 0 ] && [ "$MODE" = deploy ] && grep -q "$SAM_PORT_RACE"' in text
    # Exactly one retry.
    assert text.count("run_command\n") == 2


def test_the_build_installs_a_checksummed_buildx_plugin() -> None:
    text = BUILD.read_text(encoding="utf-8")
    assert "/usr/local/lib/docker/cli-plugins/docker-buildx" in text
    assert (
        'verify_sha256 /usr/local/lib/docker/cli-plugins/docker-buildx "$BUILDX_SHA256_X64"' in text
    )
    assert "docker buildx version || setup_failed" in text


# ------------------------------------------------- configure --create-if-missing


class FakeRunnerCloudFormation:
    """describe_stacks / create_stack / get_waiter, recording what was called."""

    def __init__(self, status: str | None) -> None:
        self.status = status
        self.created: list[dict[str, Any]] = []
        self.waited: list[dict[str, Any]] = []

    def describe_stacks(self, StackName: str) -> dict[str, Any]:  # noqa: N803
        if self.status is None:
            raise RuntimeError(f"Stack with id {StackName} does not exist")
        outputs = [
            {"OutputKey": "GateProjectName", "OutputValue": "lma-remote-runner-gate"},
            {"OutputKey": "DeployProjectName", "OutputValue": "lma-remote-runner-deploy"},
            {"OutputKey": "StagingBucketName", "OutputValue": "bucket"},
            {"OutputKey": "LogGroupName", "OutputValue": "lma-remote-runner-builds"},
        ]
        return {
            "Stacks": [{"StackName": StackName, "StackStatus": self.status, "Outputs": outputs}]
        }

    def create_stack(self, **kwargs: Any) -> None:
        self.created.append(kwargs)
        self.status = "CREATE_COMPLETE"

    def get_waiter(self, name: str) -> Any:
        assert name == "stack_create_complete"
        fake = self

        class Waiter:
            def wait(self, **kwargs: Any) -> None:
                fake.waited.append(kwargs)

        return Waiter()


def test_a_missing_runner_stack_is_created_from_the_template() -> None:
    cfn = FakeRunnerCloudFormation(None)
    stack = remote_run.ensure_runner_stack(cfn, "lma-remote-runner", log=lambda _l: None)
    assert stack["StackStatus"] == "CREATE_COMPLETE"
    (created,) = cfn.created
    assert created["StackName"] == "lma-remote-runner"
    assert created["Capabilities"] == ["CAPABILITY_NAMED_IAM"]
    assert created["TemplateBody"] == remote_run.RUNNER_TEMPLATE.read_text(encoding="utf-8")
    assert cfn.waited and cfn.waited[0]["StackName"] == "lma-remote-runner"


@pytest.mark.parametrize("status", ["CREATE_COMPLETE", "UPDATE_COMPLETE"])
def test_an_existing_runner_stack_is_only_read(status: str) -> None:
    cfn = FakeRunnerCloudFormation(status)
    assert remote_run.ensure_runner_stack(cfn, "lma-remote-runner")["StackStatus"] == status
    assert cfn.created == [] and cfn.waited == []


@pytest.mark.parametrize(
    "status", ["ROLLBACK_COMPLETE", "UPDATE_ROLLBACK_FAILED", "DELETE_IN_PROGRESS"]
)
def test_a_runner_stack_in_another_state_is_refused(status: str) -> None:
    with pytest.raises(remote_run.RemoteRunError, match=status):
        remote_run.ensure_runner_stack(FakeRunnerCloudFormation(status), "lma-remote-runner")


def test_configure_auto_reads_the_account_and_creates_a_missing_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfn = FakeRunnerCloudFormation(None)

    class Session:
        def client(self, name: str) -> Any:
            return {"sts": FakeSts("444455556666"), "cloudformation": cfn}[name]

    monkeypatch.setattr(remote_run, "_session", lambda profile, region: Session())
    config_path = tmp_path / "config.json"
    argv = ["--config", str(config_path), "configure", "--account", "auto", "--region", "us-west-2"]
    assert remote_run.main([*argv, "--create-if-missing", "--upstream-ref", "HEAD"]) == 0
    written = json.loads(config_path.read_text())
    assert written["account"] == "444455556666"
    assert written["deploy_project"] == "lma-remote-runner-deploy"
    assert written["upstream_ref"] == "HEAD"
    assert len(cfn.created) == 1


def test_configure_without_the_flag_never_creates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfn = FakeRunnerCloudFormation(None)

    class Session:
        def client(self, name: str) -> Any:
            return {"sts": FakeSts("444455556666"), "cloudformation": cfn}[name]

    monkeypatch.setattr(remote_run, "_session", lambda profile, region: Session())
    argv = ["--config", str(tmp_path / "c.json"), "configure", "--account", "auto", "--region", "r"]
    assert remote_run.main(argv) == remote_run.EXIT_CLIENT_ERROR
    assert cfn.created == []


def test_sigterm_is_raised_as_an_interrupt() -> None:
    with pytest.raises(KeyboardInterrupt):
        remote_run._interrupt(15, None)  # noqa: SLF001
