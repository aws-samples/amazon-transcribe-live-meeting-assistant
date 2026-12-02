# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Unit tests for scripts/release.py (``make release``).

Every command the script starts goes through ``release._exec`` (and the publisher
through ``release.start_publisher``), and every URL through ``release.fetch`` and
``release.url_status``; the tests replace those, so nothing here reaches git remotes,
GitHub, AWS or the network. A few tests read the real ``aws-release.sh``, ``Makefile``
and skill files, so the script cannot drift from what it drives.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "release.py"

_spec = importlib.util.spec_from_file_location("lma_release", SCRIPT)
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

pytestmark = pytest.mark.unit

CHANGELOG = """# Changelog

## [Unreleased]

## [0.4.2] - 2026-12-01

Upgrading from 0.4.1: update the stack.

### Added

- **A feature.** See [the guide](docs/feature.md#setup) and [the site](https://example.com/x).

### Fixed

- **A fix.** (#1)

## [0.4.1] - 2026-11-30

### Added

- **Older.**
"""


class FakeExec:
    """Stands in for ``release._exec``: answers by command prefix and records every call."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.rules: list[tuple[tuple[str, ...], object]] = []

    def on(self, *prefix: str, rc: int = 0, out: str = ""):
        self.rules.insert(0, (prefix, (rc, out)))
        return self

    def on_call(self, *prefix: str, fn):
        self.rules.insert(0, (prefix, fn))
        return self

    def __call__(self, cmd, env=None, capture=True):
        self.calls.append(list(cmd))
        for prefix, answer in self.rules:
            if tuple(cmd[: len(prefix)]) == prefix:
                rc, out = answer(cmd) if callable(answer) else answer
                return subprocess.CompletedProcess(cmd, rc, out, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def ran(self, *prefix: str) -> bool:
        return any(tuple(c[: len(prefix)]) == prefix for c in self.calls)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A minimal repository root with a final VERSION and a cut CHANGELOG section."""
    (tmp_path / "VERSION").write_text("0.4.2\n")
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    shutil.copy(REPO_ROOT / "aws-release.sh", tmp_path / "aws-release.sh")
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release, "DRY_RUN", False)
    monkeypatch.setattr(release, "CONFIRMED", "")
    fake = FakeExec()
    monkeypatch.setattr(release, "_exec", fake)
    monkeypatch.setattr(release.time, "sleep", lambda s: None)
    return tmp_path, fake


def healthy_git(fake: FakeExec, sha: str = "a" * 40) -> FakeExec:
    """On develop, remotes in sync, no tag or GitHub Release yet, solution profile passing."""
    fake.on("git", "rev-parse", out=sha)
    fake.on("git", "rev-parse", "--abbrev-ref", "HEAD", out="develop")
    fake.on("git", "ls-remote", out="")
    fake.on("git", "tag", "--list", out="")
    fake.on("git", "status", out="")
    fake.on("gh", "release", "view", rc=1)
    return fake


# ------------------------------------------------------------------ inputs
@pytest.mark.parametrize("value", ["0.4.2.dev1", "0.4.2rc1", "0.4", "v0.4.2"])
def test_read_version_refuses_a_version_that_is_not_final(repo, value):
    root, _ = repo
    (root / "VERSION").write_text(value + "\n")
    with pytest.raises(release.ReleaseError, match="not a final"):
        release.read_version()


def test_read_version_accepts_a_final_version(repo):
    assert release.read_version() == "0.4.2"


def test_main_stops_before_any_command_on_a_development_version(repo, capsys):
    root, fake = repo
    (root / "VERSION").write_text("0.4.3.dev1\n")
    assert release.main(["--dry-run"]) == 1
    assert "STOPPED: VERSION is '0.4.3.dev1'" in capsys.readouterr().out
    assert fake.calls == []


def test_changelog_section_runs_from_its_heading_to_the_next_release(repo):
    section = release.changelog_section("0.4.2")
    assert section.startswith("## [0.4.2] - 2026-12-01\n")
    assert "**A fix.**" in section
    assert "## [0.4.1]" not in section


def test_changelog_section_must_exist_and_carry_a_date(repo):
    root, _ = repo
    with pytest.raises(release.ReleaseError, match="no `## \\[0.4.3\\]"):
        release.changelog_section("0.4.3")
    (root / "CHANGELOG.md").write_text(CHANGELOG.replace("[0.4.2] - 2026-12-01", "[0.4.2]"))
    with pytest.raises(release.ReleaseError, match="YYYY-MM-DD"):
        release.changelog_section("0.4.2")


