# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for scripts/meeting_guest/mcp_client.py (no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "mcp_client", ROOT / "scripts" / "meeting_guest" / "mcp_client.py"
)
assert _spec and _spec.loader
mc = importlib.util.module_from_spec(_spec)
sys.modules["mcp_client"] = mc
_spec.loader.exec_module(mc)

ENDPOINT = "https://api.example.com/mcp"


def test_key_file_needs_an_https_endpoint_and_a_key(tmp_path):
    path = tmp_path / "key.json"
    path.write_text(json.dumps({"endpoint": ENDPOINT, "keyValue": "k-123"}), encoding="utf-8")
    assert mc.load_key_file(path) == (ENDPOINT, "k-123")
    path.write_text(json.dumps({"endpoint": "http://api.example.com/mcp", "keyValue": "k"}))
    with pytest.raises(ValueError, match="https"):
        mc.load_key_file(path)
    path.write_text(json.dumps({"endpoint": ENDPOINT}))
    with pytest.raises(ValueError, match="keyValue"):
        mc.load_key_file(path)


def test_a_call_sends_a_tools_call_with_the_key_as_a_bearer_and_parses_the_answer():
    sent = []

    def post(endpoint, key, body):
        sent.append((endpoint, key, json.loads(body)))
        text = json.dumps({"meetings": [{"meetingId": "m-1"}]})
        return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}

    client = mc.McpClient(ENDPOINT, "k-123", post=post)
    assert client.call("list_meetings", {"limit": 1}) == {"meetings": [{"meetingId": "m-1"}]}
    endpoint, key, body = sent[0]
    assert (endpoint, key) == (ENDPOINT, "k-123")
    assert body["method"] == "tools/call"
    assert body["params"] == {"name": "list_meetings", "arguments": {"limit": 1}}
    assert "k-123" not in repr(client)


def test_tool_errors_raise():
    with pytest.raises(mc.McpError):
        mc.tool_result({"error": {"code": -32601, "message": "no such tool"}})
    with pytest.raises(mc.McpError, match="not found"):
        mc.tool_result(
            {"result": {"isError": True, "content": [{"type": "text", "text": "not found"}]}}
        )
    with pytest.raises(mc.McpError):
        mc.tool_result({"result": {}})
    assert mc.tool_result({"result": {"content": [{"type": "text", "text": "plain"}]}}) == "plain"


def test_only_https_is_posted_to():
    with pytest.raises(ValueError):
        mc._post("file:///etc/hosts", "k", b"{}")  # pylint: disable=protected-access
