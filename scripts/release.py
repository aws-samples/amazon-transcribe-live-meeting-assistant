#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Release develop: merge to main, tag, publish the templates, create the GitHub Release.

Run from the repository root, on a develop that the prep-develop-for-release skill has
prepared (VERSION final, CHANGELOG section cut, solution profile reviewed, pushed to
both remotes).

Paste the publishing account's temporary credentials into the shell first, then

    make release CONFIRM=<x.y.z>      # everything: all checks first (including the
                                      #   credentials), then merge, tag, push, draft
                                      #   release, publish, verify, publish release,
                                      #   docs-deploy, develop to <x.y.z+1>.dev1
    make release DRY_RUN=1            # print the plan and run the read-only checks

To resume after a failure, run one phase on its own:

    make release PHASE=git            # preflight, merge, tag, push
    make release PHASE=publish        # check the CLI and account, draft release,
                                      #   publish, verify, publish release, then
                                      #   phase post
    make release PHASE=post           # docs-deploy from the tag, then develop to
                                      #   <next>.dev1 (SKIP_DOCS=1, SKIP_BUMP=1)

While the templates upload, the script prints each Region's start and end, a heartbeat
every minute with the publisher's latest status line, and a warning if the publisher
has written nothing for five minutes. The publisher's full output goes to
scratch/release-<x.y.z>-publish.log, which git ignores.

The confirmation prompt names the account and role the credentials belong to, so
typing the version there also confirms the account. RELEASE_ACCOUNT_ID (or --account),
when set, makes that a strict check instead. Without it, a step that publishes still
shows the prompt at a terminal even with CONFIRM=<x.y.z>, and refuses CONFIRM= where
there is no terminal, because nobody would see the account. The id is never written
into this file, because this repository is public; the preflight also refuses to
publish when the account id appears in any tracked file.

The GitHub Release is created as a draft before the templates upload, and is published
only once every Region's template, and every nested template it names, resolves
without credentials, so a public release never points at a 404. Publishing it starts
the solution-profile-release workflow, which attaches the profile tarball.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: origin is the GitLab mirror and github the public repository; both get every push.
REMOTES = ("origin", "github")
#: gh would otherwise pick a repository from the remotes, and origin is not GitHub.
GITHUB_REPO = "aws-samples/amazon-transcribe-live-meeting-assistant"
RELEASE_SCRIPT_NAME = "aws-release.sh"
LOG_DIR_NAME = "scratch"
FINAL = re.compile(r"^\d+\.\d+\.\d+$")
#: GitHub refuses a release body longer than this many characters.
NOTES_LIMIT = 125_000
#: Every path ``make version`` writes. The post phase commits these and nothing else.
VERSION_STAMPED = (
    "VERSION",
    "lib/lma_sdk/pyproject.toml",
    "lib/lma_sdk/lma_sdk/__init__.py",
    "lib/lma_cli_pkg/pyproject.toml",
    "lib/lma_cli_pkg/lma_cli/__init__.py",
    "solution-profile/solution-profile.yaml",
)
MAIN_TEMPLATE = "lma-main.yaml"

DRY_RUN = False
CONFIRMED = ""


class ReleaseError(Exception):
    pass


def say(msg: str) -> None:
    print(msg, flush=True)


def release_script() -> Path:
    return ROOT / RELEASE_SCRIPT_NAME


def _exec(cmd: list[str], env: dict | None = None, capture: bool = True):
    """The one place a command is started; the tests replace it."""
    return subprocess.run(
        cmd,
        cwd=ROOT,
        capture_output=capture,
        text=True,
        env=env or os.environ.copy(),
        check=False,
    )


def run(cmd: list[str], *, mutate: bool = False, check: bool = True, env=None) -> str:
    """Run a command and return its stdout. A mutating command is only printed under --dry-run."""
    shown = " ".join(shlex.quote(c) for c in cmd)
    if mutate:
        say(f"  $ {shown}")
        if DRY_RUN:
            return ""
    proc = _exec(cmd, env=env)
    if check and proc.returncode != 0:
        detail = (proc.stderr or "").strip() or (proc.stdout or "").strip()
        raise ReleaseError(f"`{shown}` failed ({proc.returncode}):\n{detail}")
    return (proc.stdout or "").strip()


def succeeds(cmd: list[str]) -> bool:
    """Run a read-only command and report only whether it exited 0."""
    return _exec(cmd).returncode == 0


def git(*args: str, mutate: bool = False, check: bool = True) -> str:
    env = os.environ.copy()
    if mutate:
        # Shared-branch guards (the Makefile's commit helper, and any local hook a
        # maintainer installs that honours the same variable) refuse direct writes to
        # main and develop; a release is the deliberate exception.
        env["ALLOW_SHARED_BRANCH"] = "1"
    return run(["git", *args], mutate=mutate, check=check, env=env)


def gh(*args: str, mutate: bool = False, check: bool = True) -> str:
    return run(["gh", *args, "-R", GITHUB_REPO], mutate=mutate, check=check)


