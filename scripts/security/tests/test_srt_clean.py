# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""scripts/srt/clean.py never removes a path git tracks."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

CLEAN = Path(__file__).resolve().parents[2] / "srt" / "clean.py"
spec = importlib.util.spec_from_file_location("srt_clean", CLEAN)
srt_clean = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srt_clean)


def test_a_directory_holding_a_tracked_file_is_tracked() -> None:
    tracked = {"pkg/dist/pkg-1.0.tar.gz", "pkg/README.md"}
    assert srt_clean._holds_tracked("pkg/dist", tracked)
    assert srt_clean._holds_tracked("pkg/dist/pkg-1.0.tar.gz", tracked)
    assert not srt_clean._holds_tracked("other/dist", tracked)
    # A sibling whose name merely starts the same is not inside the directory.
    assert not srt_clean._holds_tracked("pkg/di", tracked)


def test_a_committed_dist_directory_is_not_a_target(tmp_path, monkeypatch) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "pkg" / "dist").mkdir(parents=True)
    (tmp_path / "pkg" / "dist" / "pkg-1.0.tar.gz").write_bytes(b"release")
    (tmp_path / "web" / "dist").mkdir(parents=True)
    (tmp_path / "web" / "dist" / "bundle.js").write_text("built")
    git("add", "pkg/dist/pkg-1.0.tar.gz")
    monkeypatch.setattr(srt_clean, "PROJECT_ROOT", tmp_path)

    targets = srt_clean._gather_targets()

    assert tmp_path / "web" / "dist" in targets
    assert tmp_path / "pkg" / "dist" not in targets