def test_the_unreleased_heading_must_be_there_and_on_top(repo):
    root, _ = repo
    (root / "CHANGELOG.md").write_text(CHANGELOG.replace("## [Unreleased]\n", ""))
    with pytest.raises(release.ReleaseError, match="no `## \\[Unreleased\\]`"):
        release.check_changelog("0.4.2")
    moved = CHANGELOG.replace("## [Unreleased]\n", "").replace(
        "## [0.4.1]", "## [Unreleased]\n\n## [0.4.1]"
    )
    (root / "CHANGELOG.md").write_text(moved)
    with pytest.raises(release.ReleaseError, match="below a release section"):
        release.check_changelog("0.4.2")


def test_phase_post_reads_the_version_main_was_released_at(repo, monkeypatch, capsys):
    """A rerun after a failed bump runs on develop at the next development version."""
    root, fake = repo
    (root / "VERSION").write_text("0.4.3.dev1\n")
    fake.on("git", "show", "main:VERSION", out="0.4.2")
    monkeypatch.setattr(release.sys.stdin, "isatty", lambda: False, raising=False)
    assert release.main(["--phase", "post", "--skip-docs", "--confirm", "0.4.2", "--dry-run"]) == 0
    assert "Release v0.4.2, phase post" in capsys.readouterr().out


def test_files_the_docs_build_creates_stop_before_the_bump(repo):
    _, fake = repo
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("git", "status", "--porcelain", "--untracked-files=all", out="?? docs-site/new.md")
    with pytest.raises(release.ReleaseError, match="docs-site/new.md"):
        release.deploy_docs("v0.4.2")


def test_entries_left_under_unreleased_stop_the_release(repo):
    root, _ = repo
    (root / "CHANGELOG.md").write_text(
        CHANGELOG.replace("## [Unreleased]\n", "## [Unreleased]\n\n- **Late entry.**\n")
    )
    with pytest.raises(release.ReleaseError, match="Late entry"):
        release.check_changelog("0.4.2")


def test_relative_links_point_at_the_tag_and_others_are_left_alone():
    text = "[a](docs/x.md#y) [b](./CHANGELOG.md) [c](https://e.com) [d](#local) [e](.github/w.yml)"
    out = release.absolute_links(text, "v0.4.2")
    base = f"https://github.com/{release.GITHUB_REPO}/blob/v0.4.2/"
    assert f"[a]({base}docs/x.md#y)" in out
    assert f"[b]({base}CHANGELOG.md)" in out
    assert "[c](https://e.com)" in out
    assert "[d](#local)" in out
    assert f"[e]({base}.github/w.yml)" in out


def test_notes_within_the_limit_are_unchanged():
    text = "## [0.4.2] - 2026-12-01\n\n- **One.**\n"
    assert release.fit_notes(text, "v0.4.2", limit=1000) == (text, False)


def test_notes_over_the_limit_end_at_a_whole_entry_and_link_the_changelog():
    entries = [f"- **Entry {i}.** " + "x" * 300 for i in range(40)]
    text = "## [0.4.2] - 2026-12-01\n\n### Added\n\n" + "\n".join(entries) + "\n"
    notes, cut = release.fit_notes(text, "v0.4.2", limit=5000)
    assert cut
    assert len(notes) <= 5000
    assert notes.startswith("## [0.4.2] - 2026-12-01\n")
    assert f"https://github.com/{release.GITHUB_REPO}/blob/v0.4.2/CHANGELOG.md" in notes
    last = notes.rstrip().split("\n")[-1]
    assert last in entries, "the notes must end with a whole entry"


def test_the_longest_released_section_fits_github_after_cutting():
    """0.4.1's section is longer than GitHub allows; the notes built from it must fit."""
    if "## [0.4.1] - " not in (REPO_ROOT / "CHANGELOG.md").read_text():
        pytest.skip("CHANGELOG.md no longer carries the 0.4.1 section")
    original = release.ROOT
    try:
        release.ROOT = REPO_ROOT
        section = release.changelog_section("0.4.1")
        notes = release.release_notes("0.4.1")
    finally:
        release.ROOT = original
    assert len(section) > release.NOTES_LIMIT
    assert len(notes) <= release.NOTES_LIMIT


def test_next_dev_starts_the_next_patch():
    assert release.next_dev("0.4.2") == "0.4.3.dev1"
    assert release.next_dev("1.9.19") == "1.9.20.dev1"


