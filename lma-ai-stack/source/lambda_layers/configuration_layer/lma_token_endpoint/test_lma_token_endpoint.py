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
