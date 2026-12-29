# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The live view's in-task token check (backend/vnc/lma_vnc_token.py).

Where no CloudFront distribution and Lambda@Edge function sit in front of the
live view's load balancer (AWS GovCloud (US)), the Virtual Participant's
websockify checks each viewer's token with this plugin. The tokens are minted by
the AI stack's createVncEdgeToken resolver, so the tests mint them with that
resolver's own ``mint_token`` and check that the plugin admits exactly what the
Lambda@Edge function admits.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PLUGIN = REPO / "lma-virtual-participant-stack" / "backend" / "vnc" / "lma_vnc_token.py"
MINTER_DIR = REPO / "lma-ai-stack" / "source" / "lambda_functions" / "vnc_edge_token"
ENTRYPOINT = REPO / "lma-virtual-participant-stack" / "backend" / "entrypoint.sh"

SECRET = "s" * 64
VP_ID = "vp-1234"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="plugin")
def plugin_fixture():
    return _load(PLUGIN, "lma_vnc_token_under_test")


@pytest.fixture(name="minter")
def minter_fixture(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-gov-west-1")
    monkeypatch.syspath_prepend(str(MINTER_DIR))
    sys.modules.pop("index", None)
    return _load(MINTER_DIR / "index.py", "vnc_edge_token_minter")


@pytest.fixture(name="mint")
def mint_fixture(minter):
    return minter.mint_token


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _signed(payload: dict, secret: str = SECRET) -> str:
    body = _b64(json.dumps(payload).encode())
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(signature)}"


def test_admits_a_token_the_resolver_minted_for_this_participant(plugin, mint):
    token = mint(SECRET, VP_ID, int(plugin.time.time()) + 300)
    assert plugin.verify_token(token, SECRET, VP_ID)


def test_rejects_a_token_for_another_participant(plugin, mint):
    token = mint(SECRET, "vp-other", int(plugin.time.time()) + 300)
    assert not plugin.verify_token(token, SECRET, VP_ID)


def test_rejects_a_token_signed_with_another_secret(plugin, mint):
    token = mint("t" * 64, VP_ID, int(plugin.time.time()) + 300)
    assert not plugin.verify_token(token, SECRET, VP_ID)


def test_rejects_an_expired_token(plugin, mint):
    token = mint(SECRET, VP_ID, int(plugin.time.time()) - 1)
    assert not plugin.verify_token(token, SECRET, VP_ID)


def test_rejects_an_expiry_beyond_the_ceiling(plugin):
    now = 1_000_000.0
    payload = {"vpId": VP_ID, "prefix": f"/vnc/{VP_ID}", "exp": now + 3601}
    assert not plugin.verify_token(_signed(payload), SECRET, VP_ID, now=now)
    payload["exp"] = now + 60
    assert plugin.verify_token(_signed(payload), SECRET, VP_ID, now=now)


@pytest.mark.parametrize("exp", ["NaN", "Infinity", "soon", None])
def test_rejects_an_expiry_that_is_not_a_time(plugin, exp):
    payload = {"vpId": VP_ID, "prefix": f"/vnc/{VP_ID}", "exp": exp}
    assert not plugin.verify_token(_signed(payload), SECRET, VP_ID)


def test_rejects_a_token_for_another_path(plugin):
    payload = {"vpId": VP_ID, "prefix": "/vnc/vp-other", "exp": plugin.time.time() + 60}
    assert not plugin.verify_token(_signed(payload), SECRET, VP_ID)


@pytest.mark.parametrize("token", ["", "abc", "a.b.c", "!!!.???", None])
def test_rejects_a_malformed_token(plugin, token):
    assert not plugin.verify_token(token, SECRET, VP_ID)


def test_rejects_every_token_without_a_secret_or_participant(plugin, mint):
    token = mint(SECRET, VP_ID, int(plugin.time.time()) + 300)
    assert not plugin.verify_token(token, "", VP_ID)
    assert not plugin.verify_token(token, SECRET, "")