def make(*args: str, stream: bool = False) -> subprocess.CompletedProcess:
    """Run a make target; with stream=True its output goes straight to the terminal."""
    return _exec(["make", "--no-print-directory", *args], capture=not stream)


def soft(problem: str) -> None:
    """Stop a real run; under --dry-run report the problem and carry on."""
    if not DRY_RUN:
        raise ReleaseError(problem)
    say(f"  WARNING: {problem} (a real run stops here)")


# --------------------------------------------------------------------- inputs
def read_version(released: bool = False) -> str:
    """The release's version: VERSION in the working tree, or main's for phase post.

    Phase post runs after the release, often on develop at the next development
    version (a rerun after a failed bump), so it reads the version main was released at.
    """
    if released:
        v = git("show", "main:VERSION", check=False).strip()
        if not FINAL.match(v):
            raise ReleaseError(
                f"main's VERSION is {v!r}, not a final X.Y.Z; phase post follows a release."
            )
        return v
    v = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    if not FINAL.match(v):
        raise ReleaseError(
            f"VERSION is {v!r}, not a final X.Y.Z. Run the prep-develop-for-release "
            "skill first (it stamps the version with `make version V=<x.y.z>`)."
        )
    return v


def changelog_lines() -> list[str]:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n")


def changelog_section(version: str) -> str:
    """The CHANGELOG section for the version, from its heading to the next ``## [``."""
    lines = changelog_lines()
    head = re.compile(rf"^## \[{re.escape(version)}\](.*)$")
    start = next((i for i, line in enumerate(lines) if head.match(line)), None)
    if start is None:
        raise ReleaseError(
            f"CHANGELOG.md has no `## [{version}] - <YYYY-MM-DD>` section. Cut it first "
            "(prep-develop-for-release, Step 4)."
        )
    if not re.fullmatch(r" - \d{4}-\d{2}-\d{2}", head.match(lines[start]).group(1)):
        raise ReleaseError(
            f"The CHANGELOG heading `{lines[start]}` is not `## [{version}] - <YYYY-MM-DD>`."
        )
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].startswith("## [")),
        len(lines),
    )
    return "\n".join(lines[start:end]).rstrip() + "\n"


def unreleased_entries() -> list[str]:
    """Non-blank lines under ``## [Unreleased]``; a release ships with that section empty.

    The heading itself must be there, above every release section, for the next
    change's entry to go under.
    """
    lines = changelog_lines()
    try:
        start = lines.index("## [Unreleased]")
    except ValueError:
        raise ReleaseError(
            "CHANGELOG.md has no `## [Unreleased]` heading; add an empty one above the "
            "release section (prep-develop-for-release, Step 4)."
        ) from None
    first_release = next((i for i, ln in enumerate(lines) if re.match(r"^## \[\d", ln)), None)
    if first_release is not None and first_release < start:
        raise ReleaseError("CHANGELOG.md's `## [Unreleased]` heading is below a release section.")
    body = []
    for line in lines[start + 1 :]:
        if line.startswith("## ["):
            break
        if line.strip():
            body.append(line)
    return body


def section_date(section: str) -> str:
    return section.split("\n", 1)[0].rsplit(" - ", 1)[1]


_RELATIVE_LINK = re.compile(r"(!?)\[([^\]]*)\]\((?!https?:|#|mailto:)([^)\s]+)\)")


def absolute_links(text: str, tag: str) -> str:
    """Point the CHANGELOG's repository-relative links at the tag.

    In a GitHub Release body a relative link resolves against the release page, so
    `docs/x.md` would 404. An image needs the raw file to render inline.
    """

    def point(m: re.Match) -> str:
        kind = "raw" if m.group(1) else "blob"
        path = m.group(3).removeprefix("./")
        return f"{m.group(1)}[{m.group(2)}](https://github.com/{GITHUB_REPO}/{kind}/{tag}/{path})"

    return _RELATIVE_LINK.sub(point, text)


def fit_notes(text: str, tag: str, limit: int = NOTES_LIMIT) -> tuple[str, bool]:
    """Cut notes longer than GitHub allows at an entry boundary, saying where the rest is."""
    if len(text) <= limit:
        return text, False
    heading, _, body = text.partition("\n")
    note = (
        f"\n_These notes are cut short at the length GitHub allows for a release. The "
        f"complete notes for {tag} are in "
        f"[CHANGELOG.md](https://github.com/{GITHUB_REPO}/blob/{tag}/CHANGELOG.md)._\n"
    )
    budget = limit - len(heading) - 1 - len(note) - 1
    lines = body.split("\n")
    kept: list[str] = []
    size = 0
    cut = 0
    for i, line in enumerate(lines):
        if size + len(line) + 1 > budget:
            break
        size += len(line) + 1
        kept.append(line)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        # An entry ends where the next line starts a new entry or a heading.
        if nxt.startswith(("- ", "#")) or not nxt.strip():
            cut = len(kept)
    trimmed = "\n".join(kept[:cut]).strip()
    return f"{heading}\n{note}\n{trimmed}\n", True


