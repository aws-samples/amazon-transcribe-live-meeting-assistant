# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for scripts/coverage_report.py's test discovery (no suites are run)."""

import importlib.util
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "coverage_report.py"
_SPEC = importlib.util.spec_from_file_location("coverage_report", _PATH)
coverage_report = importlib.util.module_from_spec(_SPEC)
sys.modules["coverage_report"] = coverage_report
_SPEC.loader.exec_module(coverage_report)


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


def test_test_dirs_groups_test_files_by_their_own_directory(tmp_path):
    _touch(tmp_path / "pkg_a" / "test_store.py")
    _touch(tmp_path / "pkg_a" / "test_profiles.py")
    _touch(tmp_path / "pkg_a" / "store.py")
    _touch(tmp_path / "pkg_b" / "test_phone_numbers.py")
    _touch(tmp_path / "test_top.py")

    assert coverage_report._test_dirs(tmp_path) == [
        (tmp_path, ["test_top.py"]),
        (tmp_path / "pkg_a", ["test_profiles.py", "test_store.py"]),
        (tmp_path / "pkg_b", ["test_phone_numbers.py"]),
    ]


def test_test_dirs_skips_node_modules_and_pycache(tmp_path):
    _touch(tmp_path / "node_modules" / "x" / "test_vendor.py")
    _touch(tmp_path / "__pycache__" / "test_cached.py")

    assert coverage_report._test_dirs(tmp_path) == []