# ------------------------------------------------- the files the script drives
def test_publish_targets_are_the_regions_the_solution_profile_check_reads():
    spec = importlib.util.spec_from_file_location(
        "sp_check", REPO_ROOT / "scripts" / "solution_profile" / "check.py"
    )
    check = importlib.util.module_from_spec(spec)
    sys.modules["sp_check"] = check  # dataclasses look their module up here
    spec.loader.exec_module(check)
    original = release.ROOT
    try:
        release.ROOT = REPO_ROOT
        targets = release.publish_targets()
    finally:
        release.ROOT = original
    assert {r for r, _, _ in targets} == check.release_regions(REPO_ROOT)
    assert all(prefix == "artifacts/lma" for _, _, prefix in targets)


def test_aws_release_sh_stops_on_failure_traces_and_leaves_the_docs_to_the_release():
    code = [
        ln.strip()
        for ln in (REPO_ROOT / "aws-release.sh").read_text().splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    assert "set -e" in code and "set -x" in code
    assert not any("docs-deploy" in ln for ln in code), (
        "make release deploys the docs once the GitHub Release is verified; "
        "aws-release.sh must not deploy them as well"
    )


def test_a_publish_line_that_is_not_public_is_refused(repo):
    root, _ = repo
    (root / "aws-release.sh").write_text("set -e\nset -x\n./publish.sh b artifacts/lma us-east-1\n")
    with pytest.raises(release.ReleaseError, match="public"):
        release.publish_targets()


def test_version_stamped_paths_are_the_files_make_version_writes():
    text = (REPO_ROOT / "Makefile").read_text()
    start = text.index("\nversion:")
    recipe = text[start : text.index("\n##@ ", start)]
    echoed = set(re.findall(r'^\t@echo "  ([^"$]+)"$', recipe, re.M))
    assert "$(VERSION_FILE)" in recipe and "--stamp-version" in recipe
    assert echoed | {"VERSION", "solution-profile/solution-profile.yaml"} == set(
        release.VERSION_STAMPED
    )


def test_the_make_target_passes_every_option():
    text = (REPO_ROOT / "Makefile").read_text()
    recipe = text[text.index("\nrelease:") :].split("\n\n", 1)[0]
    for flag in ("--phase", "--dry-run", "--skip-docs", "--skip-bump", "--confirm"):
        assert flag in recipe, f"make release does not pass {flag}"
    # The account id stays out of argv: the script reads it from the environment.
    assert "--account" not in recipe
    assert 'os.environ.get("RELEASE_ACCOUNT_ID")' in SCRIPT.read_text()


def test_no_account_id_shaped_number_in_the_release_tooling():
    paths = [
        SCRIPT,
        Path(__file__),
        REPO_ROOT / "aws-release.sh",
        REPO_ROOT / "docs" / "release-runbook.md",
        REPO_ROOT / ".claude" / "skills" / "release" / "SKILL.md",
        REPO_ROOT / ".claude" / "skills" / "prep-develop-for-release" / "SKILL.md",
    ]
    twelve = re.compile("(?<![0-9])" + "[0-9]" + "{12}(?![0-9])")
    for path in paths:
        assert not twelve.search(path.read_text()), f"{path.name}: a 12-digit number"


# ---------------------------------------------------------------- preflight
def test_preflight_git_passes_on_a_synced_prepared_develop(repo, capsys):
    _, fake = repo
    healthy_git(fake)
    release.preflight_git("0.4.2")
    out = capsys.readouterr().out
    assert "ok: develop and main match" in out
    assert "ok: v0.4.2 exists nowhere yet" in out
    assert fake.ran("make", "--no-print-directory", "solution-profile-check")
    assert not any(c[:2] in (["git", "push"], ["git", "merge"]) for c in fake.calls)


def test_preflight_git_stops_when_a_remote_develop_differs(repo):
    _, fake = repo
    healthy_git(fake)
    fake.on_call(
        "git", "rev-parse", fn=lambda c: (0, "b" * 40 if c[-1] == "github/develop" else "a" * 40)
    )
    fake.on("git", "rev-parse", "--abbrev-ref", "HEAD", out="develop")
    with pytest.raises(release.ReleaseError, match="`develop` differs"):
        release.preflight_git("0.4.2")


def test_preflight_git_stops_when_main_has_commits_develop_lacks(repo):
    _, fake = repo
    healthy_git(fake).on("git", "merge-base", "--is-ancestor", rc=1)
    with pytest.raises(release.ReleaseError, match="merge main into develop"):
        release.preflight_git("0.4.2")


def test_preflight_git_stops_when_the_tag_exists_on_a_remote(repo):
    _, fake = repo
    healthy_git(fake).on("git", "ls-remote", "--tags", "github", out="x\trefs/tags/v0.4.2")
    with pytest.raises(release.ReleaseError, match="already exists on github"):
        release.preflight_git("0.4.2")


def test_preflight_git_stops_when_gh_cannot_reach_the_repository(repo):
    _, fake = repo
    healthy_git(fake).on("gh", "api", rc=1, out="HTTP 403")
    with pytest.raises(release.ReleaseError, match="gh cannot read"):
        release.preflight_git("0.4.2")


def test_preflight_git_stops_when_the_solution_profile_check_fails(repo):
    _, fake = repo
    healthy_git(fake).on("make", "--no-print-directory", "solution-profile-check", rc=1)
    with pytest.raises(release.ReleaseError, match="solution-profile-check"):
        release.preflight_git("0.4.2")


def test_a_dirty_tree_is_a_warning_in_a_dry_run_and_a_stop_otherwise(repo, monkeypatch, capsys):
    _, fake = repo
    healthy_git(fake).on("git", "status", out=" M x")
    with pytest.raises(release.ReleaseError, match="not clean"):
        release.preflight_git("0.4.2")
    monkeypatch.setattr(release, "DRY_RUN", True)
    release.preflight_git("0.4.2")
    assert "WARNING: The working tree is not clean" in capsys.readouterr().out


def _install_cli(root: Path, lib: Path, version: str = "0.4.2") -> Path:
    bin_dir = root / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    cli = bin_dir / "lma"
    cli.write_text(f"#!{bin_dir / 'python'}\n")
    (bin_dir / "python").write_text("")
    return cli


def test_the_cli_must_report_this_version(repo):
    root, fake = repo
    _install_cli(root, root / "lib")
    fake.on(str(root / ".venv" / "bin" / "lma"), "--version", out="lma-cli, version 0.4.1")
    with pytest.raises(release.ReleaseError, match="not 0.4.2"):
        release.check_cli("0.4.2")


def test_the_cli_must_be_installed_from_this_checkout(repo):
    root, fake = repo
    _install_cli(root, root / "lib")
    fake.on(str(root / ".venv" / "bin" / "lma"), "--version", out="lma-cli, version 0.4.2")
    fake.on(str(root / ".venv" / "bin" / "python"), out="/elsewhere/lib/lma_sdk/__init__.py")
    with pytest.raises(release.ReleaseError, match="outside this checkout"):
        release.check_cli("0.4.2")
    inside = f"{root}/lib/lma_sdk/lma_sdk/__init__.py\n{root}/lib/lma_cli_pkg/lma_cli/__init__.py"
    fake.on(str(root / ".venv" / "bin" / "python"), out=inside)
    release.check_cli("0.4.2")


IDENTITY = '{"Account": "%s", "Arn": "arn:aws:sts::%s:assumed-role/Release/me"}'


def _account() -> str:
    # Built at run time, so this file holds no account-id-shaped number.
    return "1" * 6 + "2" * 6


def test_a_dry_run_without_usable_credentials_says_so(repo, monkeypatch, capsys):
    _, fake = repo
    monkeypatch.setattr(release, "DRY_RUN", True)
    fake.on("aws", "sts", rc=255, out="")
    assert "no credentials" in release.check_credentials(None)
    assert "no usable credentials" in capsys.readouterr().out


def test_an_env_shebang_names_the_interpreter_after_env(repo, monkeypatch):
    root, fake = repo
    bin_dir = root / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "lma"
    cli.write_text("#!/usr/bin/env python3\n")
    monkeypatch.setattr(release, "find_cli", lambda: cli)
    fake.on(str(cli), "--version", out="lma-cli, version 0.4.2")
    fake.on("python3", out=f"{root}/lib/lma_sdk/a.py\n{root}/lib/lma_cli_pkg/b.py")
    release.check_cli("0.4.2")
    assert fake.ran("python3", "-c")


def test_credentials_for_another_account_are_refused(repo, monkeypatch):
    _, fake = repo
    acct = _account()
    fake.on("aws", "sts", out=IDENTITY % (acct, acct))
    with pytest.raises(release.ReleaseError, match="not RELEASE_ACCOUNT_ID"):
        release.check_credentials("9" * 12)


def test_an_account_id_in_a_tracked_file_is_refused(repo):
    _, fake = repo
    acct = _account()
    fake.on("aws", "sts", out=IDENTITY % (acct, acct))
    fake.on("git", "grep", out="docs/somewhere.md")
    with pytest.raises(release.ReleaseError, match="docs/somewhere.md"):
        release.check_credentials(acct)
    fake.on("git", "grep", rc=1, out="")
    assert acct in release.check_credentials(acct)


def test_confirmation(repo, monkeypatch):
    monkeypatch.setattr(release, "CONFIRMED", "0.4.1")
    with pytest.raises(release.ReleaseError, match="does not match"):
        release.confirm("0.4.2", "x", assume_yes=False)
    monkeypatch.setattr(release, "CONFIRMED", "")
    monkeypatch.setattr(release.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(release.ReleaseError, match="CONFIRM=0.4.2"):
        release.confirm("0.4.2", "x", assume_yes=False)
    monkeypatch.setattr(release, "CONFIRMED", "0.4.2")
    release.confirm("0.4.2", "x", assume_yes=False)


# ------------------------------------------------------------------- phases
def test_phase_git_merges_tags_and_pushes_in_that_order(repo):
    _, fake = repo
    release.phase_git("0.4.2", assume_yes=True, standalone=False)
    mutating = [c for c in fake.calls if c[1] in ("switch", "merge", "tag", "push")]
    assert mutating == [
        ["git", "switch", "main"],
        ["git", "merge", "--no-ff", "develop", "-m", "Merge branch 'develop' v0.4.2"],
        ["git", "tag", "v0.4.2"],
        ["git", "push", "origin", "main"],
        ["git", "push", "github", "main"],
        ["git", "push", "origin", "v0.4.2"],
        ["git", "push", "github", "v0.4.2"],
    ]


def test_a_dry_run_of_every_phase_changes_nothing(repo, monkeypatch, capsys):
    _, fake = repo
    healthy_git(fake)
    monkeypatch.setattr(release, "start_publisher", lambda log: pytest.fail("published"))
    for key in ("AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert release.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "$ git push github v0.4.2" in out
    assert "$ make docs-deploy" in out
    assert "$ make version V=0.4.3.dev1" in out
    changes = {"switch", "merge", "tag", "push", "commit", "add", "checkout"}
    assert not [c for c in fake.calls if c[0] == "git" and c[1] in changes and c[2:3] != ["--list"]]
    assert not [c for c in fake.calls if c[0] == "gh" and c[2] in ("create", "edit")]
    assert not fake.ran("make", "--no-print-directory", "docs-deploy")
    assert not fake.ran("make", "--no-print-directory", "version")


TEMPLATE = """AWSTemplateFormatVersion: "2010-09-09"
Description: Amazon Transcribe Live Meeting Assist - LMA (v{version}) (SO9497)
Resources:
  A:
    Properties:
      TemplateURL: {base}/{nested}/lma-ai-stack/{nested}/template.yaml
  B:
    Properties:
      TemplateURL: {base}/{nested}/lma-vpc-stack/template.yaml
"""


def _serve(monkeypatch, version="0.4.2", nested="0.4.2", status=200):
    def fetch(url):
        base = url.rsplit("/", 1)[0]
        return TEMPLATE.format(version=version, base=base, nested=nested)

    monkeypatch.setattr(release, "fetch", fetch)
    monkeypatch.setattr(release, "url_status", lambda url: status)


def test_verify_accepts_every_region_at_this_version(repo, monkeypatch):
    _serve(monkeypatch)
    assert release.verify_artifacts("0.4.2") == []


def test_verify_reports_an_old_template_a_stale_nested_prefix_and_a_private_object(
    repo, monkeypatch
):
    _serve(monkeypatch, version="0.4.1")
    assert all("Description" in p for p in release.verify_artifacts("0.4.2"))
    _serve(monkeypatch, nested="0.4.1")
    assert all("outside artifacts/lma/0.4.2/" in p for p in release.verify_artifacts("0.4.2"))
    _serve(monkeypatch, status=403)
    problems = release.verify_artifacts("0.4.2")
    assert problems and all("returned 403" in p for p in problems)


class FakePublisher:
    """Writes a scripted log, one chunk per poll, then exits with ``rc``."""

    def __init__(self, log_path: Path, chunks: list[str], rc: int = 0):
        self.log_path, self.chunks, self.rc = log_path, list(chunks), rc

    def poll(self):
        if self.chunks:
            with self.log_path.open("a") as f:
                f.write(self.chunks.pop(0))
            return None
        return self.rc


def test_watch_publish_reports_each_region_and_the_exit_code(repo, capsys):
    root, _ = repo
    log = root / "publish.log"
    log.write_text("")
    chunks = [
        "+ ./publish.sh aws-ml-blog artifacts/lma us-east-1 public\n▶ lma-ai-stack\n",
        "+ ./publish.sh aws-ml-blog artifacts/lma us-west-2 public\n",
    ]
    assert release.watch_publish(FakePublisher(log, chunks, rc=1), log, 0.0) == 1
    out = capsys.readouterr().out
    assert "[1/4] us-east-1 publishing" in out
    assert "[1/4] us-east-1 done" in out
    assert "[2/4] us-west-2 publishing" in out
    assert "[2/4] us-west-2 FAILED (exit 1)" in out


def test_a_failed_publish_leaves_the_release_a_draft(repo, monkeypatch):
    root, fake = repo
    healthy_git(fake)
    fake.on("git", "rev-parse", "--verify", out="a" * 40)
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")
    monkeypatch.setattr(release, "check_cli", lambda v: None)
    monkeypatch.setattr(release, "check_credentials", lambda a: "account X")

    def publisher(log):
        log.write("+ ./publish.sh aws-ml-blog artifacts/lma us-east-1 public\nERROR boom\n")
        log.flush()
        return FakePublisher(root / "unused", [], rc=1)

    monkeypatch.setattr(release, "start_publisher", publisher)
    with pytest.raises(release.ReleaseError, match="stays a draft"):
        release.phase_publish("0.4.2", None, assume_yes=True)
    assert fake.ran("gh", "release", "create", "v0.4.2", "--draft")
    assert not any("--draft=false" in c for c in fake.calls)


def test_a_failed_draft_stops_before_anything_is_published(repo, monkeypatch):
    _, fake = repo
    healthy_git(fake)
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")
    fake.on("gh", "release", "create", rc=1, out="HTTP 403")
    monkeypatch.setattr(release, "check_cli", lambda v: None)
    monkeypatch.setattr(release, "check_credentials", lambda a: "account X")
    monkeypatch.setattr(release, "start_publisher", lambda log: pytest.fail("published"))
    with pytest.raises(release.ReleaseError, match="release create"):
        release.phase_publish("0.4.2", None, assume_yes=True)


def test_the_skip_flags_reach_the_post_phase_from_every_phase(repo, monkeypatch):
    root, fake = repo
    healthy_git(fake)
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")
    monkeypatch.setattr(release, "check_cli", lambda v: None)
    monkeypatch.setattr(release, "check_credentials", lambda a: "account X")
    monkeypatch.setattr(release, "start_publisher", lambda log: FakePublisher(root / "u", [], 0))
    monkeypatch.setattr(release, "verify_artifacts", lambda v: [])
    posted = []
    monkeypatch.setattr(release, "phase_post", lambda *a: posted.append(a))
    release.phase_publish("0.4.2", None, assume_yes=True, skip_docs=True, skip_bump=False)
    assert posted == [("0.4.2", True, False)]


def test_a_signed_out_gh_stops_the_publish_phase(repo, monkeypatch):
    _, fake = repo
    healthy_git(fake)
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")
    fake.on("gh", "api", rc=1, out="HTTP 403")
    with pytest.raises(release.ReleaseError, match="gh cannot read"):
        release.preflight_publish("0.4.2", None)


def test_the_release_is_published_only_after_verification(repo, monkeypatch):
    root, fake = repo
    healthy_git(fake)
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")
    monkeypatch.setattr(release, "check_cli", lambda v: None)
    monkeypatch.setattr(release, "check_credentials", lambda a: "account X")
    monkeypatch.setattr(release, "start_publisher", lambda log: FakePublisher(root / "u", [], 0))
    monkeypatch.setattr(release, "verify_artifacts", lambda v: ["us-east-1: returned 404"])
    with pytest.raises(release.ReleaseError, match="stays a draft"):
        release.phase_publish("0.4.2", None, assume_yes=True)
    assert not any("--draft=false" in c for c in fake.calls)

    posted = []
    monkeypatch.setattr(release, "verify_artifacts", lambda v: [])
    monkeypatch.setattr(release, "phase_post", lambda v, *flags: posted.append(v))
    fake.on("gh", "release", "view", out="true")  # the draft from the first run
    release.phase_publish("0.4.2", None, assume_yes=True)
    assert fake.ran("gh", "release", "edit", "v0.4.2", "--title")
    assert fake.ran("gh", "release", "edit", "v0.4.2", "--draft=false", "--latest")
    gh_calls = [c for c in fake.calls if c[0] == "gh"]
    assert all(c[c.index("-R") + 1] == release.GITHUB_REPO for c in gh_calls if "-R" in c)
    named = [c for c in gh_calls if "-R" in c or f"repos/{release.GITHUB_REPO}" in c]
    assert named == gh_calls, "gh must name the GitHub repository; origin is GitLab"
    assert posted == ["0.4.2"]


def test_the_bump_commits_only_the_stamped_files(repo, monkeypatch):
    root, fake = repo
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("git", "show", "HEAD:VERSION", out="0.4.2")
    stamped = "\n".join(f" M {p}" for p in release.VERSION_STAMPED)
    fake.on("git", "status", "--porcelain", "--untracked-files=all", out=stamped)
    release.bump_develop("0.4.2")
    assert fake.ran("make", "--no-print-directory", "version", "V=0.4.3.dev1")
    assert fake.ran("make", "--no-print-directory", "solution-profile-check")
    assert ["git", "add", "--", *release.VERSION_STAMPED] in fake.calls
    assert ["git", "commit", "-m", "chore(version): bump version to 0.4.3.dev1"] in fake.calls
    assert fake.ran("git", "push", "github", "develop")


def test_a_rerun_after_a_stopped_bump_refuses_the_dirty_tree(repo):
    """make version's leftovers must not read as an earlier, finished bump."""
    _, fake = repo
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("git", "status", "--porcelain", out=" M VERSION")
    with pytest.raises(release.ReleaseError, match="not clean"):
        release.bump_develop("0.4.2")
    assert not fake.ran("git", "push")


def test_the_bump_reads_the_committed_version(repo):
    root, fake = repo
    (root / "VERSION").write_text("0.4.3.dev1\n")  # not what HEAD holds
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("git", "show", "HEAD:VERSION", out="0.4.2")
    stamped = "\n".join(f" M {p}" for p in release.VERSION_STAMPED)
    fake.on("git", "status", "--porcelain", "--untracked-files=all", out=stamped)
    release.bump_develop("0.4.2")
    assert fake.ran("make", "--no-print-directory", "version", "V=0.4.3.dev1")


def test_the_bump_refuses_a_file_make_version_does_not_stamp(repo):
    _, fake = repo
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("git", "show", "HEAD:VERSION", out="0.4.2")
    fake.on("git", "status", "--porcelain", "--untracked-files=all", out=" M VERSION\n M x.md")
    with pytest.raises(release.ReleaseError, match="x.md"):
        release.bump_develop("0.4.2")
    assert not fake.ran("git", "commit")


def test_the_bump_stops_when_the_remote_develops_differ(repo):
    _, fake = repo
    fake.on_call(
        "git", "rev-parse", fn=lambda c: (0, "b" * 40 if c[-1] == "github/develop" else "a" * 40)
    )
    with pytest.raises(release.ReleaseError, match="develop differs between the remotes"):
        release.bump_develop("0.4.2")
    assert not fake.ran("make")


def test_docs_build_side_effects_are_restored_after_the_deploy(repo, capsys):
    _, fake = repo
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("git", "diff", "--name-only", out="docs-site/astro.config.mjs")
    release.deploy_docs("v0.4.2")
    assert fake.ran("make", "--no-print-directory", "docs-deploy")
    assert ["git", "checkout", "--", "docs-site/astro.config.mjs"] in fake.calls
    assert "fix these on develop" in capsys.readouterr().out


def test_a_failed_docs_deploy_still_restores_the_tree(repo):
    _, fake = repo
    fake.on("git", "rev-parse", out="a" * 40)
    fake.on("make", "--no-print-directory", "docs-deploy", rc=2)
    fake.on("git", "diff", "--name-only", out="docs-site/astro.config.mjs")
    with pytest.raises(release.ReleaseError, match="docs-deploy failed"):
        release.deploy_docs("v0.4.2")
    assert ["git", "checkout", "--", "docs-site/astro.config.mjs"] in fake.calls


def test_phase_post_on_its_own_needs_the_confirmation(repo, monkeypatch, capsys):
    _, fake = repo
    fake.on("git", "show", "main:VERSION", out="0.4.2")
    monkeypatch.setattr(release.sys.stdin, "isatty", lambda: False, raising=False)
    assert release.main(["--phase", "post"]) == 1
    out = capsys.readouterr().out
    assert "deploy the docs from v0.4.2 and push develop at 0.4.3.dev1" in out
    assert "CONFIRM=0.4.2" in out
    assert fake.calls == [["git", "show", "main:VERSION"]]


def test_a_whole_run_checks_the_credentials_once(repo, monkeypatch):
    _, fake = repo
    healthy_git(fake)
    checks = []
    monkeypatch.setattr(release, "check_cli", lambda v: checks.append("cli"))
    monkeypatch.setattr(release, "check_credentials", lambda a: checks.append("creds") or "X")
    monkeypatch.setattr(release, "phase_publish", lambda *a, **k: None)
    release.phase_all("0.4.2", None, assume_yes=True)
    assert checks == ["cli", "creds"]
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")  # the tag is pushed now
    assert release.preflight_publish("0.4.2", None, identity="X") == "X"
    assert checks == ["cli", "creds"]


def test_docs_are_deployed_only_from_the_tag(repo):
    _, fake = repo
    fake.on_call("git", "rev-parse", fn=lambda c: (0, "a" * 40 if c[-1] == "HEAD" else "b" * 40))
    with pytest.raises(release.ReleaseError, match="HEAD is not v0.4.2"):
        release.deploy_docs("v0.4.2")
    assert not fake.ran("make")


def test_the_runbook_is_reachable_and_names_the_script_and_skills():
    doc = (REPO_ROOT / "docs" / "release-runbook.md").read_text()
    assert doc.startswith('---\ntitle: "Release Runbook"\n---')
    for cited in (
        "scripts/release.py",
        "aws-release.sh",
        ".claude/skills/release/SKILL.md",
        ".claude/skills/prep-develop-for-release/SKILL.md",
    ):
        assert cited in doc, f"docs/release-runbook.md does not name {cited}"
        assert (REPO_ROOT / cited).exists(), f"docs/release-runbook.md names missing {cited}"
    assert "(release-runbook.md)" in (REPO_ROOT / "docs" / "INDEX.md").read_text()
    assert (
        '{ label: "Release Runbook", slug: "release-runbook" }'
        in (REPO_ROOT / "docs-site" / "astro.config.mjs").read_text()
    )


def test_preflight_git_stops_on_a_branch_other_than_develop(repo):
    """The checks read the working tree and the merge takes develop; they must agree."""
    _, fake = repo
    healthy_git(fake).on("git", "rev-parse", "--abbrev-ref", "HEAD", out="release/0.4.2")
    with pytest.raises(release.ReleaseError, match="not develop"):
        release.preflight_git("0.4.2")


def test_confirm_at_a_terminal_still_shows_the_account_without_the_account_id(repo, monkeypatch):
    monkeypatch.setattr(release, "CONFIRMED", "0.4.2")
    monkeypatch.setattr(release.sys.stdin, "isatty", lambda: True, raising=False)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda p: prompts.append(p) or "0.4.2")
    release.confirm("0.4.2", "using account X", assume_yes=False, account_named=False)
    assert prompts and "using account X" in prompts[0]
    prompts.clear()
    release.confirm("0.4.2", "using account X", assume_yes=False, account_named=True)
    assert prompts == []


def test_confirm_without_a_terminal_needs_the_account_id_for_a_publishing_step(repo, monkeypatch):
    monkeypatch.setattr(release, "CONFIRMED", "0.4.2")
    monkeypatch.setattr(release.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(release.ReleaseError, match="RELEASE_ACCOUNT_ID"):
        release.confirm("0.4.2", "x", assume_yes=False, account_named=False)
    release.confirm("0.4.2", "x", assume_yes=False, account_named=True)


def test_image_links_point_at_the_raw_file():
    out = release.absolute_links("![shot](images/a.png) [doc](docs/a.md)", "v0.4.2")
    assert f"![shot](https://github.com/{release.GITHUB_REPO}/raw/v0.4.2/images/a.png)" in out
    assert f"[doc](https://github.com/{release.GITHUB_REPO}/blob/v0.4.2/docs/a.md)" in out


def test_the_publisher_runs_in_its_own_process_group_and_is_stopped_with_it(
    repo, monkeypatch, tmp_path
):
    """Stopping only bash would leave publish.sh and the builds under it running."""
    script = tmp_path / "aws-release.sh"
    script.write_text("set -e\nset -x\nsleep 30 &\nwait\n")
    monkeypatch.setattr(release, "publisher_env", lambda: None)
    with (tmp_path / "log").open("w") as log:
        publisher = release.start_publisher(log)
    assert release.os.getpgid(publisher.pid) == publisher.pid
    release.stop_publisher(publisher)
    assert publisher.returncode is not None
    # bash is reaped by wait(); its background child may take a moment longer to go.
    deadline = time.time() + 5
    while True:
        try:
            release.os.killpg(publisher.pid, 0)
        except ProcessLookupError:
            break
        assert time.time() < deadline, "the publisher's process group outlived the stop"
        time.sleep(0.05)


def test_a_failure_while_watching_stops_the_whole_publisher(repo, monkeypatch):
    root, fake = repo
    healthy_git(fake)
    fake.on("git", "ls-remote", out="a\trefs/tags/v0.4.2")
    monkeypatch.setattr(release, "check_cli", lambda v: None)
    monkeypatch.setattr(release, "check_credentials", lambda a: "account X")
    stopped = []
    monkeypatch.setattr(release, "start_publisher", lambda log: FakePublisher(root / "u", [], 0))
    monkeypatch.setattr(release, "stop_publisher", lambda p: stopped.append(p))

    def interrupted(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(release, "watch_publish", interrupted)
    with pytest.raises(KeyboardInterrupt):
        release.phase_publish("0.4.2", None, assume_yes=True)
    assert len(stopped) == 1