def release_notes(version: str) -> str:
    tag = f"v{version}"
    notes, _ = fit_notes(absolute_links(changelog_section(version), tag), tag)
    return notes


def publish_targets() -> list[tuple[str, str, str]]:
    """(region, bucket basename, prefix) for each ``./publish.sh`` line of aws-release.sh."""
    targets = []
    for line in release_script().read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not re.match(r"^(\./)?publish\.sh\s", stripped):
            continue
        args = shlex.split(stripped)
        if len(args) != 5 or args[4] != "public":
            raise ReleaseError(
                f"{RELEASE_SCRIPT_NAME}: `{stripped}` is not "
                "`./publish.sh <bucket basename> <prefix> <region> public`."
            )
        targets.append((args[3], args[1], args[2]))
    if not targets:
        raise ReleaseError(f"No `./publish.sh` lines in {RELEASE_SCRIPT_NAME}.")
    return targets


def base_url(region: str, basename: str, prefix: str) -> str:
    return f"https://s3.{region}.amazonaws.com/{basename}-{region}/{prefix}"


# ------------------------------------------------------------------ preflight
def check_release_script() -> None:
    text = release_script().read_text(encoding="utf-8")
    code = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if "set -e" not in code or "set -x" not in code:
        raise ReleaseError(
            f"{RELEASE_SCRIPT_NAME} must run with `set -e` (stop at the first failed Region) "
            "and `set -x` (the progress report reads each Region's command from its trace)."
        )
    regions = ", ".join(r for r, _, _ in publish_targets())
    say(f"  ok: {RELEASE_SCRIPT_NAME} publishes to {regions}")


def check_changelog(version: str) -> None:
    section = changelog_section(version)
    leftover = unreleased_entries()
    if leftover:
        raise ReleaseError(
            f"CHANGELOG.md's [Unreleased] section has {len(leftover)} line(s); they would ship "
            f"in v{version} without being in its notes. Move them into the {version} "
            f"section (prepare-changelog), first line:\n  {leftover[0][:160]}"
        )
    date = section_date(section)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if date != today:
        say(f"  note: the {version} heading is dated {date}; today (UTC) is {today}")
    notes = absolute_links(section, f"v{version}")
    _, cut = fit_notes(notes, f"v{version}")
    if cut:
        say(
            f"  note: the {version} section is {len(notes):,} characters, over GitHub's "
            f"{NOTES_LIMIT:,}; the release notes end at the last whole entry that fits and "
            "link to CHANGELOG.md for the rest"
        )
    say(f"  ok: CHANGELOG.md has the {version} section and an empty [Unreleased]")


def check_gh() -> bool:
    """Whether gh can read the repository; a real run stops when it cannot."""
    reach = _exec(["gh", "api", f"repos/{GITHUB_REPO}", "-q", ".full_name"])
    if reach.returncode == 0:
        return True
    detail = ((reach.stderr or "") + (reach.stdout or "")).strip().splitlines()
    soft(
        f"gh cannot read {GITHUB_REPO}, so the GitHub Release could not be created "
        f"(sign in, or authorise the token for the organisation): {detail[0] if detail else ''}"
    )
    return False


def preflight_git(version: str) -> None:
    say("Preflight (git)")
    branch = git("rev-parse", "--abbrev-ref", "HEAD", check=False)
    if branch != "develop":
        # VERSION, CHANGELOG.md and the profile check read the working tree, and the
        # merge takes local develop: they must be the same commit.
        soft(f"HEAD is {branch!r}, not develop; run `git switch develop` first.")
    if git("status", "--porcelain"):
        soft("The working tree is not clean.")
    for remote in REMOTES:
        # Raises if a fetch fails, so a stale remote-tracking ref cannot pass.
        git("fetch", "--quiet", remote)
    for branch in ("develop", "main"):
        shas = {}
        for ref in (branch, *(f"{r}/{branch}" for r in REMOTES)):
            shas[ref] = git("rev-parse", "--verify", "--quiet", ref, check=False) or "(missing)"
        if len(set(shas.values())) != 1:
            detail = "\n".join(f"    {k}: {v}" for k, v in shas.items())
            raise ReleaseError(
                f"`{branch}` differs between local and the remotes; sync it first:\n{detail}"
            )
    say("  ok: develop and main match locally and on both remotes")
    if not succeeds(["git", "merge-base", "--is-ancestor", "main", "develop"]):
        raise ReleaseError("main has commits develop lacks; merge main into develop first.")
    say("  ok: main is an ancestor of develop")
    tag = f"v{version}"
    if git("tag", "--list", tag):
        raise ReleaseError(f"Tag {tag} already exists locally.")
    for remote in REMOTES:
        if git("ls-remote", "--tags", remote, f"refs/tags/{tag}"):
            raise ReleaseError(f"Tag {tag} already exists on {remote}.")
    say(f"  ok: {tag} exists nowhere yet")
    check_changelog(version)
    check_release_script()
    gh_ok = check_gh()
    if gh_ok and succeeds(["gh", "release", "view", tag, "-R", GITHUB_REPO]):
        raise ReleaseError(f"A GitHub Release {tag} already exists.")
    elif gh_ok:
        say(f"  ok: no GitHub Release {tag} yet")
    profile = make("solution-profile-check")
    if profile.returncode != 0:
        raise ReleaseError(f"make solution-profile-check fails:\n{(profile.stdout or '')[-1500:]}")
    say("  ok: solution profile reviewed for this version (make solution-profile-check)")
    snapshot = ROOT / "security" / "test-results" / version / "summary.md"
    if not snapshot.exists():
        say(
            f"  note: no security test snapshot at security/test-results/{version}/ "
            "(curate-security-results); the release does not need it, but say so in the report"
        )


