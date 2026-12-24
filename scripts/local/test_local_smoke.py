# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Local mode end to end: the AWS Emulator, the bootstrap, the local API
server (dev auth) and a getCall + subscribe round trip (smoke.py).

Skipped when the ``aws-emulator`` command is not installed (see
docs/local-mode.md). The emulator runs on a free port with its own keys and
state, and is stopped afterwards, so nothing persists between runs.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent

pytestmark = pytest.mark.skipif(
    shutil.which("aws-emulator") is None, reason="the AWS Emulator is not installed"
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for(predicate, seconds: float, what: str) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture(scope="module")
def emulator_env(tmp_path_factory):
    port = _free_port()
    log = tmp_path_factory.mktemp("emulator") / "emulator.log"
    process = subprocess.Popen(  # noqa: S603
        ["aws-emulator", "-p", str(port), "-t", "off", "--idle-timeout", "900"],
        stdout=log.open("w"),
        stderr=subprocess.STDOUT,
    )
    folder = Path.home() / ".aws" / "emulator" / str(port)
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "AWS_PROFILE",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_DEFAULT_REGION",
        )
        and not k.startswith("AWS_ENDPOINT_URL")
    }
    env.update(
        {
            "AWS_ENDPOINT_URL": f"https://127.0.0.1:{port}",
            "AWS_SHARED_CREDENTIALS_FILE": str(folder / "emulator_credentials"),
            "AWS_CONFIG_FILE": str(folder / "config"),
            "AWS_CA_BUNDLE": str(folder / "ca.pem"),
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_DISABLE_HOST_PREFIX_INJECTION": "true",
            "AWS_REGION": "us-east-1",
        }
    )
    try:
        _wait_for(lambda: (folder / "emulator_credentials").exists(), 30, "the emulator")
        yield env
    finally:
        process.terminate()
        process.wait(timeout=30)


@pytest.fixture(scope="module")
def server(emulator_env, tmp_path_factory):
    prefix = "lma-smoke"
    bootstrap = subprocess.run(  # noqa: S603
        [sys.executable, str(HERE / "bootstrap_tables.py"), "--prefix", prefix],
        env=emulator_env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr + bootstrap.stdout
    home = tmp_path_factory.mktemp("lma-local-home")
    env = {**emulator_env, "LMA_LOCAL_HOME": str(home), "LMA_LOCAL_AUTH": "dev"}
    port = _free_port()
    log = home / "server.log"
    process = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            str(HERE / "api_server.py"),
            "serve",
            "--port",
            str(port),
            "--prefix",
            prefix,
        ],
        env=env,
        stdout=log.open("w"),
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_for(lambda: "listening on 127.0.0.1" in log.read_text(), 60, "the local API server")
        token = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(HERE / "api_server.py"),
                "token",
                "--username",
                "smoke@example.com",
                "--role",
                "Admin",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        yield {"port": port, "token": token, "env": env, "log": log, "pid": process.pid}
    finally:
        process.terminate()
        process.wait(timeout=30)


def test_listens_on_loopback_only(server):
    """Every listening socket of the server process is on 127.0.0.1."""
    if shutil.which("ss") is None:
        pytest.skip("ss is not installed")
    listing = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, check=True).stdout  # noqa: S607
    mine = [line for line in listing.splitlines() if f"pid={server['pid']}," in line]
    assert mine, listing
    for line in mine:
        assert line.split()[3].startswith("127.0.0.1:"), line


def test_get_call_and_subscribe_round_trip(server):
    sys.path.insert(0, str(HERE))
    import smoke  # noqa: PLC0415

    saved = dict(os.environ)
    os.environ.update(server["env"])  # smoke signs with the emulator's keys
    try:
        results = asyncio.run(
            smoke.round_trip(server["port"], server["token"], "smoke@example.com")
        )
    finally:
        os.environ.clear()
        os.environ.update(saved)
    assert results["ack"]["type"] == "ack"
    assert results["frame"]["type"] == "data"
    log = server["log"].read_text()
    access = [
        json.loads(line.split(" ", 2)[2])
        for line in log.splitlines()
        if '"access": "lma-api"' in line
    ]
    assert {(a["field"], a["auth"], a["status"]) for a in access} >= {
        ("createCall", "iam", 200),
        ("getCall", "cognito", 200),
        ("updateCallStatus", "iam", 200),
    }
