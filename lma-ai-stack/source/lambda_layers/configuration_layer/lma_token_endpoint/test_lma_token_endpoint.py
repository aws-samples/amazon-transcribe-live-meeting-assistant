# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The token endpoint rules, as the configuration layer carries them.

The rules themselves are exercised through their callers' tests
(oauth_manager, mcp_server_manager, and the meeting assistant's
test_mcp_token_requests.py); these check what the layer promises its callers.
"""

from __future__ import annotations

import ast
import socket
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
LAYER = HERE.parent
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))

import lma_token_endpoint  # noqa: E402

#: The modules of the standard library the rules module may import.
_STDLIB_ONLY = {"__future__", "ipaddress", "re", "socket", "typing", "urllib.parse"}


def test_the_rules_module_imports_the_standard_library_only() -> None:
    """A function that only checks URLs (mcp_server_manager) bundles no requests."""
    tree = ast.parse((HERE / "__init__.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported <= _STDLIB_ONLY, imported - _STDLIB_ONLY


def test_the_rules_module_loads_without_requests() -> None:
    code = (
        "import sys; sys.modules['requests'] = None; sys.modules['urllib3'] = None; "
        f"sys.path.insert(0, {str(LAYER)!r}); import lma_token_endpoint; print('ok')"
    )
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert run.stdout.strip() == "ok", run.stderr


@pytest.mark.parametrize(
    "token_url",
    [
        "http://login.example.test/token",
        "https://user@login.example.test/token",
        "https://login.example.test:notaport/token",
        "https://login.example.test/to ken",
        "https://" + "a" * lma_token_endpoint.MAX_TOKEN_URL_LENGTH,
        None,
        42,
    ],
)
def test_a_token_url_that_is_not_plain_https_is_refused_before_it_is_resolved(
    token_url, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_dns(*_args):
        raise AssertionError("resolved")

    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", no_dns)
    with pytest.raises(lma_token_endpoint.TokenUrlError) as refused:
        lma_token_endpoint.validate_token_url(token_url)
    assert str(refused.value) == lma_token_endpoint.TOKEN_URL_HELP


def test_a_token_url_on_public_addresses_only_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        lma_token_endpoint, "_addresses_of", lambda _h, _p: {"1.1.1.1", "2606:4700:4700::1111"}
    )
    url = "https://login.example.test/oauth/token"
    assert lma_token_endpoint.validate_token_url(url) == url


@pytest.mark.parametrize(
    "failure", [socket.gaierror(socket.EAI_AGAIN, "Temporary failure"), OSError("no route")]
)
def test_a_host_that_cannot_be_resolved_is_refused_with_its_own_text(
    failure: OSError, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unresolved(*_args):
        raise failure

    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", unresolved)
    with pytest.raises(lma_token_endpoint.TokenUrlUnresolvedError) as refused:
        lma_token_endpoint.validate_token_url("https://login.example.test/token")
    # Callers that catch TokenUrlError catch it too.
    assert isinstance(refused.value, lma_token_endpoint.TokenUrlError)
    assert str(refused.value) == lma_token_endpoint.TOKEN_URL_UNRESOLVED


def test_a_host_that_resolves_to_no_address_is_refused_as_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", lambda _h, _p: set())
    with pytest.raises(lma_token_endpoint.TokenUrlUnresolvedError):
        lma_token_endpoint.validate_token_url("https://login.example.test/token")


def test_a_host_on_a_non_public_address_is_refused_with_the_help_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", lambda _h, _p: {"10.0.0.5"})
    with pytest.raises(lma_token_endpoint.TokenUrlError) as refused:
        lma_token_endpoint.validate_token_url("https://login.example.test/token")
    assert not isinstance(refused.value, lma_token_endpoint.TokenUrlUnresolvedError)
    assert str(refused.value) == lma_token_endpoint.TOKEN_URL_HELP


# ---------------------------------------------------------------------------
# Addresses that carry an IPv4 address
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address,embedded",
    [
        ("::ffff:127.0.0.1", "127.0.0.1"),
        ("::127.0.0.1", "127.0.0.1"),
        ("::a9fe:a9fe", "169.254.169.254"),
        ("64:ff9b::7f00:1", "127.0.0.1"),
        ("64:ff9b::a00:5", "10.0.0.5"),
        ("64:ff9b::101:101", "1.1.1.1"),
    ],
)
def test_classifies_ipv4_carrying_ipv6_literal_by_embedded_address(address, embedded) -> None:
    assert lma_token_endpoint._is_public(address) == lma_token_endpoint._is_public(embedded)
    assert lma_token_endpoint.is_refused_server_address(
        address
    ) == lma_token_endpoint.is_refused_server_address(embedded)


@pytest.mark.parametrize("address", ["::127.0.0.1", "::a9fe:a9fe", "64:ff9b::7f00:1"])
def test_token_url_on_ipv4_carrying_literal_of_non_public_address_is_refused(
    address, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", lambda _h, _p: {address})
    with pytest.raises(lma_token_endpoint.TokenUrlError):
        lma_token_endpoint.validate_token_url("https://login.example.test/token")


# ---------------------------------------------------------------------------
# MCP server endpoint destinations
# ---------------------------------------------------------------------------

REFUSED_SERVER_ADDRESSES = [
    "127.0.0.1",
    "127.10.20.30",
    "::1",
    "169.254.169.254",
    "169.254.10.1",
    "fe80::1",
    "fd00:ec2::254",
    "0.0.0.0",
    "0.1.2.3",
    "::",
    "224.0.0.1",
    "ff02::1",
    "::ffff:127.0.0.1",
]
ACCEPTED_SERVER_ADDRESSES = [
    "1.1.1.1",
    "10.0.0.5",
    "172.16.4.4",
    "192.168.1.10",
    "fd12:3456::1",
    "2606:4700::1111",
]


@pytest.mark.parametrize("address", REFUSED_SERVER_ADDRESSES)
def test_server_endpoint_address_rule_refuses_loopback_link_local_unspecified_and_multicast(
    address,
) -> None:
    assert lma_token_endpoint.is_refused_server_address(address)


@pytest.mark.parametrize("address", ACCEPTED_SERVER_ADDRESSES)
def test_server_endpoint_address_rule_accepts_public_and_private_unicast(address) -> None:
    assert not lma_token_endpoint.is_refused_server_address(address)


@pytest.mark.parametrize("address", REFUSED_SERVER_ADDRESSES)
def test_rejects_server_url_resolving_to_refused_address(
    address, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", lambda _h, _p: {"1.1.1.1", address})
    with pytest.raises(lma_token_endpoint.ServerUrlError) as refused:
        lma_token_endpoint.validate_server_url_destination("https://mcp.example.test/mcp")
    assert not isinstance(refused.value, lma_token_endpoint.ServerUrlUnresolvedError)
    assert str(refused.value) == lma_token_endpoint.SERVER_URL_DESTINATION_HELP


@pytest.mark.parametrize(
    "server_url",
    [
        "http://localhost:8080/mcp",
        "http://127.0.0.1/mcp",
        "https://[::1]/mcp",
        "http://2130706433/mcp",
        "http://169.254.169.254/latest",
    ],
)
def test_rejects_server_url_on_loopback_address(server_url) -> None:
    # Resolved for real: each host is a numeric address or the local name.
    with pytest.raises(lma_token_endpoint.ServerUrlError):
        lma_token_endpoint.validate_server_url_destination(server_url)


@pytest.mark.parametrize(
    "server_url", ["http://mcp.internal.example.test:8080/mcp", "https://mcp.example.test/mcp"]
)
def test_accepts_server_url_on_public_or_private_address(
    server_url, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", lambda _h, _p: {"10.0.0.5", "1.1.1.1"})
    assert lma_token_endpoint.validate_server_url_destination(server_url) == server_url


@pytest.mark.parametrize(
    "server_url", ["ftp://mcp.example.test/", "https:///mcp", "http://a:99999/", None]
)
def test_rejects_server_url_without_http_scheme_host_and_port(server_url) -> None:
    with pytest.raises(lma_token_endpoint.ServerUrlError):
        lma_token_endpoint.validate_server_url_destination(server_url)


def test_server_url_whose_host_cannot_be_resolved_is_refused_as_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unresolved(_h, _p):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", unresolved)
    with pytest.raises(lma_token_endpoint.ServerUrlUnresolvedError):
        lma_token_endpoint.validate_server_url_destination("https://mcp.example.test/mcp")
