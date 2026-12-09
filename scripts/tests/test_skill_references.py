# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every file, make target and relative link a skill names exists.

A skill is a procedure an agent follows, usually against a live stack, so no
other test runs it, and a reference that does not resolve goes unnoticed until
a run goes looking for something that is not here. Enumerated from
``.claude/skills/``, so a new skill is covered without an edit here.

What is checked, per ``SKILL.md``:

- a repository path in an inline code span (`` `scripts/x.py` ``) exists;
- a ``make <target>`` in an inline code span or a fenced block names a target of
  a tracked ``Makefile`` (any of them: the targets are pooled, so this does not
  check that the command is run from the right directory);
- a relative Markdown link in the prose resolves from the skill's directory.

Placeholders are skipped: a path or link holding ``<``, ``…``, ``...``, ``*`` or
``$``, and links inside code, which are examples of text to write elsewhere. A
gitignored path (a file a tool generates) is accepted without existing.

The files a skill names live all over the repository. On a pull request CI runs
this file in the "Demo recorder tests" step (``make test-ux-recorder``), which
``scripts/ci/changed_areas.py`` selects for skill, ``scripts/tests``, docs and
template changes, and a ``Makefile`` change runs everything. A PR that only
deletes another file a skill names is caught by the next full run on ``develop``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS = REPO_ROOT / ".claude" / "skills"
SKILL_FILES = sorted(SKILLS.glob("*/SKILL.md"))

#: Top-level directories a repository path in a skill starts with.
_ROOTS = (
    r"\.claude|\.github|\.srt|scripts|docs|integ-tests|utilities|lib|security|threat-modeling"
    r"|solution-profile|test-fixtures|lma-[\w-]+"
)
PATH_SPAN = re.compile(rf"`((?:{_ROOTS})/[\w./-]+)`")
FENCE = re.compile(r"^```.*?^```", re.M | re.S)
SPAN = re.compile(r"`[^`]+`")
#: ``make`` and its targets, after an optional ``cd x &&`` or ``VAR=value`` prefix.
MAKE = re.compile(r"(?:^|[;&|(]\s*|\s)make\s+(?:-C\s+\S+\s+)?((?:[a-z][\w-]*(?:=\S*)?[ \t]*)+)")
#: A code span that is a command: optional ``VAR=value`` words, then ``make``.
MAKE_SPAN = re.compile(r"^\s*(?:[A-Z_][A-Z0-9_]*=\S*\s+)*make\s")
LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")
PLACEHOLDER = ("<", "…", "...", "*", "$")


def _make_targets() -> set[str]:
    listed = subprocess.run(
        ["git", "ls-files", "Makefile", "*/Makefile"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    targets: set[str] = set()
    for makefile in listed:
        text = (REPO_ROOT / makefile).read_text(encoding="utf-8")
        targets |= set(re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", text, re.M))
    return targets


def _is_generated(path: str) -> bool:
    """A gitignored path is a file a tool writes (``.srt/issues.json``), named on purpose."""
    return (
        subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO_ROOT, check=False).returncode
        == 0
    )


def _commands(text: str) -> list[str]:
    """Code spans that start with ``make``, and every fenced line, minus its comment."""
    spans = [s.strip("`") for s in SPAN.findall(FENCE.sub("", text))]
    lines = [line for block in FENCE.findall(text) for line in block.splitlines()]
    return [s for s in spans if MAKE_SPAN.match(s)] + [line.split(" #")[0] for line in lines]


def test_there_are_skills_to_check() -> None:
    assert len(SKILL_FILES) >= 10, f"expected the skills under {SKILLS}"
    assert _make_targets(), "no make targets found in the tracked Makefiles"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: p.parent.name)
def test_every_repository_path_a_skill_names_exists(skill: Path) -> None:
    text = skill.read_text(encoding="utf-8")
    missing = sorted(
        path
        for path in set(PATH_SPAN.findall(text))
        if not any(mark in path for mark in PLACEHOLDER)
        and not (REPO_ROOT / path.rstrip("/")).exists()
        and not _is_generated(path)
    )
    assert not missing, f"{skill.parent.name}/SKILL.md names paths that do not exist: {missing}"


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: p.parent.name)
def test_every_make_target_a_skill_names_exists(skill: Path) -> None:
    targets = _make_targets()
    unknown = set()
    for command in _commands(skill.read_text(encoding="utf-8")):
        for words in MAKE.findall(command):
            unknown |= {w for w in words.split() if "=" not in w and w not in targets}
    assert not unknown, (
        f"{skill.parent.name}/SKILL.md runs make targets no tracked Makefile defines: "
        f"{sorted(unknown)}"
    )


@pytest.mark.parametrize("skill", SKILL_FILES, ids=lambda p: p.parent.name)
def test_every_relative_link_in_a_skill_resolves(skill: Path) -> None:
    prose = SPAN.sub("", FENCE.sub("", skill.read_text(encoding="utf-8")))
    broken = sorted(
        link
        for link in set(LINK.findall(prose))
        if not link.startswith(("http://", "https://", "mailto:"))
        and not any(mark in link for mark in PLACEHOLDER)
        and not (skill.parent / link).resolve().exists()
    )
    assert not broken, f"{skill.parent.name}/SKILL.md has links that do not resolve: {broken}"


def test_the_checks_see_what_they_are_meant_to_see() -> None:
    """The patterns find a path, a target and a link in a known shape, and skip code."""
    sample = (
        "Run `make srt-scan` on `scripts/srt/run.py`; see [x](../x/SKILL.md).\n"
        "```bash\nAWS_PROFILE=default make integ-tests STACK=s\n[y](not-a-link.md)\n```\n"
    )
    assert PATH_SPAN.findall(sample) == ["scripts/srt/run.py"]
    found = [w for c in _commands(sample) for m in MAKE.findall(c) for w in m.split()]
    assert {"srt-scan", "integ-tests"} <= set(found)
    prose = SPAN.sub("", FENCE.sub("", sample))
    assert LINK.findall(prose) == ["../x/SKILL.md"]
