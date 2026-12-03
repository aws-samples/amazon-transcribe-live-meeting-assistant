# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The recorded security scan decisions for the AI stack name resources its templates declare.

`.srt/suppressions.json` keys each template decision to a file (`path`) and a
logical id (`resourceName`). When a resource moves between the AI stack's own
template and one of its nested templates, a decision still keyed to the old file
matches no finding there, and the next finding of that check at that place in
the old file would be accepted without review. A moved resource that carries
inline Checkov pragmas in its new template needs no recorded decision at all.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ai_stack_templates import all_template_paths, load

REPO_ROOT = Path(__file__).resolve().parents[2]
DECISIONS = REPO_ROOT / ".srt" / "suppressions.json"


def _relative(path: Path) -> str:
    return path.resolve().relative_to(REPO_ROOT).as_posix()


def _decisions_naming_resources() -> list[dict]:
    return [entry for entry in json.loads(DECISIONS.read_text()) if entry.get("resourceName")]


@pytest.mark.parametrize("template", all_template_paths(), ids=lambda path: path.name)
def test_each_recorded_decision_names_a_resource_its_template_declares(template: Path):
    declared = set(load(template).get("Resources") or {})
    keyed_here = [
        entry for entry in _decisions_naming_resources() if entry["path"] == _relative(template)
    ]
    undeclared = sorted(
        {
            f"{entry['resourceName']} ({entry['source']} {entry['check_id']})"
            for entry in keyed_here
            if entry["resourceName"] not in declared
        }
    )
    assert not undeclared, (
        f"{DECISIONS.relative_to(REPO_ROOT)} records decisions for "
        f"{_relative(template)} that name resources it does not declare: {undeclared}. "
        "If the resource moved to another template, re-record the decision against the "
        "file the scan now reports, or remove it if the resource carries inline pragmas there."
    )


def test_the_decisions_file_is_keyed_to_the_ai_stack_templates_it_is_checked_against():
    # Without this, a rename of the template paths would leave the test above
    # comparing against nothing and passing.
    keyed = {entry["path"] for entry in _decisions_naming_resources()}
    assert _relative(all_template_paths()[0]) in keyed
