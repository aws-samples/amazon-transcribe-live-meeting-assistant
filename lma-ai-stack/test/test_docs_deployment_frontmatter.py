# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every documentation page says which deployments it applies to (no AWS).

LMA runs in two ways (docs/deployment-options.md): the cloud deployment, a
CloudFormation stack, and the local deployment, Docker on one computer
(`make local-up`). Each `docs/*.md` page declares the ones it applies to in its
frontmatter:

    deployment: [cloud]          needs a stack
    deployment: [local]          the local deployment only
    deployment: [cloud, local]   both

The docs site shows the field as the page's "Applies to" badges and filters the
sidebar by it (docs-site/src/routeData.ts). A page for both that behaves
differently in one says how in a `:::local` (or `:::cloud`) note, which the site
renders with docs-site/plugins/remark-deployment-notes.mjs.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = REPO_ROOT / "docs"
NOTES_PLUGIN = REPO_ROOT / "docs-site" / "plugins" / "remark-deployment-notes.mjs"
CONTENT_CONFIG = REPO_ROOT / "docs-site" / "src" / "content.config.ts"
ADD_FRONTMATTER = REPO_ROOT / "docs-site" / "add-frontmatter.sh"

DEPLOYMENTS = ("cloud", "local")

#: Pages that need not declare the field, each with its reason. A page listed here
#: may already be gone (the check passes either way); remove its entry then.
NO_DEPLOYMENT_FIELD: dict[str, str] = {
    "local-mode.md": "being removed from the docs; it describes neither deployment",
}

#: Pages whose deployments the landing pages and the sidebar depend on.
EXPECTED = {
    "deployment-options.md": ["cloud", "local"],
    "INDEX.md": ["cloud", "local"],
    "local-deployment.md": ["local"],
    "prerequisites-and-deployment.md": ["cloud"],
    "govcloud-deployment.md": ["cloud"],
}

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
#: A container directive's opening line (`:::name`) or its closing line (`:::`), indented
#: or not (a note inside a list item is indented).
DIRECTIVE = re.compile(r"^\s*:::(\w*)\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")


def _pages() -> list[Path]:
    return sorted(DOCS_DIR.glob("*.md"))


def _frontmatter(path: Path) -> dict:
    match = FRONTMATTER.match(path.read_text(encoding="utf-8"))
    assert match, f"{path.name} has no frontmatter"
    data = yaml.safe_load(match.group(1)) or {}
    assert isinstance(data, dict), f"{path.name}: frontmatter is not a mapping"
    return data


def _directives(path: Path) -> list[tuple[int, str]]:
    """Each `:::` line outside code blocks: (line number, name; "" for a closing line)."""
    found, in_code = [], False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if FENCE.match(line):
            in_code = not in_code
            continue
        match = None if in_code else DIRECTIVE.match(line)
        if match:
            found.append((number, match.group(1)))
    return found


@pytest.mark.parametrize("path", _pages(), ids=lambda path: path.name)
def test_every_page_declares_its_deployments(path: Path) -> None:
    data = _frontmatter(path)
    assert data.get("title"), f"{path.name}: frontmatter has no title"
    if path.name in NO_DEPLOYMENT_FIELD:
        return
    modes = data.get("deployment")
    assert isinstance(modes, list) and modes, (
        f"{path.name}: frontmatter needs `deployment: [cloud]`, `[local]` or `[cloud, local]` "
        "(see docs/deployment-options.md)"
    )
    assert set(modes) <= set(DEPLOYMENTS), f"{path.name}: unknown deployment in {modes}"
    assert len(set(modes)) == len(modes), f"{path.name}: a deployment is listed twice in {modes}"
    assert modes == sorted(modes, key=DEPLOYMENTS.index), (
        f"{path.name}: write {modes} as cloud, then local"
    )


def test_the_pages_the_site_starts_from_declare_the_expected_deployments() -> None:
    for name, modes in EXPECTED.items():
        assert _frontmatter(DOCS_DIR / name).get("deployment") == modes, name


def test_each_deployment_has_pages() -> None:
    declared = [_frontmatter(path).get("deployment") or [] for path in _pages()]
    for mode in DEPLOYMENTS:
        assert any(mode in modes for modes in declared), f"no pages apply to {mode}"


@pytest.mark.parametrize("path", _pages(), ids=lambda path: path.name)
def test_deployment_notes_are_known_and_closed(path: Path) -> None:
    open_note = None
    for number, name in _directives(path):
        if name:
            assert name in DEPLOYMENTS, f"{path.name}:{number}: unknown directive :::{name}"
            assert open_note is None, (
                f"{path.name}:{number}: :::{name} inside the note opened on line {open_note}"
            )
            open_note = number
        else:
            assert open_note is not None, f"{path.name}:{number}: ::: closes no note"
            open_note = None
    assert open_note is None, f"{path.name}:{open_note}: note is never closed with :::"


def test_the_site_and_the_scripts_know_the_same_deployments_and_exceptions() -> None:
    plugin = NOTES_PLUGIN.read_text(encoding="utf-8")
    for mode in DEPLOYMENTS:
        assert re.search(rf"^\s*{mode}: \"In a {mode} deployment\"", plugin, re.MULTILINE), mode
    assert 'DEPLOYMENTS = ["cloud", "local"]' in CONTENT_CONFIG.read_text(encoding="utf-8")
    script = ADD_FRONTMATTER.read_text(encoding="utf-8")
    listed = re.search(r'^NO_DEPLOYMENT_FIELD="([^"]*)"', script, re.MULTILINE)
    assert listed and set(listed.group(1).split()) == set(NO_DEPLOYMENT_FIELD)
