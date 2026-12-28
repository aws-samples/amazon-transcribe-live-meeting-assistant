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


@pytest.fixture(name="mint")
def mint_fixture(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-gov-west-1")
    monkeypatch.syspath_prepend(str(MINTER_DIR))
    sys.modules.pop("index", None)
    module = _load(MINTER_DIR / "index.py", "vnc_edge_token_minter")
    return module.mint_token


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


def test_plugin_uses_the_standard_library_only():
    # websockify runs under the image's system Python, which has no boto3.
    source = PLUGIN.read_text()
    imports = {line.split()[1].split(".")[0] for line in source.splitlines()
               if line.startswith(("import ", "from "))}
    assert imports <= {"base64", "hashlib", "hmac", "json", "os", "time"}


def test_entrypoint_checks_tokens_in_the_task_only_when_a_signing_secret_is_configured():
    script = ENTRYPOINT.read_text()
    block = script[script.index('WEBSOCKIFY_ENV=()'):script.index("WEBSOCKIFY_PID=$!")]
    assert 'if [ -n "$VNC_TOKEN_SIGNING_SECRET_ARN" ]' in block
    assert "--token-plugin lma_vnc_token.SignedViewerToken" in block
    # Without the secret the proxy targets the local VNC server directly, as before.
    assert "WEBSOCKIFY_TARGET=(localhost:5900)" in block
    # A secret that cannot be fetched leaves an empty file: every viewer is refused.
    assert ': > "$VNC_TOKEN_SECRET_FILE"' in block
    assert "umask 077" in block
    # Read with the AWS SDK for JavaScript: the image installs no AWS CLI.
    assert 'node /srv/dist/read-secret.js "$VNC_TOKEN_SIGNING_SECRET_ARN"' in block
    assert "aws secretsmanager" not in block


def test_the_secret_reader_is_part_of_the_build():
    backend = REPO / "lma-virtual-participant-stack" / "backend"
    assert (backend / "src" / "read-secret.ts").is_file()
    dockerfile = (backend / "Dockerfile").read_text()
    # dist/ is built in the image from src/, which COPY . /srv brings in.
    assert "COPY . /srv" in dockerfile and "npm run build" in dockerfile