def test_plugin_connects_an_admitted_viewer_to_the_local_vnc_server(plugin, mint, tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_PARTICIPANT_ID", VP_ID)
    source = tmp_path / "secret"
    source.write_text(SECRET + "\n")
    lookup = plugin.SignedViewerToken(str(source)).lookup
    assert lookup(mint(SECRET, VP_ID, int(plugin.time.time()) + 300)) == ("localhost", 5900)
    assert lookup(mint(SECRET, "vp-other", int(plugin.time.time()) + 300)) is None


def test_plugin_refuses_every_viewer_when_the_secret_is_missing_or_empty(plugin, mint, tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_PARTICIPANT_ID", VP_ID)
    token = mint(SECRET, VP_ID, int(plugin.time.time()) + 300)
    assert plugin.SignedViewerToken(str(tmp_path / "absent")).lookup(token) is None
    empty = tmp_path / "empty"
    empty.write_text("")
    assert plugin.SignedViewerToken(str(empty)).lookup(token) is None


def test_admits_a_token_signed_with_this_participants_key(plugin, minter, monkeypatch):
    monkeypatch.setenv("VIEWER_TOKEN_KEY_SCOPE", "participant")
    key = minter.participant_key(SECRET, VP_ID)
    token = minter.mint_token(minter.signing_key(SECRET, VP_ID), VP_ID, int(plugin.time.time()) + 300)
    assert plugin.verify_token(token, key, VP_ID)


def test_rejects_a_token_signed_with_the_deployment_secret_when_holding_a_participant_key(plugin, minter):
    key = minter.participant_key(SECRET, VP_ID)
    token = minter.mint_token(SECRET, VP_ID, int(plugin.time.time()) + 300)
    assert not plugin.verify_token(token, key, VP_ID)


def test_rejects_a_token_for_this_participant_signed_with_another_participants_key(plugin, minter):
    key = minter.participant_key(SECRET, VP_ID)
    other_key = minter.participant_key(SECRET, "vp-other")
    token = minter.mint_token(other_key, VP_ID, int(plugin.time.time()) + 300)
    assert not plugin.verify_token(token, key, VP_ID)
    # And another participant's task, holding its own key, refuses this participant's tokens.
    own = minter.mint_token(key, VP_ID, int(plugin.time.time()) + 300)
    assert not plugin.verify_token(own, other_key, "vp-other")


def test_plugin_uses_the_standard_library_only():
    # websockify runs under the image's system Python, which has no boto3.
    source = PLUGIN.read_text()
    imports = {line.split()[1].split(".")[0] for line in source.splitlines()
               if line.startswith(("import ", "from "))}
    assert imports <= {"base64", "hashlib", "hmac", "json", "os", "time"}


def _token_block() -> str:
    script = ENTRYPOINT.read_text()
    return script[script.index("WEBSOCKIFY_ENV=()") : script.index('env "${WEBSOCKIFY_ENV[@]}" websockify')]


def test_entrypoint_checks_tokens_in_the_task_only_when_the_check_is_configured():
    block = _token_block()
    assert 'if [ "$VNC_VIEWER_TOKEN_CHECK" = "true" ]' in block
    assert "--token-plugin lma_vnc_token.SignedViewerToken" in block
    # Without the check the proxy targets the local VNC server directly, as before.
    assert "WEBSOCKIFY_TARGET=(localhost:5900)" in block
    assert "umask 077" in _key_capture_block()
    # The task is given its own participant's key, never the deployment secret.
    assert "VNC_TOKEN_SIGNING_SECRET_ARN" not in ENTRYPOINT.read_text()
    assert "secretsmanager" not in block


def _key_capture_block() -> str:
    script = ENTRYPOINT.read_text()
    start = script.index("# This participant's own live view key")
    end = script.index("unset VNC_VIEWER_KEY\n", start) + len("unset VNC_VIEWER_KEY\n")
    return script[start:end]


def test_entrypoint_drops_the_key_from_the_environment_before_starting_any_process():
    script = ENTRYPOINT.read_text()
    capture = script.index("# This participant's own live view key")
    unset = script.index("unset VNC_VIEWER_KEY", capture)
    for started in ("push_booting_status &", "Xvfb :99", "x11vnc \\\n", "websockify \\\n", "node dist/index.js"):
        assert unset < script.index(started), started


def _run_token_block(tmp_path, **env):
    import os
    import subprocess

    key_file = tmp_path / "viewer-key"
    block = (_key_capture_block() + _token_block()).replace("/tmp/.vnc_token_secret", str(key_file))
    script = block + 'echo "KEY_AFTER=${VNC_VIEWER_KEY-unset}"\necho "ARGS=${WEBSOCKIFY_TOKEN_ARGS[*]}"\n'
    result = subprocess.run(
        ["bash", "-c", script],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return result, key_file


def test_entrypoint_writes_the_participants_key_for_the_plugin_and_drops_it_from_the_environment(tmp_path):
    result, key_file = _run_token_block(tmp_path, VNC_VIEWER_TOKEN_CHECK="true", VNC_VIEWER_KEY="k" * 64)
    assert key_file.read_text() == "k" * 64
    assert (key_file.stat().st_mode & 0o777) == 0o600
    assert "KEY_AFTER=unset" in result.stdout
    assert f"--token-source {key_file}" in result.stdout
    assert "k" * 64 not in result.stdout + result.stderr


def test_entrypoint_without_a_key_leaves_the_file_empty_so_every_viewer_is_refused(tmp_path):
    result, key_file = _run_token_block(tmp_path, VNC_VIEWER_TOKEN_CHECK="true")
    assert key_file.read_text() == ""
    assert "--token-plugin" in result.stdout
    assert "refuse every viewer" in result.stderr


def test_entrypoint_without_the_check_uses_no_plugin_and_drops_a_stray_key(tmp_path):
    result, key_file = _run_token_block(tmp_path, VNC_VIEWER_KEY="k" * 64)
    assert not key_file.exists()
    assert "ARGS=\n" in result.stdout
    assert "KEY_AFTER=unset" in result.stdout
