#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The streamable HTTP transport the agent opens to an HTTP MCP server.

mcp 2.x renamed ``streamablehttp_client`` to ``streamable_http_client`` and
moved request headers onto the HTTP client it is given; the agent's layer takes
whichever mcp release strands-agents resolves to. These tests run the factory
against stand-ins for both APIs, and, when mcp is installed, check that the
installed release still offers one of them. They also check that the agent
connects only to an endpoint the stored-endpoint rule accepts
(lma_token_endpoint.validate_server_url_destination), resolved again each
time the transport opens.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import types

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")

import lma_token_endpoint  # noqa: E402  (the configuration layer; conftest puts it on the path)
import mcp_server_loader  # noqa: E402

MODULE = "mcp.client.streamable_http"


@pytest.fixture(autouse=True)
def resolved(monkeypatch):
    """No DNS: each host resolves to what ``resolved`` maps it to (a public address by default)."""
    answers = {}

    def addresses_of(host, _port):
        answer = answers.get(host, {"1.1.1.1"})
        if isinstance(answer, Exception):
            raise answer
        return set(answer)

    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", addresses_of)
    return answers


def _install_fake(monkeypatch, **attrs):
    fake = types.ModuleType(MODULE)
    for name, value in attrs.items():
        setattr(fake, name, value)
    for parent in ("mcp", "mcp.client"):
        monkeypatch.setitem(sys.modules, parent, sys.modules.get(parent) or types.ModuleType(parent))
    monkeypatch.setitem(sys.modules, MODULE, fake)


class _FakeHttpClient:
    def __init__(self, headers, events):
        self.headers = headers
        self.events = events

    async def __aenter__(self):
        self.events.append("client-open")
        return self

    async def __aexit__(self, *exc):
        self.events.append("client-closed")


def _current_api(events):
    def create_mcp_http_client(headers=None):
        return _FakeHttpClient(headers, events)

    @contextlib.asynccontextmanager
    async def streamable_http_client(url, *, http_client=None):
        events.append(("transport-open", url, http_client.headers))
        yield "streams"
        events.append("transport-closed")

    return {"create_mcp_http_client": create_mcp_http_client, "streamable_http_client": streamable_http_client}


async def _open(factory):
    async with factory() as streams:
        return streams


def test_current_api_passes_headers_through_the_http_client(monkeypatch):
    events = []
    _install_fake(monkeypatch, **_current_api(events))
    factory = mcp_server_loader.streamable_http_transport(
        "https://example.test/mcp", {"Authorization": "Bearer t"}
    )
    assert events == []  # nothing is opened until the client starts
    assert asyncio.run(_open(factory)) == "streams"
    assert events[1] == ("transport-open", "https://example.test/mcp", {"Authorization": "Bearer t"})


def test_the_http_client_is_closed_with_the_transport(monkeypatch):
    events = []
    _install_fake(monkeypatch, **_current_api(events))
    factory = mcp_server_loader.streamable_http_transport("https://example.test/mcp", None)
    asyncio.run(_open(factory))
    asyncio.run(_open(factory))
    assert [e for e in events if isinstance(e, str)] == [
        "client-open", "transport-closed", "client-closed",
        "client-open", "transport-closed", "client-closed",
    ]


def test_earlier_api_is_used_when_the_current_one_is_absent(monkeypatch):
    calls = []

    def streamablehttp_client(url, headers=None):
        calls.append((url, headers))
        return "old-transport"

    _install_fake(monkeypatch, streamablehttp_client=streamablehttp_client)
    factory = mcp_server_loader.streamable_http_transport("https://example.test/mcp", None)
    assert factory() == "old-transport"
    assert calls == [("https://example.test/mcp", {})]


def test_load_http_mcp_server_builds_a_client(monkeypatch):
    events = []
    _install_fake(monkeypatch, **_current_api(events))
    created = {}

    class FakeMCPClient:
        def __init__(self, transport, prefix):
            created["transport"] = transport
            created["prefix"] = prefix

    tools_mcp = types.ModuleType("strands.tools.mcp")
    tools_mcp.MCPClient = FakeMCPClient
    for parent in ("strands", "strands.tools"):
        monkeypatch.setitem(sys.modules, parent, sys.modules.get(parent) or types.ModuleType(parent))
    monkeypatch.setitem(sys.modules, "strands.tools.mcp", tools_mcp)

    client = mcp_server_loader.load_http_mcp_server(
        "custom/deepwiki", "https://mcp.deepwiki.com/mcp", {"headers": {"X-Key": "k"}}
    )
    assert isinstance(client, FakeMCPClient)
    assert created["prefix"] == "custom_deepwiki"
    assert asyncio.run(_open(created["transport"])) == "streams"
    assert events[1] == ("transport-open", "https://mcp.deepwiki.com/mcp", {"X-Key": "k"})


def test_installed_mcp_offers_the_api_the_factory_uses():
    module = pytest.importorskip(MODULE)
    if hasattr(module, "streamable_http_client"):
        assert hasattr(module, "create_mcp_http_client")
    else:
        assert hasattr(module, "streamablehttp_client")