def find_cli() -> Path | None:
    """The `lma` the publisher will run: this checkout's venv first, then PATH."""
    venv = ROOT / ".venv" / "bin" / "lma"
    if venv.exists():
        return venv
    found = shutil.which("lma") or shutil.which("lma-cli")
    return Path(found) if found else None


def publisher_env() -> dict:
    """The environment for aws-release.sh, with the checked CLI first on PATH."""
    env = os.environ.copy()
    cli = find_cli()
    if cli is not None:
        env["PATH"] = f"{cli.parent}{os.pathsep}{env.get('PATH', '')}"
    return env


def check_cli(version: str) -> None:
    """The lma CLI the publisher runs reports this version and is installed from this checkout."""
    cli = find_cli()
    if cli is None:
        soft("No `lma` CLI found (.venv/bin or PATH). Run `make setup`.")
        return
    out = run([str(cli), "--version"], check=False)
    found = re.search(r"version (\S+)\s*$", out)
    if not found or found.group(1) != version:
        soft(
            f"{cli} reports {out!r}, not {version}: it is installed from another checkout "
            "or an older build. Run `make setup`."
        )
        return
    first = cli.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
    python = str(cli.parent / "python") if (cli.parent / "python").exists() else ""
    if not python and first.startswith("#!"):
        words = shlex.split(first[2:])
        # `#!/usr/bin/env python3` names the interpreter after env.
        python = words[1] if len(words) > 1 and Path(words[0]).name == "env" else words[0]
    if python:
        where = run(
            [
                python,
                "-c",
                "import lma_sdk, lma_cli; print(lma_sdk.__file__); print(lma_cli.__file__)",
            ],
            check=False,
        )
        lib = str(ROOT / "lib")
        if not where or any(not p.startswith(lib) for p in where.splitlines()):
            soft(
                f"{cli.name} imports the SDK or CLI from outside this checkout "
                f"({', '.join(where.splitlines()) or 'not importable'}). Run `make setup` here."
            )
            return
    say(f"  ok: {cli} ({out}), installed from this checkout")


def check_credentials(account: str | None) -> str:
    """Name the account and role of the credentials in the environment."""
    # A dry run asks too, so it shows the account a real run would use, from wherever
    # the AWS CLI finds credentials (environment, profile or instance role).
    raw = run(["aws", "sts", "get-caller-identity", "--output", "json"], check=not DRY_RUN)
    if not raw:
        say("  (dry run: no usable credentials; a real run stops here)")
        return "(dry run: no credentials checked)"
    ident = json.loads(raw)
    identity = f"account {ident['Account']} as {ident['Arn']}"
    if account and ident["Account"] != account:
        raise ReleaseError(
            f"Credentials are for account {ident['Account']}, not RELEASE_ACCOUNT_ID {account}. "
            "Paste the publishing account's temporary credentials (environment variables beat "
            "AWS_PROFILE) and rerun."
        )
    # This repository is public: the publishing account id must not be committed anywhere.
    tracked = run(["git", "grep", "-l", "-F", ident["Account"]], check=False)
    if tracked:
        raise ReleaseError(
            "The publishing account id appears in tracked files; remove it before releasing:\n  "
            + "\n  ".join(tracked.splitlines()[:20])
        )
    say(
        f"  ok: credentials are for the publishing account ({identity}); its id is in no tracked file"
        if account
        else f"  credentials: {identity}; its id is in no tracked file "
        "(set RELEASE_ACCOUNT_ID to check the account strictly)"
    )
    return identity


def preflight_publish(version: str, account: str | None, identity: str = "") -> str:
    """The publish phase's checks; a whole run passes the identity it already checked."""
    say("Preflight (publish)")
    tag = f"v{version}"
    problems = []
    tag_sha = git("rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}", check=False)
    if not tag_sha:
        problems.append(f"Tag {tag} does not exist. Run phase git first.")
    else:
        problems += [
            f"Tag {tag} is not on {r}."
            for r in REMOTES
            if not git("ls-remote", "--tags", r, f"refs/tags/{tag}")
        ]
        if git("rev-parse", "HEAD") != tag_sha:
            problems.append(
                f"HEAD is not {tag}; check out main at the tag (the publisher ships the working tree)."
            )
    if git("status", "--porcelain"):
        problems.append(
            "The working tree is not clean; the publisher would ship the changes, and "
            "`lma publish` skips a stack with untracked files."
        )
    for prob in problems:
        soft(prob)
    if not problems:
        say(f"  ok: HEAD is {tag} on both remotes, tree clean")
    check_release_script()
    check_gh()
    if not identity:
        check_cli(version)
        identity = check_credentials(account)
    release_notes(version)
    return identity


