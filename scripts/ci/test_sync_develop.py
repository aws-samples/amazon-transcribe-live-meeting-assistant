# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for sync_develop.py, against local repositories (no network)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_develop  # noqa: E402  pylint: disable=wrong-import-position


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An upstream with develop, a bare 'gitlab' copy of it, and a work dir to run in."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "develop")
    _commit(upstream, "a")
    gitlab = tmp_path / "gitlab.git"
    _git(tmp_path, "clone", "-q", "--bare", str(upstream), str(gitlab))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q")
    monkeypatch.chdir(work)
    return upstream, gitlab


def _run(upstream: Path, gitlab: Path, *extra: str) -> int:
    return sync_develop.main(
        ["--push-url", f"file://{gitlab}", "--upstream-url", f"file://{upstream}", *extra]
    )


def test_decide() -> None:
    assert sync_develop.decide("a", "a", gitlab_is_ancestor=True) == "in-sync"
    assert sync_develop.decide("a", "b", gitlab_is_ancestor=True) == "fast-forward"
    assert sync_develop.decide("a", "b", gitlab_is_ancestor=False) == "diverged"


def test_in_sync_pushes_nothing(repos) -> None:
    upstream, gitlab = repos
    before = _git(gitlab, "rev-parse", "develop")
    assert _run(upstream, gitlab) == 0
    assert _git(gitlab, "rev-parse", "develop") == before


def test_new_upstream_commits_are_fast_forwarded(repos) -> None:
    upstream, gitlab = repos
    head = _commit(upstream, "b")
    assert _run(upstream, gitlab) == 0
    assert _git(gitlab, "rev-parse", "develop") == head


def test_a_dry_run_pushes_nothing(repos) -> None:
    upstream, gitlab = repos
    before = _git(gitlab, "rev-parse", "develop")
    _commit(upstream, "b")
    assert _run(upstream, gitlab, "--dry-run") == 0
    assert _git(gitlab, "rev-parse", "develop") == before


def test_a_diverged_gitlab_develop_is_left_alone_and_fails(repos, tmp_path: Path) -> None:
    upstream, gitlab = repos
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(gitlab), str(other))
    _commit(other, "gitlab-only")
    _git(other, "push", "-q", "origin", "develop")
    gitlab_head = _git(gitlab, "rev-parse", "develop")
    _commit(upstream, "b")
    assert _run(upstream, gitlab) == 1
    assert _git(gitlab, "rev-parse", "develop") == gitlab_head
