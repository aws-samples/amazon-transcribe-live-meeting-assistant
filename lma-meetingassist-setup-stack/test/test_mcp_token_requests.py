#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's OAuth token requests to an MCP server's stored token URL.

The client-credentials request and the refresh request are held to the rules
the OAuth sign-in applies (lma_token_endpoint, from the configuration layer):
the token URL is checked before each request, the request goes through the
session that checks the connected peer and follows no redirect, and a refusal
is reported in fixed text, never with the endpoint's answer.

No network and no DNS: the session's ``post`` is a stand-in, and every host
resolves to what ``resolved`` maps it to.
"""

from __future__ import annotations

import json
import logging
import os
import socket
from typing import Any, Dict
from unittest import mock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")

import lma_token_endpoint  # noqa: E402  (the configuration layer; conftest puts it on the path)
import mcp_server_loader as loader  # noqa: E402
import requests  # noqa: E402
from lma_token_endpoint.session import PublicPeerAdapter  # noqa: E402

PUBLIC_ADDRESS = "1.1.1.1"
TOKEN_URL = "https://login.example.test/oauth/token"  # nosec B105 - a test endpoint URL
#: A value that must never reach a log line or an error.
WITHHELD = "value-to-withhold-1526"

CLIENT_CREDENTIALS = {
    "grantType": "client_credentials",
    "clientId": "client-1",
    "clientSecret": "secret-1",  # pragma: allowlist secret
    "tokenUrl": TOKEN_URL,
    "scopes": ["read"],
}
AUTHORIZATION_CODE = {
    "grantType": "authorization_code",
    "clientId": "client-1",
    "tokenUrl": TOKEN_URL,
    "accessToken": "encrypted-access",
    "refreshToken": "encrypted-refresh",
    "expiresAt": 0,
}


@pytest.fixture(autouse=True)
def resolved(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    answers: Dict[str, Any] = {}

    def addresses_of(host: str, _port: int):
        answer = answers.get(host, {PUBLIC_ADDRESS})
        if isinstance(answer, Exception):
            raise answer
        return set(answer)

    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", addresses_of)
    return answers


class Answer:
    def __init__(self, status_code: int = 200, body: Any = None):
        self.status_code = status_code
        self._body = {"access_token": "new-access", "expires_in": 3600} if body is None else body  # nosec B105 - a stub value
        self.text = "" if isinstance(self._body, Exception) else json.dumps(self._body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


@pytest.fixture
def post(monkeypatch: pytest.MonkeyPatch) -> mock.Mock:
    sent = mock.Mock(return_value=Answer())
    monkeypatch.setattr(loader.TOKEN_SESSION, "post", sent)
    # Neither path needs KMS or DynamoDB for what these tests check.
    monkeypatch.setattr(loader, "decrypt_token", lambda value: f"plain-{value}")
    monkeypatch.setattr(loader, "encrypt_token", lambda value: f"enc-{value}")
    table = mock.Mock()
    table.get_item.return_value = {}
    monkeypatch.setattr(loader.dynamodb, "Table", lambda _name: table)
    return sent


def _client_credentials(**changes):
    return loader.get_client_credentials_token({**CLIENT_CREDENTIALS, **changes})


def _refresh(**changes):
    return loader.refresh_oauth_token_inline("srv", "111122223333", {**AUTHORIZATION_CODE, **changes})


REQUESTS = [pytest.param(_client_credentials, id="client-credentials"), pytest.param(_refresh, id="refresh")]

REFUSED_TOKEN_URLS = [
    "http://login.example.test/oauth/token",
    "https://user:pw@login.example.test/oauth/token",  # pragma: allowlist secret
    "https://" + "a" * 2050 + ".example.test/token",
    "ftp://login.example.test/token",
    None,
    "",
]


@pytest.mark.parametrize("request_token", REQUESTS)
def test_token_requests_go_to_a_public_https_token_url(request_token, post) -> None:
    assert request_token() == "new-access"
    (url,), kwargs = post.call_args
    assert url == TOKEN_URL
    assert kwargs["allow_redirects"] is False


@pytest.mark.parametrize("request_token", REQUESTS)
@pytest.mark.parametrize("token_url", REFUSED_TOKEN_URLS)
def test_token_requests_refuse_a_token_url_that_is_not_public_https(request_token, token_url, post) -> None:
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token(tokenUrl=token_url)
    assert str(refused.value) == lma_token_endpoint.TOKEN_URL_HELP
    post.assert_not_called()


@pytest.mark.parametrize("request_token", REQUESTS)
@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1", "fd00::1"])
def test_token_requests_refuse_a_token_url_resolving_to_a_non_public_address(
    request_token, address, post, resolved
) -> None:
    """Resolved again for each request, so a host that now resolves elsewhere is refused."""
    resolved["login.example.test"] = {PUBLIC_ADDRESS, address}
    with pytest.raises(loader.TokenRequestError):
        request_token()
    post.assert_not_called()


@pytest.mark.parametrize("request_token", REQUESTS)
def test_token_requests_refuse_a_token_url_whose_host_does_not_resolve(request_token, post, resolved) -> None:
    resolved["login.example.test"] = socket.gaierror("Name or service not known")
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token()
    assert str(refused.value) == lma_token_endpoint.TOKEN_URL_UNRESOLVED
    post.assert_not_called()


@pytest.mark.parametrize("request_token", REQUESTS)
def test_a_redirect_is_answered_as_a_refusal(request_token, post) -> None:
    post.return_value = Answer(302, {"location": "https://elsewhere.example.test/"})
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token()
    assert str(refused.value) == "The token endpoint refused the request (HTTP 302)"
    assert post.call_count == 1


@pytest.mark.parametrize("request_token", REQUESTS)
def test_token_request_error_does_not_include_provider_response(request_token, post, caplog) -> None:
    post.return_value = Answer(400, {"error": "invalid_grant", "error_description": WITHHELD})
    caplog.set_level(logging.DEBUG)
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token()
    assert str(refused.value) == "The token endpoint refused the request (HTTP 400): invalid_grant"
    assert WITHHELD not in caplog.text


@pytest.mark.parametrize("request_token", REQUESTS)
def test_an_unreachable_token_endpoint_is_reported_in_fixed_text(request_token, post, caplog) -> None:
    post.side_effect = requests.ConnectionError(f"{TOKEN_URL} {WITHHELD}")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token()
    assert str(refused.value) == lma_token_endpoint.TOKEN_REQUEST_UNREACHABLE
    assert refused.value.__cause__ is None and refused.value.__suppress_context__
    assert WITHHELD not in caplog.text


@pytest.mark.parametrize("request_token", REQUESTS)
@pytest.mark.parametrize("body", [{"token_type": "bearer"}, ["access_token"], ValueError("not json")])  # nosec B105 - stub values
def test_an_answer_without_an_access_token_is_refused_in_fixed_text(request_token, body, post) -> None:
    post.return_value = Answer(200, body)
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token()
    assert str(refused.value) == lma_token_endpoint.TOKEN_ANSWER_WITHOUT_TOKEN


def test_token_requests_use_the_session_that_checks_the_connected_peer() -> None:
    session = loader.TOKEN_SESSION
    assert session.trust_env is False
    assert isinstance(session.get_adapter("https://login.example.test/"), PublicPeerAdapter)
    with pytest.raises(requests.exceptions.InvalidSchema):
        session.post("http://login.example.test/token", data={}, timeout=(1, 1))


@pytest.mark.parametrize("request_token", REQUESTS)
def test_no_token_request_is_sent_without_the_configuration_layer(
    request_token, post, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loader, "lma_token_endpoint", None)
    with pytest.raises(loader.TokenRequestError) as refused:
        request_token()
    assert str(refused.value) == loader.TOKEN_RULES_UNAVAILABLE
    post.assert_not_called()


@pytest.mark.parametrize(
    ("auth_type", "oauth"),
    [("oauth_client_credentials", CLIENT_CREDENTIALS), ("oauth2", AUTHORIZATION_CODE)],
)
def test_a_server_whose_token_request_is_refused_is_skipped(auth_type, oauth, post, resolved, caplog) -> None:
    """The agent loads the other servers; the log line names the refusal, not the URL."""
    resolved["login.example.test"] = {"10.0.0.5"}
    caplog.set_level(logging.DEBUG)
    auth = json.dumps({"authType": auth_type, "oauth": {**oauth, "tokenUrl": f"{TOKEN_URL}?{WITHHELD}"}})
    headers, skip = loader._prepare_auth_for_http_server("srv", auth)
    assert skip is True
    assert "Authorization" not in headers["headers"]
    post.assert_not_called()
    assert WITHHELD not in caplog.text
