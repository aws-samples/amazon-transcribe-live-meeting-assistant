# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""entrypoint.sh under VP_LAUNCH_TYPE=LOCAL (the local deployment's VP container).

The script's local dispatch and its websockify bind are lifted out and run with
stub executables, so the branch taken is what is checked, not its text.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "backend" / "entrypoint.sh"

STUB = """#!/bin/bash
printf '%s\\n' "$0" "$@" > "$RECORD"
"""


def _snippet(first: str, last: str) -> str:
    lines = ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(first))
    end = next(i for i, line in enumerate(lines[start:], start) if line.strip().startswith(last))
    body = lines[start : end + 1]
    body[-1] = body[-1].rstrip("\\ ")
    return "\n".join(body) + "\n"


@pytest.fixture(name="run")
def run_fixture(tmp_path: Path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name in ("node", "websockify"):
        (stubs / name).write_text(STUB, encoding="utf-8")
        (stubs / name).chmod(0o755)
    record = tmp_path / "record"

    def run(snippet: str, **env) -> list:
        script = tmp_path / "snippet.sh"
        script.write_text(snippet, encoding="utf-8")
        record.unlink(missing_ok=True)
        subprocess.run(
            ["bash", str(script)],
            env={"PATH": f"{stubs}:{os.environ['PATH']}", "RECORD": str(record), **env},
            check=True,
            capture_output=True,
        )
        return record.read_text().splitlines() if record.exists() else []

    return run


DISPATCH = ('if [ "$VP_LAUNCH_TYPE" = "LOCAL" ]', "fi")


def test_a_local_container_waits_for_a_launch_job_before_booting(run) -> None:
    recorded = run(_snippet(*DISPATCH), VP_LAUNCH_TYPE="LOCAL")
    assert recorded[1:] == ["/srv/dist/local-launcher.js"]


def test_a_local_launch_job_boots_the_stack_and_app_rather_than_the_launcher(run) -> None:
    assert run(_snippet(*DISPATCH), VP_LAUNCH_TYPE="LOCAL", LOCAL_JOB="true") == []
    assert run(_snippet(*DISPATCH), VP_LAUNCH_TYPE="FARGATE") == []


WEBSOCKIFY = ("WEBSOCKIFY_BIND=0.0.0.0", "\"${WEBSOCKIFY_TARGET[@]}\"")


def test_the_local_container_keeps_novnc_on_its_loopback_interface(run) -> None:
    assert "127.0.0.1:5901" in run(_snippet(*WEBSOCKIFY), VP_LAUNCH_TYPE="LOCAL")


@pytest.mark.parametrize("launch_type", ["FARGATE", "EC2", "MICROVM", ""])
def test_deployed_tasks_serve_novnc_on_their_own_address(run, launch_type) -> None:
    assert "0.0.0.0:5901" in run(_snippet(*WEBSOCKIFY), VP_LAUNCH_TYPE=launch_type)


def test_a_task_that_checks_viewer_tokens_does_so_on_its_own_address(run, tmp_path) -> None:
    # The start of the script writes the participant's live view key to this file.
    key_file = tmp_path / "vnc_token_secret"
    key_file.write_text("key", encoding="utf-8")
    recorded = run(
        _snippet(*WEBSOCKIFY),
        VP_LAUNCH_TYPE="FARGATE",
        VNC_VIEWER_TOKEN_CHECK="true",
        VNC_TOKEN_SECRET_FILE=str(key_file),
    )
    assert "0.0.0.0:5901" in recorded
    assert "--token-plugin" in recorded
    assert recorded[recorded.index("--token-source") + 1] == str(key_file)
    # The plugin chooses the target for an admitted viewer.
    assert "localhost:5900" not in recorded


def test_the_local_container_does_not_check_viewer_tokens(run) -> None:
    recorded = run(_snippet(*WEBSOCKIFY), VP_LAUNCH_TYPE="LOCAL")
    assert "--token-plugin" not in recorded
    assert recorded[-2:] == ["127.0.0.1:5901", "localhost:5900"]