# ---------------------------------------------------------------------- phases
def confirm(version: str, what: str, assume_yes: bool, account_named: bool = True) -> None:
    """Require the version typed at a prompt, or given as --confirm / CONFIRM=.

    A step that publishes with the credentials passes account_named=False unless
    RELEASE_ACCOUNT_ID is set. CONFIRM= then does not stand in for the prompt, which is
    where the account is seen: at a terminal the prompt is still shown, and without
    one the run is refused, so the account is checked strictly instead.
    """
    if DRY_RUN or assume_yes:
        return
    if version == CONFIRMED:
        if account_named:
            return
        if not sys.stdin.isatty():
            raise ReleaseError(
                f"{what}\nCONFIRM= without a terminal also needs RELEASE_ACCOUNT_ID, so the "
                "publishing account is checked rather than assumed; nothing was changed. Check "
                "the account `make release DRY_RUN=1` prints with these credentials, then "
                f"rerun with RELEASE_ACCOUNT_ID=<id> in the environment and CONFIRM={version}."
            )
    elif CONFIRMED:
        raise ReleaseError(
            f"CONFIRM={CONFIRMED} does not match VERSION {version}; nothing was changed."
        )
    if not sys.stdin.isatty():
        raise ReleaseError(
            f"{what}\nNo terminal to confirm at; nothing was changed. Rerun with "
            f"CONFIRM={version} (make release CONFIRM={version})."
        )
    try:
        answer = input(f"\n{what}\nType {version} to proceed: ").strip()
    except EOFError:
        answer = ""
    if answer != version:
        raise ReleaseError("Not confirmed; nothing was changed by this step.")


def phase_git(version: str, assume_yes: bool, standalone: bool = True) -> None:
    if standalone:
        preflight_git(version)
    tag = f"v{version}"
    confirm(
        version,
        f"About to merge develop into main as 'Merge branch 'develop' {tag}', tag {tag}, "
        f"and push both to {', '.join(REMOTES)}.",
        assume_yes,
    )
    say("Merge and tag")
    git("switch", "main", mutate=True)
    git("merge", "--no-ff", "develop", "-m", f"Merge branch 'develop' {tag}", mutate=True)
    git("tag", tag, mutate=True)
    for remote in REMOTES:
        git("push", remote, "main", mutate=True)
    for remote in REMOTES:
        git("push", remote, tag, mutate=True)
    if standalone:
        say(
            f"\nPhase git done. HEAD is main at {tag}.\n"
            "Next: paste the publishing account's temporary credentials into this shell, then\n"
            f"  make release PHASE=publish CONFIRM={version}"
        )


def url_status(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310 - fixed https S3 URLs
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except urllib.error.URLError:
        return 0


def fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=60) as resp:  # nosec B310 - fixed https S3 URLs
        return resp.read().decode()


def verify_artifacts(version: str) -> list[str]:
    """Unauthenticated checks of every Region's published templates. Returns problems.

    The publisher writes one floating key per Region, <prefix>/lma-main.yaml, and
    everything else under <prefix>/<version>/. So the floating template must carry
    this version in its Description, and every nested TemplateURL in it must be under
    this version's prefix in the same bucket and be readable without credentials.
    """
    problems: list[str] = []
    for region, basename, prefix in publish_targets():
        before = len(problems)
        base = base_url(region, basename, prefix)
        try:
            template = fetch(f"{base}/{MAIN_TEMPLATE}")
        except Exception as e:  # noqa: BLE001 - reported, not raised
            problems.append(
                f"{region}: {MAIN_TEMPLATE} could not be read without credentials ({e})"
            )
            say(f"  {region}: PROBLEM")
            continue
        desc = next((ln for ln in template.splitlines() if ln.startswith("Description:")), "")
        if f"(v{version})" not in desc:
            problems.append(f"{region}: {MAIN_TEMPLATE} Description does not name (v{version})")
        nested = re.findall(r"^\s*TemplateURL:\s*(\S+)\s*$", template, re.M)
        if not nested:
            problems.append(f"{region}: {MAIN_TEMPLATE} names no nested TemplateURL")
        for url in nested:
            if not url.startswith(f"{base}/{version}/"):
                problems.append(f"{region}: nested template outside {prefix}/{version}/: {url}")
                continue
            code = url_status(url)
            if code != 200:
                problems.append(f"{region}: {url} returned {code}")
        ok = len(problems) == before
        say(
            f"  {region}: {'ok' if ok else 'PROBLEM'} ({MAIN_TEMPLATE} and {len(nested)} nested templates)"
        )
    return problems


