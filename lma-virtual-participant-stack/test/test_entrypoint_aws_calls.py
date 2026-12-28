# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""entrypoint.sh reaches AWS only through the AWS SDK for JavaScript in the image.

The Virtual Participant image installs Node.js and the SDK clients the app uses,
and no AWS CLI, so every AWS call the boot script makes runs a compiled helper
from ``/srv/dist`` (``vp-record.js`` for the writes to its own record). These
tests hold that: no ``aws`` command in the script, no AWS CLI in the Dockerfile
to make one work by accident, and a TypeScript source for every helper the
script runs.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
ENTRYPOINT = BACKEND / "entrypoint.sh"
DOCKERFILE = BACKEND / "Dockerfile"


def _code_lines(path: Path) -> list[str]:
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_entrypoint_runs_no_aws_cli_command() -> None:
    calls = [
        line
        for line in _code_lines(ENTRYPOINT)
        if re.search(r"(^|[\s|;&(])aws\s", line)
    ]
    assert calls == [], f"the image has no AWS CLI; use a dist/ helper instead: {calls}"


def test_image_installs_no_aws_cli() -> None:
    """Keeps the test above meaningful: the helpers are the only route."""
    text = "\n".join(_code_lines(DOCKERFILE)).lower()
    assert "awscli" not in text
    assert "aws-cli" not in text


def test_every_helper_the_entrypoint_runs_is_built_from_source() -> None:
    helpers = set(
        re.findall(
            r"node /srv/dist/([\w-]+)\.js", ENTRYPOINT.read_text(encoding="utf-8")
        )
    )
    assert "vp-record" in helpers
    missing = sorted(h for h in helpers if not (BACKEND / "src" / f"{h}.ts").is_file())
    assert missing == [], (
        f"entrypoint.sh runs helpers with no source in backend/src: {missing}"
    )


def _booting_snippet() -> str:
    lines = ENTRYPOINT.read_text(encoding="utf-8").splitlines()
    start = next(
        i for i, line in enumerate(lines) if line.startswith("push_booting_status() {")
    )
    end = next(i for i in range(start, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1]) + "\npush_booting_status\n"


def _run_booting(tmp_path: Path, **env_overrides: str) -> list[str]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "node"
    stub.write_text(
        '#!/bin/bash\nprintf \'%s\\n\' "$@" > "$NODE_ARGS"\nexit 1\n', encoding="utf-8"
    )
    stub.chmod(0o755)
    args = tmp_path / "node.args"
    args.unlink(missing_ok=True)
    script = tmp_path / "booting.sh"
    script.write_text(_booting_snippet(), encoding="utf-8")
    env = {
        "PATH": f"{stub_dir}:{os.environ['PATH']}",
        "NODE_ARGS": str(args),
        **env_overrides,
    }
    subprocess.run(["bash", str(script)], env=env, check=True)
    return args.read_text(encoding="utf-8").splitlines() if args.exists() else []


def test_booting_status_is_written_with_the_record_helper(tmp_path: Path) -> None:
    """A failed write (the stub exits 1) does not stop the boot."""
    recorded = _run_booting(
        tmp_path, VIRTUAL_PARTICIPANT_ID="vp-1", VP_TABLE_NAME="vp-table"
    )
    assert recorded == ["/srv/dist/vp-record.js", "booting"]


def test_booting_status_is_not_written_without_a_record(tmp_path: Path) -> None:
    assert _run_booting(tmp_path, VP_TABLE_NAME="vp-table") == []
    assert _run_booting(tmp_path, VIRTUAL_PARTICIPANT_ID="vp-1") == []
