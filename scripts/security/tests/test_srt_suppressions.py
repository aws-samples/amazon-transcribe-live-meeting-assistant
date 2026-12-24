# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The reviewed SRT decisions are written, and committed, in one stable order
(scripts/srt/save_suppressions.py, make srt-save-suppressions)."""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts" / "srt"))

import save_suppressions  # noqa: E402


def _entry(**fields) -> dict:
    base = {
        "source": "Bandit",
        "check_id": "B101",
        "path": "a.py",
        "line": 1,
        "status": "suppressed",
    }
    base.update(fields)
    return base


def test_order_does_not_depend_on_the_scan_order():
    entries = [
        _entry(line=10),
        _entry(line=2),
        _entry(path="b.py"),
        _entry(check_id="B105"),
        _entry(source="Semgrep"),
        _entry(line=2, issue="another finding on the same line"),
        _entry(line=None),
    ]
    expected = save_suppressions.render(entries)
    for seed in range(20):
        shuffled = entries[:]
        random.Random(seed).shuffle(shuffled)
        assert save_suppressions.render(shuffled) == expected


def test_lines_sort_as_numbers():
    lines = [e["line"] for e in save_suppressions.ordered([_entry(line=n) for n in (100, 9, 20)])]
    assert lines == [9, 20, 100]


def test_writer_keeps_only_suppressed_entries_unchanged(tmp_path):
    issues = tmp_path / "issues.json"
    out = tmp_path / "suppressions.json"
    kept = [
        _entry(line=3, suppressionReason="reviewed"),
        _entry(line=1, suppressionReason="reviewed"),
    ]
    issues.write_text(json.dumps([*kept, _entry(line=2, status="open")]))
    assert save_suppressions.main(["--issues", str(issues), "--out", str(out)]) == 0
    written = json.loads(out.read_text())
    assert [e["line"] for e in written] == [1, 3]
    assert sorted(map(json.dumps, written)) == sorted(map(json.dumps, kept))
    assert save_suppressions.main(["--check", "--out", str(out)]) == 0


def test_check_reports_a_file_out_of_order(tmp_path):
    out = tmp_path / "suppressions.json"
    out.write_text(json.dumps([_entry(line=2), _entry(line=1)], indent=2) + "\n")
    assert save_suppressions.main(["--check", "--out", str(out)]) == 1


def test_committed_suppressions_are_in_the_stable_order():
    committed = REPO / ".srt" / "suppressions.json"
    assert save_suppressions.main(["--check", "--out", str(committed)]) == 0