HEARTBEAT_SECONDS = 60
STALL_SECONDS = 300
#: Lines of `lma publish` output worth repeating in the heartbeat.
STATUS_LINE = re.compile(r"^(▶|✓|✗|⊘|✅|❌|ERROR|Error)")
#: The trace `set -x` writes for each Region's command.
TRACE_LINE = re.compile(r"^\+ (?:\./)?publish\.sh\s+(.*)$")


def fmt_secs(seconds: float) -> str:
    m, sec = divmod(int(seconds), 60)
    return f"{m}m{sec:02d}s"


class LogScanner:
    """The Region being published and the latest status line, read from the log as it grows."""

    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.offset = 0
        self.partial = ""
        self.region: str | None = None
        self.status = ""

    def scan(self) -> tuple[str | None, str]:
        with self.log_path.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(self.offset)
            chunk = f.read()
            self.offset = f.tell()
        lines = (self.partial + chunk).split("\n")
        self.partial = lines.pop()  # an unfinished last line waits for the next scan
        for line in lines:
            trace = TRACE_LINE.match(line)
            if trace:
                args = shlex.split(trace.group(1))
                self.region = args[2] if len(args) > 2 else None
            elif STATUS_LINE.match(line.strip()):
                self.status = line.strip()
        return self.region, self.status


def watch_publish(publisher, log_path: Path, started: float) -> int:
    """Wait for the publisher, printing each Region's start and end, a heartbeat, and stalls."""
    regions = [r for r, _, _ in publish_targets()]
    current: str | None = None
    region_started = started
    last_size, last_growth, last_beat = 0, started, started
    stall_warned = False
    scanner = LogScanner(log_path)

    def label(region: str) -> str:
        n = regions.index(region) + 1 if region in regions else "?"
        return f"[{n}/{len(regions)}] {region}"

    while True:
        rc = publisher.poll()
        now = time.time()
        region, status = scanner.scan()
        if region != current:
            if current is not None:
                say(f"  {label(current)} done in {fmt_secs(now - region_started)}")
            if region is not None:
                say(f"  {label(region)} publishing")
            current, region_started = region, now
        size = log_path.stat().st_size
        if size != last_size:
            last_size, last_growth, stall_warned = size, now, False
        elif now - last_growth > STALL_SECONDS and not stall_warned:
            say(
                f"  WARNING: no publisher output for {fmt_secs(now - last_growth)}; it may be "
                f"stuck (see {log_path.relative_to(ROOT)})"
            )
            stall_warned = True
        if rc is not None:
            if current is not None:
                outcome = "done" if rc == 0 else f"FAILED (exit {rc})"
                say(f"  {label(current)} {outcome} in {fmt_secs(now - region_started)}")
            return rc
        if now - last_beat >= HEARTBEAT_SECONDS:
            say(
                f"  ... {fmt_secs(now - started)} elapsed, {current or 'starting'}: "
                f"{status[:100] or '(building)'}"
            )
            last_beat = now
        time.sleep(5)


def start_publisher(log):
    """Start aws-release.sh with its output in the log; the tests replace it.

    It gets a process group of its own, so stop_publisher can stop publish.sh, the
    lma CLI and the builds under it, not just the bash that runs them.
    """
    return subprocess.Popen(
        ["bash", str(release_script())],
        cwd=ROOT,
        stdout=log,
        stderr=subprocess.STDOUT,
        env=publisher_env(),
        start_new_session=True,
    )