# ---------------------------------------------------------------------------
# Endpoint destinations: the rule the MCP server manager applies when the
# endpoint is stored, applied again before the agent connects.
# ---------------------------------------------------------------------------

INTERNAL_URL = "https://mcp.internal.example.test/mcp?key=value-to-withhold-1590"


def _install_fake_mcp_client(monkeypatch):
    created = {}

    class FakeMCPClient:
        def __init__(self, transport, prefix):
            created["transport"] = transport

    tools_mcp = types.ModuleType("strands.tools.mcp")
    tools_mcp.MCPClient = FakeMCPClient
    for parent in ("strands", "strands.tools"):
        monkeypatch.setitem(sys.modules, parent, sys.modules.get(parent) or types.ModuleType(parent))
    monkeypatch.setitem(sys.modules, "strands.tools.mcp", tools_mcp)
    return created


@pytest.mark.parametrize("address", ["169.254.169.254", "fe80::1", "fd00:ec2::254", "127.0.0.1", "::1"])
def test_loader_skips_server_resolving_to_link_local_address(monkeypatch, resolved, caplog, address):
    resolved["mcp.internal.example.test"] = {address}
    _install_fake(monkeypatch, **_current_api([]))
    created = _install_fake_mcp_client(monkeypatch)
    caplog.set_level(logging.DEBUG)

    server = {
        "ServerId": "remote",
        "PackageType": "streamable-http",
        "ServerUrl": INTERNAL_URL,
    }
    assert mcp_server_loader._create_mcp_client_for_server(server) is None
    assert created == {}
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "Skipped HTTP MCP server" in logged and "refused-address" in logged
    assert "value-to-withhold-1590" not in logged and "internal.example" not in logged


def test_loader_skips_server_whose_host_cannot_be_resolved(monkeypatch, resolved):
    resolved["mcp.internal.example.test"] = OSError("no such host")
    created = _install_fake_mcp_client(monkeypatch)
    assert mcp_server_loader.load_http_mcp_server("remote", INTERNAL_URL) is None
    assert created == {}


def test_loader_connects_to_server_on_private_address(monkeypatch, resolved):
    resolved["mcp.internal.example.test"] = {"10.0.0.5"}
    events = []
    _install_fake(monkeypatch, **_current_api(events))
    created = _install_fake_mcp_client(monkeypatch)
    assert mcp_server_loader.load_http_mcp_server("remote", INTERNAL_URL) is not None
    assert asyncio.run(_open(created["transport"])) == "streams"


def test_loader_connects_to_no_remote_server_without_the_endpoint_rules(monkeypatch):
    monkeypatch.setattr(mcp_server_loader, "lma_token_endpoint", None)
    created = _install_fake_mcp_client(monkeypatch)
    assert mcp_server_loader.load_http_mcp_server("remote", "https://example.test/mcp") is None
    assert created == {}


def test_transport_rechecks_the_host_each_time_it_opens(monkeypatch, resolved):
    events = []
    _install_fake(monkeypatch, **_current_api(events))
    factory = mcp_server_loader.streamable_http_transport(INTERNAL_URL, None)
    resolved["mcp.internal.example.test"] = {"10.0.0.5"}
    assert asyncio.run(_open(factory)) == "streams"

    resolved["mcp.internal.example.test"] = {"127.0.0.1"}
    events.clear()
    with pytest.raises(mcp_server_loader.ServerEndpointRefused):
        asyncio.run(_open(factory))
    assert events == []  # no HTTP client was opened


def test_earlier_api_transport_refuses_host_resolving_to_loopback_address(monkeypatch, resolved):
    calls = []
    _install_fake(monkeypatch, streamablehttp_client=lambda url, headers=None: calls.append(url))
    resolved["mcp.internal.example.test"] = {"127.0.0.1"}
    factory = mcp_server_loader.streamable_http_transport(INTERNAL_URL, None)
    with pytest.raises(mcp_server_loader.ServerEndpointRefused):
        factory()
    assert calls == []


def test_skipped_server_whose_id_is_its_endpoint_is_logged_by_digest(monkeypatch, resolved, caplog):
    resolved["mcp.internal.example.test"] = {"127.0.0.1"}
    caplog.set_level(logging.DEBUG)
    assert mcp_server_loader.load_http_mcp_server(INTERNAL_URL, INTERNAL_URL) is None
    (line,) = [r.getMessage() for r in caplog.records if "Skipped" in r.getMessage()]
    assert "value-to-withhold-1590" not in line and "internal.example" not in line


@pytest.mark.parametrize(
    "package, prefix",
    [
        ("awslabs.aws-serverless-mcp-server", "awslabs_aws_serverless_mcp_server"),
        ("strands-mcp-server", "strands_mcp_server"),
        ("plain_name", "plain_name"),
    ],
)
def test_a_pypi_server_s_tool_prefix_is_a_valid_bedrock_tool_name_part(package, prefix):
    assert mcp_server_loader.pypi_tool_prefix(package) == prefix
    # Bedrock's toolSpec.name pattern.
    assert re.fullmatch(r"[a-zA-Z0-9_-]+", f"{prefix}_get_iac_guidance")