def stop_publisher(publisher) -> None:
    """Stop the publisher's whole process group and wait for it."""
    try:
        os.killpg(publisher.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    publisher.wait()


class Terminated(Exception):
    """SIGTERM, raised so the publisher is stopped on the way out."""


def _raise_terminated(signum, frame):
    raise Terminated(f"stopped by signal {signum}")


def phase_all(
    version: str,
    account: str | None,
    assume_yes: bool,
    skip_docs: bool = False,
    skip_bump: bool = False,
) -> None:
    """Every phase in one run, with every check made before the first change."""
    preflight_git(version)
    say("Preflight (publish)")
    check_cli(version)
    identity = check_credentials(account)
    tag = f"v{version}"
    confirm(
        version,
        f"About to release {tag}: merge develop into main, tag {tag} and push both to "
        f"{', '.join(REMOTES)}; publish with {RELEASE_SCRIPT_NAME} using {identity}; create "
        "and publish the GitHub Release; deploy the docs; and start the next version on develop.",
        assume_yes,
        account_named=bool(account),
    )
    phase_git(version, assume_yes=True, standalone=False)
    phase_publish(
        version,
        account,
        assume_yes=True,
        skip_docs=skip_docs,
        skip_bump=skip_bump,
        identity=identity,
    )


def phase_publish(
    version: str,
    account: str | None,
    assume_yes: bool,
    skip_docs: bool = False,
    skip_bump: bool = False,
    identity: str = "",
) -> None:
    identity = preflight_publish(version, account, identity)
    tag = f"v{version}"
    confirm(
        version,
        f"About to publish {tag} publicly with {RELEASE_SCRIPT_NAME}, using {identity}, "
        f"and create the GitHub Release {tag} (draft until verified).",
        assume_yes,
        account_named=bool(account),
    )

    # The draft comes first: a failure here must stop the release before anything is
    # published, never leave the publisher running behind a STOPPED.
    say("Draft GitHub Release")
    notes = release_notes(version)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(notes)
        notes_file = f.name
    try:
        existing = _exec(
            ["gh", "release", "view", tag, "-R", GITHUB_REPO, "--json", "isDraft", "-q", ".isDraft"]
        )
        if existing.returncode == 0 and (existing.stdout or "").strip() == "true":
            # A rerun after a failed publish: refresh the draft's notes rather than refuse.
            gh("release", "edit", tag, "--title", tag, "--notes-file", notes_file, mutate=True)
        elif existing.returncode == 0:
            raise ReleaseError(f"The GitHub Release {tag} is already published.")
        else:
            gh(
                "release",
                "create",
                tag,
                "--draft",
                "--verify-tag",
                "--title",
                tag,
                "--notes-file",
                notes_file,
                mutate=True,
            )
    finally:
        os.unlink(notes_file)

    log_dir = ROOT / LOG_DIR_NAME
    log_path = log_dir / f"release-{version}-publish.log"
    shown_log = f"{LOG_DIR_NAME}/{log_path.name}"
    say(f"Publish (log: {shown_log})")
    say(f"  $ bash {RELEASE_SCRIPT_NAME} > {shown_log} 2>&1")
    if not DRY_RUN:
        log_dir.mkdir(exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as log:
            previous = signal.signal(signal.SIGTERM, _raise_terminated)
            publisher = start_publisher(log)
            started = time.time()
            try:
                rc = watch_publish(publisher, log_path, started)
            except BaseException:
                # Interrupted (Ctrl-C, SIGTERM) or failed while watching: stop it too.
                stop_publisher(publisher)
                raise
            finally:
                signal.signal(signal.SIGTERM, previous)
        say(f"  publish finished in {fmt_secs(time.time() - started)}, exit {rc}")
        if rc != 0:
            tail = "\n".join(log_path.read_text(encoding="utf-8").splitlines()[-30:])
            raise ReleaseError(
                f"{RELEASE_SCRIPT_NAME} failed (exit {rc}); the release stays a draft. Last "
                f"lines:\n{tail}\nFix the cause and rerun with PHASE=publish; republishing a "
                "Region overwrites its keys, and the existing draft is reused."
            )

    say("Verify (no credentials)")
    if DRY_RUN:
        say(
            f"  (dry run: would read every Region's {MAIN_TEMPLATE}, check its Description names "
            f"v{version}, and check each nested template is under {version}/ and public)"
        )
    else:
        problems = verify_artifacts(version)
        if problems:
            raise ReleaseError(
                "The templates are not all public and correct; the release stays a draft:\n  "
                + "\n  ".join(problems)
            )

    say("Publish the GitHub Release")
    gh("release", "edit", tag, "--draft=false", "--latest", mutate=True)
    say(
        f"  Released {tag}. The solution-profile-release workflow now attaches the profile tarball."
    )
    phase_post(version, skip_docs, skip_bump)


def next_dev(version: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    return f"{major}.{minor}.{patch + 1}.dev1"


def changed_paths() -> list[str]:
    """Paths `git status` reports, tracked or not."""
    # Not through run(): its strip() would eat the status column of the first line.
    out = _exec(["git", "status", "--porcelain", "--untracked-files=all"]).stdout or ""
    return [line[3:].split(" -> ")[-1] for line in out.splitlines() if line.strip()]


def deploy_docs(tag: str) -> None:
    say("Deploy the documentation site (from the tag)")
    if not DRY_RUN:
        if git("rev-parse", "HEAD") != git(
            "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}", check=False
        ):
            raise ReleaseError(f"HEAD is not {tag}; check it out before deploying the docs.")
        if git("status", "--porcelain"):
            raise ReleaseError("The working tree is not clean; the docs would not be the tag's.")
    say("  $ make docs-deploy")
    if DRY_RUN:
        return
    deployed = make("docs-deploy", stream=True).returncode == 0
    # docs-build adds missing front matter and sidebar entries in place. Put the tag's
    # files back whether or not the deploy finished, so a rerun starts from a clean
    # tree and nothing rides along onto develop, and report them so they are fixed there.
    modified = git("diff", "--name-only")
    if modified:
        say(
            "  WARNING: docs-build changed tracked files (now restored); fix these on "
            "develop:\n    " + "\n    ".join(modified.splitlines())
        )
        git("checkout", "--", *modified.splitlines(), mutate=True)
    created = [p for p in changed_paths() if p not in modified.splitlines()]
    if created:
        raise ReleaseError(
            f"The docs were {'deployed' if deployed else 'not deployed'}, but docs-build "
            "created files git does not ignore; remove them (and ignore them on develop), "
            f"then rerun with PHASE=post{' SKIP_DOCS=1' if deployed else ''}:\n    "
            + "\n    ".join(created)
        )
    if not deployed:
        raise ReleaseError(
            "make docs-deploy failed; rerun with PHASE=post (add SKIP_BUMP=1 if develop is "
            "already bumped)."
        )


def bump_develop(version: str) -> None:
    dev = next_dev(version)
    say(f"Start the next cycle on develop ({dev})")
    if git("status", "--porcelain"):
        # A stopped earlier attempt can leave make version's edits behind; the version
        # check below would then read them and skip the bump.
        soft(
            "The working tree is not clean; put it back (`git status`; after a stopped "
            "bump, `git checkout -- .` undoes make version's edits) and rerun with "
            "PHASE=post SKIP_DOCS=1."
        )
    git("switch", "develop", mutate=True)
    if not DRY_RUN:
        for remote in REMOTES:
            git("fetch", "--quiet", remote)
        remote_shas = {r: git("rev-parse", f"{r}/develop") for r in REMOTES}
        if len(set(remote_shas.values())) != 1:
            raise ReleaseError(
                "develop differs between the remotes; sync them, then rerun with "
                f"PHASE=post SKIP_DOCS=1:\n    {remote_shas}"
            )
    # Other changes may have merged while the release ran: take them, then main's merge
    # commit (a fast-forward when develop has not moved).
    git("merge", "--ff-only", f"{REMOTES[-1]}/develop", mutate=True)
    git("merge", "-m", f"Merge branch 'main' v{version} into develop", "main", mutate=True)
    if not DRY_RUN:
        current = git("show", "HEAD:VERSION").strip()
        if current != version:
            say(f"  develop's VERSION is already {current}; not bumping it")
            for remote in REMOTES:
                git("push", remote, "develop", mutate=True)
            return
    say(f"  $ make version V={dev}")
    if not DRY_RUN:
        if make("version", f"V={dev}").returncode != 0:
            raise ReleaseError(
                f"make version V={dev} failed; fix it and rerun with PHASE=post SKIP_DOCS=1."
            )
        changed = changed_paths()
        unexpected = sorted(set(changed) - set(VERSION_STAMPED))
        if unexpected:
            raise ReleaseError(
                f"make version V={dev} changed files it does not stamp; nothing was committed:"
                "\n    " + "\n    ".join(unexpected)
            )
        if make("solution-profile-check").returncode != 0:
            raise ReleaseError(
                f"make solution-profile-check fails after the bump to {dev}; nothing was committed."
            )
    git("add", "--", *VERSION_STAMPED, mutate=True)
    git("commit", "-m", f"chore(version): bump version to {dev}", mutate=True)
    for remote in REMOTES:
        git("push", remote, "develop", mutate=True)


def phase_post(version: str, skip_docs: bool = False, skip_bump: bool = False) -> None:
    """Deploy the docs site from the tag, then start the next cycle on develop."""
    if not skip_docs:
        deploy_docs(f"v{version}")
    if not skip_bump:
        bump_develop(version)
    say(
        "\nDone. Still to do: check the solution-profile-release run attached its three files, "
        "and run the live checks the release skill lists."
    )


def main(argv: list[str] | None = None) -> int:
    global DRY_RUN, CONFIRMED
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--phase", choices=("all", "git", "publish", "post"), default="all")
    p.add_argument(
        "--skip-docs", action="store_true", help="phase post: do not run make docs-deploy"
    )
    p.add_argument("--skip-bump", action="store_true", help="phase post: do not bump develop")
    p.add_argument(
        "--dry-run", action="store_true", help="print the plan; run only read-only checks"
    )
    p.add_argument(
        "--confirm",
        default="",
        metavar="X.Y.Z",
        help="confirm without a prompt; must equal VERSION",
    )
    p.add_argument(
        "--account", default=os.environ.get("RELEASE_ACCOUNT_ID"), help="publishing account id"
    )
    a = p.parse_args(argv)
    DRY_RUN = a.dry_run
    CONFIRMED = a.confirm.strip()
    try:
        version = read_version(released=a.phase == "post")
        say(f"Release v{version}, phase {a.phase}{' (dry run)' if DRY_RUN else ''}")
        if a.phase == "all":
            phase_all(version, a.account, False, a.skip_docs, a.skip_bump)
        elif a.phase == "git":
            phase_git(version, False)
        elif a.phase == "publish":
            phase_publish(version, a.account, False, a.skip_docs, a.skip_bump)
        else:
            steps = [
                *([] if a.skip_docs else [f"deploy the docs from v{version}"]),
                *(
                    []
                    if a.skip_bump
                    else [f"push develop at {next_dev(version)} to {', '.join(REMOTES)}"]
                ),
            ]
            if steps:
                confirm(version, f"About to {' and '.join(steps)}.", False)
            phase_post(version, a.skip_docs, a.skip_bump)
    except ReleaseError as e:
        say(f"\nSTOPPED: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
