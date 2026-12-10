#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the OAuth manager resolver (no AWS calls)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

import pytest

os.environ.setdefault("OAUTH_STATE_TABLE", "oauth-state")
os.environ.setdefault("MCP_SERVERS_TABLE", "mcp-servers")
os.environ.setdefault("AWS_ACCOUNT_ID", "111122223333")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

sys.path.insert(0, str(Path(__file__).parent))

with mock.patch("boto3.resource"), mock.patch("boto3.client"):
    import index  # noqa: E402

# The token endpoint rules, from the configuration layer (conftest puts it on the path).
import lma_token_endpoint  # noqa: E402  pylint: disable=import-error
import requests  # noqa: E402

#: A public address every test host resolves to, unless a test says otherwise.
PUBLIC_ADDRESS = "1.1.1.1"


@pytest.fixture(autouse=True)
def resolved(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """No DNS in the tests: each host resolves to what ``resolved`` maps it to."""
    answers: Dict[str, Any] = {}

    def addresses_of(host: str, _port: int):
        answer = answers.get(host, {PUBLIC_ADDRESS})
        if isinstance(answer, Exception):
            raise answer
        return set(answer)

    monkeypatch.setattr(lma_token_endpoint, "_addresses_of", addresses_of)
    return answers


# ---------------------------------------------------------------------------
# Server identifier validation
# ---------------------------------------------------------------------------

ACCEPTED_SERVER_IDS = [
    "awslabs.aws-documentation-mcp-server",
    "io.github.owner/server-name",
    "salesforce",
    "Server_1",
    "https://example.test/mcp",
    "http://example.test:8080/mcp",
]

# Values the resolver must reject, mirroring the table in mcp_server_manager. The
# accepted set is a fixed character class, so the branches to cover are:
# whitespace, a character outside that class, a leading dash, more than one
# namespace separator, a scheme that is not http(s), and the empty value.
REJECTED_SERVER_IDS = [
    "server one",
    "server\tname",
    "server#name",
    "server%name",
    "server+name",
    "-server",
    "a/b/c",
    "server\\other",
    "server\nserver2",
    "ftp://example.test/mcp",
    "",
]


@pytest.mark.parametrize("server_id", ACCEPTED_SERVER_IDS)
def test_accepts_registry_name_or_endpoint_url(server_id: str) -> None:
    assert index.validate_server_id(server_id) == server_id


@pytest.mark.parametrize("server_id", REJECTED_SERVER_IDS)
def test_rejects_identifier_that_is_not_a_name_or_endpoint(server_id: str) -> None:
    with pytest.raises(index.ValidationError):
        index.validate_server_id(server_id)


def test_rejects_an_identifier_longer_than_the_limit() -> None:
    with pytest.raises(index.ValidationError):
        index.validate_server_id("a" * (index.MAX_SERVER_ID_LENGTH + 1))


def test_rejects_a_non_string_identifier() -> None:
    with pytest.raises(index.ValidationError):
        index.validate_server_id({"id": "server"})


def test_error_message_names_the_accepted_form() -> None:
    with pytest.raises(index.ValidationError) as excinfo:
        index.validate_server_id("a/b/c")
    assert "registry name" in str(excinfo.value)


@pytest.mark.parametrize("url", ["https://example.test/mcp", "http://example.test/mcp"])
def test_accepts_an_http_endpoint_as_the_server_url(url: str) -> None:
    assert index.validate_server_url(url) == url


@pytest.mark.parametrize("url", ["example.test/mcp", "ftp://example.test", "", None])
def test_rejects_a_server_url_that_is_not_an_http_endpoint(url: Any) -> None:
    with pytest.raises(index.ValidationError):
        index.validate_server_url(url)


# ---------------------------------------------------------------------------
# Admin group check
# ---------------------------------------------------------------------------

ADMIN_ONLY = ["initOAuthFlow", "handleOAuthCallback"]


def _event(field: str, claims: Optional[Dict[str, Any]] = None, **input_fields: Any) -> dict:
    event: dict = {"info": {"fieldName": field}, "arguments": {"input": dict(input_fields)}}
    if claims is not None:
        event["identity"] = {"claims": claims}
    return event


@pytest.mark.parametrize("groups", [["Admin"], ["Users", "Admin"], "Admin", "Users,Admin"])
def test_admin_group_accepted_as_list_and_as_comma_joined_string(groups: Any) -> None:
    caller = index._get_caller_identity(_event("initOAuthFlow", {"cognito:groups": groups}))
    assert caller["is_admin"] is True


@pytest.mark.parametrize(
    "groups", [[], ["Users"], "Users", "Users,Guests", "Administrators", None, 7]
)
def test_non_admin_group_claims_are_not_admin(groups: Any) -> None:
    caller = index._get_caller_identity(_event("initOAuthFlow", {"cognito:groups": groups}))
    assert caller["is_admin"] is False


def test_absent_identity_is_not_admin() -> None:
    assert index._get_caller_identity({"info": {"fieldName": "initOAuthFlow"}})["is_admin"] is False


@pytest.mark.parametrize("field", ADMIN_ONLY)
@pytest.mark.parametrize("claims", [None, {}, {"cognito:groups": ["Users"]}, {"sub": "u1"}])
def test_oauth_fields_require_admin_group(field: str, claims: Optional[dict]) -> None:
    with pytest.raises(Exception, match="Unauthorized"):
        index.handler(_event(field, claims, serverId="s1"), None)


@pytest.mark.parametrize(
    ("field", "operation"),
    [
        ("initOAuthFlow", "init_oauth_flow"),
        ("handleOAuthCallback", "handle_oauth_callback"),
    ],
)
def test_oauth_fields_run_for_an_admin_caller(field: str, operation: str) -> None:
    event = _event(field, {"cognito:groups": ["Admin"], "cognito:username": "root"}, serverId="s1")

    with mock.patch.object(index, operation, return_value={"success": True}) as routed:
        assert index.handler(event, None) == {"success": True}

    routed.assert_called_once()


SIBLING = Path(__file__).resolve().parent.parent / "mcp_server_manager" / "index.py"


def _sibling_source() -> str:
    if not SIBLING.is_file():
        pytest.skip(f"{SIBLING} not found")
    return SIBLING.read_text(encoding="utf-8")


def test_the_admin_check_matches_the_mcp_server_manager_copy() -> None:
    """The two functions are packaged separately, so the check is duplicated.

    Nothing imports across function directories at runtime, so this compares the
    two copies; a change to one without the other fails here. The comparison is
    on the parsed tree rather than the source text, so reformatting one file or
    rewording a comment does not turn the suite red for no behavioural reason.
    """
    sibling_text = _sibling_source()

    def behaviour_of(text: str, names: tuple[str, ...]) -> Dict[str, str]:
        found = {
            node.name: ast.dump(node)
            for node in ast.parse(text).body
            if isinstance(node, ast.FunctionDef) and node.name in names
        }
        assert set(found) == set(names), f"missing {set(names) - set(found)}"
        return found

    shared = ("_get_caller_identity", "_require_admin")
    own_text = Path(index.__file__).read_text(encoding="utf-8")
    assert behaviour_of(own_text, shared) == behaviour_of(sibling_text, shared)


def test_the_per_account_server_limit_matches_the_mcp_server_manager_copy() -> None:
    assert f"MAX_SERVERS_PER_ACCOUNT = {index.MAX_SERVERS_PER_ACCOUNT}" in _sibling_source()


def test_the_length_bound_matches_the_mcp_server_manager_copy() -> None:
    """Both values bound the same stored field, so they have to be the same number."""
    assert f"MAX_PACKAGE_SPECIFIER_LENGTH = {index.MAX_SERVER_ID_LENGTH}" in _sibling_source()


def test_the_endpoint_pattern_matches_the_mcp_server_manager_copy() -> None:
    """Both validate the endpoint that ends up in the same stored field."""
    sibling_pattern = re.search(
        r"HTTP_ENDPOINT_PATTERN = re\.compile\(r\"(?P<pattern>[^\"]+)\"\)", _sibling_source()
    )
    assert sibling_pattern, "mcp_server_manager no longer defines HTTP_ENDPOINT_PATTERN"
    assert sibling_pattern.group("pattern") == index.HTTP_ENDPOINT_PATTERN.pattern


@pytest.mark.parametrize("control", ["\x00", "\x01", "\x1f", "\x7f", "\n", "\t", " "])
def test_an_endpoint_holds_no_whitespace_or_control_characters(control: str) -> None:
    with pytest.raises(index.ValidationError):
        index.validate_server_url(f"https://example.test/mcp{control}x")


# ---------------------------------------------------------------------------
# Writes to the account-wide servers table
# ---------------------------------------------------------------------------

ADMIN_CLAIMS = {"cognito:groups": ["Admin"], "cognito:username": "root"}

STATE_ROW = {
    "State": "state-1",
    "ServerId": "io.github.owner/server-name",
    "AccountId": "111122223333",
    "Provider": "example",
    "ClientId": "client-1",
    "TokenUrl": "https://example.test/token",
    "CodeChallenge": "challenge",
}


class _FakeTokenResponse:
    status_code = 200
    text = ""

    @staticmethod
    def json() -> Dict[str, Any]:
        return {"access_token": "a", "refresh_token": "r", "expires_in": 3600}  # nosec B105 - stub values


def _tables(state_table: mock.Mock, servers_table: mock.Mock):
    """Return a Table() side effect that hands out the table asked for."""

    def table(name: str) -> mock.Mock:
        return state_table if name == index.OAUTH_STATE_TABLE else servers_table

    return table


def _init_event(**overrides: Any) -> dict:
    fields = {
        "serverId": "io.github.owner/server-name",
        "provider": "example",
        "clientId": "client-1",
        "authorizationUrl": "https://example.test/authorize",
        "tokenUrl": "https://example.test/token",
        "codeChallenge": "challenge",
    }
    fields.update(overrides)
    return _event("initOAuthFlow", ADMIN_CLAIMS, **fields)


def _init_tables(existing_servers: list, server_exists: bool = False) -> tuple:
    state_table = mock.Mock()
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {"Item": {"ServerId": "s"}} if server_exists else {}
    servers_table.query.return_value = {"Items": existing_servers}
    return state_table, servers_table


def test_init_stores_state_for_an_accepted_identifier() -> None:
    state_table, servers_table = _init_tables([])

    with mock.patch.object(
        index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)
    ):
        result = index.handler(_init_event(), None)

    assert "authorizationUrl" in result
    state_table.put_item.assert_called_once()


def test_init_refuses_when_the_account_is_at_the_server_limit() -> None:
    """The limit is reported before the user is sent to the provider."""
    existing = [{"ServerId": f"s{n}"} for n in range(index.MAX_SERVERS_PER_ACCOUNT)]
    state_table, servers_table = _init_tables(existing)

    with mock.patch.object(
        index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)
    ):
        result = index.handler(_init_event(), None)

    assert result["success"] is False
    assert str(index.MAX_SERVERS_PER_ACCOUNT) in result["error"]
    state_table.put_item.assert_not_called()


def test_init_allows_an_installed_server_to_be_reauthorized_at_the_limit() -> None:
    """Configuring credentials for a server that already exists consumes no slot."""
    existing = [{"ServerId": f"s{n}"} for n in range(index.MAX_SERVERS_PER_ACCOUNT)]
    state_table, servers_table = _init_tables(existing, server_exists=True)

    with mock.patch.object(
        index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)
    ):
        result = index.handler(_init_event(), None)

    assert "authorizationUrl" in result
    state_table.put_item.assert_called_once()


@pytest.mark.parametrize("server_id", ["a/b/c", "server one", "-server"])
def test_init_rejects_an_unacceptable_identifier_before_storing_state(server_id: str) -> None:
    state_table = mock.Mock()

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(serverId=server_id), None)

    assert result["success"] is False
    state_table.put_item.assert_not_called()


def test_init_rejects_a_server_url_that_is_not_an_http_endpoint() -> None:
    state_table = mock.Mock()

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(serverUrl="example.test/mcp"), None)

    assert result["success"] is False
    state_table.put_item.assert_not_called()


def _run_callback(state_row: Dict[str, Any], existing_servers: list) -> tuple:
    state_table = mock.Mock()
    state_table.get_item.return_value = {"Item": dict(state_row)}
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {}
    servers_table.query.return_value = {"Items": existing_servers}

    event = _event("handleOAuthCallback", ADMIN_CLAIMS, code="c", state="state-1", codeVerifier="v")

    with (
        mock.patch.object(index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)),
        mock.patch.object(index.TOKEN_SESSION, "post", return_value=_FakeTokenResponse()),
        mock.patch.object(index, "encrypt_token", return_value="encrypted"),
    ):
        result = index.handler(event, None)

    return result, servers_table, state_table


def test_callback_creates_a_server_row_for_an_accepted_identifier() -> None:
    result, servers_table, state_table = _run_callback(STATE_ROW, [])

    assert result["success"] is True
    servers_table.put_item.assert_called_once()
    item = servers_table.put_item.call_args.kwargs["Item"]
    assert item["ServerId"] == STATE_ROW["ServerId"]
    assert item["PackageType"] == "streamable-http"
    state_table.delete_item.assert_called_once()


def test_callback_honours_the_per_account_server_limit() -> None:
    existing = [{"ServerId": f"s{n}"} for n in range(index.MAX_SERVERS_PER_ACCOUNT)]

    result, servers_table, state_table = _run_callback(STATE_ROW, existing)

    assert result["success"] is False
    assert str(index.MAX_SERVERS_PER_ACCOUNT) in result["error"]
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once()


def test_callback_rejects_an_unacceptable_identifier_before_creating_a_row() -> None:
    result, servers_table, state_table = _run_callback({**STATE_ROW, "ServerId": "a/b/c"}, [])

    assert result["success"] is False
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once()


def test_callback_rejects_a_stored_server_url_that_is_not_an_http_endpoint() -> None:
    result, servers_table, state_table = _run_callback(
        {**STATE_ROW, "ServerUrl": "example.test/mcp"}, []
    )

    assert result["success"] is False
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once()


def test_callback_updating_an_existing_row_leaves_the_count_alone() -> None:
    state_table = mock.Mock()
    state_table.get_item.return_value = {"Item": dict(STATE_ROW)}
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {"Item": {"ServerId": STATE_ROW["ServerId"]}}

    event = _event("handleOAuthCallback", ADMIN_CLAIMS, code="c", state="state-1", codeVerifier="v")

    with (
        mock.patch.object(index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)),
        mock.patch.object(index.TOKEN_SESSION, "post", return_value=_FakeTokenResponse()),
        mock.patch.object(index, "encrypt_token", return_value="encrypted"),
    ):
        result = index.handler(event, None)

    assert result["success"] is True
    servers_table.update_item.assert_called_once()
    servers_table.put_item.assert_not_called()
    servers_table.query.assert_not_called()


# ---------------------------------------------------------------------------
# The token endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token_url",
    [
        "http://example.test/token",
        "ftp://example.test/token",
        "https://user:secret@example.test/token",
        "https://@example.test/token",
        "https://example.test:99999/token",
        "https:///token",
        "example.test/token",
        "https://example.test/" + "a" * 2048,
        7,
    ],
)
def test_init_oauth_flow_refuses_non_https_token_url(token_url: Any) -> None:
    state_table = mock.Mock()

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(tokenUrl=token_url), None)

    assert result == {"success": False, "error": index.TOKEN_URL_HELP}
    state_table.put_item.assert_not_called()


@pytest.mark.parametrize("token_url", [None, ""])
def test_init_oauth_flow_refuses_a_missing_token_url(token_url: Any) -> None:
    state_table = mock.Mock()

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(tokenUrl=token_url), None)

    assert result == {"success": False, "error": "Missing required fields"}
    state_table.put_item.assert_not_called()


NON_PUBLIC_ADDRESSES = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",
    "0.0.0.0",
    "192.0.2.10",
    "224.0.0.1",
    "::1",
    "fd00::1",
    "fe80::1%eth0",
    "::ffff:127.0.0.1",
]


@pytest.mark.parametrize("address", NON_PUBLIC_ADDRESSES)
def test_init_oauth_flow_refuses_token_url_resolving_to_non_public_address(
    resolved: Dict[str, Any], address: str
) -> None:
    state_table = mock.Mock()
    # One non-public address among public ones is enough to refuse.
    resolved["token.example.test"] = {PUBLIC_ADDRESS, address}

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(tokenUrl="https://token.example.test/oauth/token"), None)

    assert result == {"success": False, "error": index.TOKEN_URL_HELP}
    state_table.put_item.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
        set(),
    ],
)
def test_init_oauth_flow_asks_to_try_again_when_the_token_url_host_does_not_resolve(
    resolved: Dict[str, Any], failure: Any
) -> None:
    state_table = mock.Mock()
    resolved["nowhere.example.test"] = failure

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(tokenUrl="https://nowhere.example.test/token"), None)

    assert result == {"success": False, "error": index.TOKEN_URL_UNRESOLVED}
    state_table.put_item.assert_not_called()


def test_init_oauth_flow_refuses_a_token_url_host_that_cannot_be_encoded(
    resolved: Dict[str, Any],
) -> None:
    """A host name the resolver cannot encode is malformed, so the help text answers it."""
    state_table = mock.Mock()
    resolved["bad.example.test"] = UnicodeError("label empty or too long")

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(tokenUrl="https://bad.example.test/token"), None)

    assert result == {"success": False, "error": index.TOKEN_URL_HELP}
    state_table.put_item.assert_not_called()


@pytest.mark.parametrize("address", ["1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_a_public_address_is_public(address: str) -> None:
    assert lma_token_endpoint._is_public(address)


@pytest.mark.parametrize("address", NON_PUBLIC_ADDRESSES)
def test_a_non_public_address_is_not_public(address: str) -> None:
    assert not lma_token_endpoint._is_public(address)


def _callback_with(post: mock.Mock, state_row: Optional[Dict[str, Any]] = None) -> tuple:
    state_table = mock.Mock()
    state_table.get_item.return_value = {"Item": dict(state_row or STATE_ROW)}
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {}
    servers_table.query.return_value = {"Items": []}
    event = _event("handleOAuthCallback", ADMIN_CLAIMS, code="c", state="state-1", codeVerifier="v")
    with (
        mock.patch.object(index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)),
        mock.patch.object(index.TOKEN_SESSION, "post", post),
        mock.patch.object(index, "encrypt_token", return_value="encrypted"),
    ):
        result = index.handler(event, None)
    return result, servers_table, state_table


def test_callback_refuses_a_token_url_that_now_resolves_to_a_non_public_address(
    resolved: Dict[str, Any],
) -> None:
    """The host is resolved again just before the request, which is then not sent."""
    resolved["example.test"] = {"10.0.0.5"}
    post = mock.Mock(return_value=_FakeTokenResponse())

    result, servers_table, state_table = _callback_with(post)

    assert result == {"success": False, "error": index.TOKEN_URL_HELP}
    post.assert_not_called()
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once()


def test_callback_asks_to_try_again_when_the_token_url_host_does_not_resolve(
    resolved: Dict[str, Any],
) -> None:
    resolved["example.test"] = socket.gaierror(socket.EAI_AGAIN, "Temporary failure")
    post = mock.Mock(return_value=_FakeTokenResponse())

    result, servers_table, state_table = _callback_with(post)

    assert result == {"success": False, "error": index.TOKEN_URL_UNRESOLVED}
    post.assert_not_called()
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once_with(Key={"State": "state-1"})


def test_callback_token_request_follows_no_redirect() -> None:
    class Redirect:
        status_code = 302
        text = ""

        @staticmethod
        def json() -> Dict[str, Any]:
            raise ValueError("no JSON")

    post = mock.Mock(return_value=Redirect())

    result, servers_table, state_table = _callback_with(post)

    assert all(call.kwargs.get("allow_redirects") is False for call in post.call_args_list)
    assert result == {
        "success": False,
        "error": "The token endpoint refused the request (HTTP 302)",
    }
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once_with(Key={"State": "state-1"})


class _EchoingRefusal:
    """A refusal whose body repeats the request and carries text of the endpoint's own."""

    def __init__(self, error: str) -> None:
        self.status_code = 400
        self.body = {"error": error, "error_description": "value-to-withhold-0301", "code": "c"}
        self.text = json.dumps(self.body)

    def json(self) -> Dict[str, Any]:
        return self.body


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("invalid_grant", "The token endpoint refused the request (HTTP 400): invalid_grant"),
        ("invalid_request", "The token endpoint refused the request (HTTP 400): invalid_request"),
        ("value-to-withhold-0302", "The token endpoint refused the request (HTTP 400)"),
    ],
)
def test_callback_error_does_not_include_provider_response(error: str, expected: str) -> None:
    result, _, state_table = _callback_with(mock.Mock(return_value=_EchoingRefusal(error)))

    assert result == {"success": False, "error": expected}
    state_table.delete_item.assert_called_once_with(Key={"State": "state-1"})


def test_callback_error_for_an_unreachable_endpoint_is_fixed_text() -> None:
    post = mock.Mock(side_effect=requests.ConnectionError("https://example.test/token 10.0.0.1"))

    result, _, state_table = _callback_with(post)

    assert result == {"success": False, "error": index.TOKEN_REQUEST_UNREACHABLE}
    state_table.delete_item.assert_called_once_with(Key={"State": "state-1"})


@pytest.mark.parametrize("answer", [{"error": "x"}, ["access_token"], {"access_token": 5}])  # nosec B105 - stub values
def test_callback_answer_without_an_access_token_is_refused_in_fixed_text(answer: Any) -> None:
    class Answer:
        status_code = 200
        text = json.dumps(answer)

        @staticmethod
        def json() -> Any:
            return answer

    result, servers_table, state_table = _callback_with(mock.Mock(return_value=Answer()))

    assert result == {"success": False, "error": index.TOKEN_ANSWER_WITHOUT_TOKEN}
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once_with(Key={"State": "state-1"})


def test_an_unexpected_callback_failure_is_reported_in_fixed_text() -> None:
    with mock.patch.object(
        index, "encrypt_token", side_effect=RuntimeError("value-to-withhold-0303")
    ):
        state_table = mock.Mock()
        state_table.get_item.return_value = {"Item": dict(STATE_ROW)}
        event = _event("handleOAuthCallback", ADMIN_CLAIMS, code="c", state="state-1")
        with (
            mock.patch.object(index.dynamodb, "Table", return_value=state_table),
            mock.patch.object(index.TOKEN_SESSION, "post", return_value=_FakeTokenResponse()),
        ):
            result = index.handler(event, None)

    assert result == {"success": False, "error": index.CALLBACK_FAILED_MESSAGE}


def _bytes_a_local_server_receives(post_url_for) -> bytes:
    """Listen on loopback, send a token request to it, and return what arrived."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(2)
    try:
        url = post_url_for(server.getsockname()[1])
        with pytest.raises(requests.RequestException):
            index.TOKEN_SESSION.post(url, data={"grant_type": "x"}, timeout=(2, 2))
        connection, _ = server.accept()
        with connection:
            connection.settimeout(2)
            try:
                return connection.recv(64)
            except (socket.timeout, ConnectionResetError):
                return b""
    finally:
        server.close()


def test_token_request_sends_nothing_to_a_peer_that_is_not_public() -> None:
    """The address the socket connected to is checked before the TLS handshake starts."""
    received = _bytes_a_local_server_receives(lambda port: f"https://127.0.0.1:{port}/token")
    assert received == b""


def test_token_request_starts_tls_with_a_public_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: with the peer taken as public, the client starts the TLS handshake."""
    monkeypatch.setattr(lma_token_endpoint, "_is_public", lambda _address: True)
    received = _bytes_a_local_server_receives(lambda port: f"https://127.0.0.1:{port}/token")
    assert received[:1] == b"\x16", "a TLS handshake record"


def test_token_requests_take_no_proxy_from_the_environment() -> None:
    assert index.TOKEN_SESSION.trust_env is False


# ---------------------------------------------------------------------------
# Who connected each server (lma_admin_audit)
# ---------------------------------------------------------------------------

NAMED_ADMIN = {"cognito:groups": ["Admin"], "cognito:username": "u-1", "email": "ops@example.com"}
OTHER_ADMIN = {"cognito:groups": ["Admin"], "cognito:username": "u-2", "email": "lead@example.com"}

#: Values given to, or produced by, a sign-in that nothing recorded may hold.
WITHHELD = {
    "code": "value-to-withhold-0201",
    "state": "value-to-withhold-0202",
    "codeVerifier": "value-to-withhold-0203",
    "clientId": "value-to-withhold-0204",
    "codeChallenge": "value-to-withhold-0205",
    "access_token": "value-to-withhold-0206",  # nosec B105 - a canary string
    "refresh_token": "value-to-withhold-0207",  # nosec B105 - a canary string
    "authorizationUrl": "https://authorize.example.test/value-to-withhold-0208",
    "tokenUrl": "https://token.example.test/value-to-withhold-0209",
    "serverUrl": "https://server.example.test/mcp?key=value-to-withhold-0210",
}


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list:
    prefix = "admin action: "
    return [
        json.loads(r.getMessage()[len(prefix) :])
        for r in caplog.records
        if r.getMessage().startswith(prefix)
    ]


class _WithheldTokenResponse:
    status_code = 200
    text = ""

    @staticmethod
    def json() -> Dict[str, Any]:
        return {
            "access_token": WITHHELD["access_token"],
            "refresh_token": WITHHELD["refresh_token"],
            "expires_in": 3600,
        }


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    monkeypatch.setattr(index, "EVENT_SOURCING_TABLE", "events")
    caplog.set_level("INFO")
    return caplog


def _sign_in(
    server_id: str,
    *,
    starter: Dict[str, Any],
    finisher: Dict[str, Any],
    existing: Optional[Dict[str, Any]] = None,
    server_name: Optional[str] = "Example Server",
) -> tuple:
    """Run initOAuthFlow as ``starter`` and handleOAuthCallback as ``finisher``.

    The state row initOAuthFlow writes is the one the callback reads back, so
    what the callback records of who started the sign-in is what the init wrote.
    """
    stored_state: Dict[str, Any] = {}
    state_table = mock.Mock()
    state_table.put_item.side_effect = lambda Item: stored_state.update(Item)
    state_table.get_item.side_effect = lambda Key: {"Item": dict(stored_state)}
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {"Item": dict(existing)} if existing else {}
    servers_table.query.return_value = {"Items": []}

    init_fields = {
        "serverId": server_id,
        "provider": "example",
        "clientId": WITHHELD["clientId"],
        "authorizationUrl": WITHHELD["authorizationUrl"],
        "tokenUrl": WITHHELD["tokenUrl"],
        "codeChallenge": WITHHELD["codeChallenge"],
        "serverUrl": WITHHELD["serverUrl"],
    }
    if server_name:
        init_fields["serverName"] = server_name
    with (
        mock.patch.object(index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)),
        mock.patch.object(index.TOKEN_SESSION, "post", return_value=_WithheldTokenResponse()),
        mock.patch.object(index, "encrypt_token", side_effect=lambda token: f"enc({token})"),
    ):
        started = index.handler(_event("initOAuthFlow", starter, **init_fields), None)
        assert "authorizationUrl" in started
        result = index.handler(
            _event(
                "handleOAuthCallback",
                finisher,
                code=WITHHELD["code"],
                state=WITHHELD["state"],
                codeVerifier=WITHHELD["codeVerifier"],
            ),
            None,
        )
    return result, stored_state, servers_table


def test_init_keeps_who_started_the_sign_in_on_the_state_row(audited) -> None:
    _, stored_state, _ = _sign_in("example-server", starter=NAMED_ADMIN, finisher=NAMED_ADMIN)
    assert stored_state["InitiatedBy"] == "ops@example.com"


def test_starting_a_sign_in_records_no_audit_entry(audited, audit_table) -> None:
    """Only a completed sign-in changes a server, so only the callback records one."""
    state_table, servers_table = _init_tables([])
    with mock.patch.object(
        index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)
    ):
        index.handler(
            _event(
                "initOAuthFlow",
                NAMED_ADMIN,
                **{
                    "serverId": "example-server",
                    "clientId": "c",
                    "authorizationUrl": "https://example.test/authorize",
                    "tokenUrl": "https://example.test/token",
                },
            ),
            None,
        )
    assert _audit_lines(audited) == []
    assert audit_table.items == []


def test_a_sign_in_that_creates_the_server_names_the_admin_and_keeps_an_entry(
    audited, audit_table
) -> None:
    result, _, servers_table = _sign_in("example-server", starter=NAMED_ADMIN, finisher=NAMED_ADMIN)

    assert result == {"success": True, "serverId": "example-server"}
    item = servers_table.put_item.call_args.kwargs["Item"]
    assert item["InstalledBy"] == item["UpdatedBy"] == "ops@example.com"
    (line,) = _audit_lines(audited)
    assert (line["Action"], line["Actor"], line["Target"]) == (
        "mcp_server.oauth_sign_in",
        "ops@example.com",
        "example-server",
    )
    assert line["Details"] == {
        "AuthType": "oauth2",
        "Created": True,
        "Name": "Example Server",
        "StartedBy": "ops@example.com",
    }
    (put,) = audit_table.items
    assert put["TableName"] == "events"
    assert put["Item"]["PK"]["S"].startswith("admaudit#")
    assert put["Item"]["Action"] == {"S": "mcp_server.oauth_sign_in"}
    assert put["Item"]["Actor"] == {"S": "ops@example.com"}
    assert "ExpiresAfter" in put["Item"]


def test_a_sign_in_for_an_installed_server_records_who_completed_and_who_started_it(
    audited, audit_table
) -> None:
    result, _, servers_table = _sign_in(
        "example-server",
        starter=NAMED_ADMIN,
        finisher=OTHER_ADMIN,
        existing={"ServerId": "example-server", "Name": "Installed Example"},
    )

    assert result["success"] is True
    values = servers_table.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert values[":updatedBy"] == "lead@example.com"
    assert (
        "UpdatedBy = :updatedBy" in servers_table.update_item.call_args.kwargs["UpdateExpression"]
    )
    (line,) = _audit_lines(audited)
    assert line["Actor"] == "lead@example.com"
    assert line["Details"] == {
        "AuthType": "oauth2",
        "Created": False,
        "Name": "Installed Example",
        "StartedBy": "ops@example.com",
    }
    assert len(audit_table.items) == 1


def test_the_recorded_actor_comes_from_the_verified_identity_not_the_request(audited) -> None:
    """An argument naming someone else changes nothing that is recorded."""
    state_table = mock.Mock()
    state_table.get_item.return_value = {"Item": {**STATE_ROW, "InitiatedBy": "ops@example.com"}}
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {}
    servers_table.query.return_value = {"Items": []}
    event = _event(
        "handleOAuthCallback",
        NAMED_ADMIN,
        code="c",
        state="state-1",
        actor="someone-else@example.com",
        InitiatedBy="someone-else@example.com",
    )
    with (
        mock.patch.object(index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)),
        mock.patch.object(index.TOKEN_SESSION, "post", return_value=_FakeTokenResponse()),
        mock.patch.object(index, "encrypt_token", return_value="encrypted"),
    ):
        index.handler(event, None)
    (line,) = _audit_lines(audited)
    assert line["Actor"] == "ops@example.com"
    assert line["Details"]["StartedBy"] == "ops@example.com"


@pytest.mark.parametrize("existing", [None, {"ServerId": "x", "Name": "Installed Example"}])
def test_nothing_recorded_holds_a_credential_the_state_or_a_url(
    audited, audit_table, existing
) -> None:
    _sign_in("example-server", starter=NAMED_ADMIN, finisher=OTHER_ADMIN, existing=existing)

    recorded = json.dumps(_audit_lines(audited)) + json.dumps(audit_table.items)
    assert _audit_lines(audited) and audit_table.items
    for value in WITHHELD.values():
        assert value not in recorded
    assert "http://" not in recorded and "https://" not in recorded


def test_a_server_whose_identifier_is_its_endpoint_is_recorded_by_digest(
    audited, audit_table
) -> None:
    """The UI falls back to the endpoint URL as the server's id; no URL is recorded."""
    endpoint = "https://server.example.test/mcp?key=value-to-withhold-0211"
    result, _, servers_table = _sign_in(
        endpoint, starter=NAMED_ADMIN, finisher=NAMED_ADMIN, server_name=None
    )

    assert result["success"] is True
    assert servers_table.put_item.call_args.kwargs["Item"]["ServerId"] == endpoint
    (line,) = _audit_lines(audited)
    digest = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:16]
    assert line["Target"] == f"endpoint-sha256:{digest}"
    # With no name given, the row is named by its id, and so is the entry.
    assert line["Details"]["Name"] == f"endpoint-sha256:{digest}"
    recorded = json.dumps(line) + json.dumps(audit_table.items)
    assert "value-to-withhold-0211" not in recorded
    assert "https://" not in recorded


def test_a_created_server_without_a_name_is_recorded_under_its_id(audited) -> None:
    """The entry names the server as its new row does."""
    _sign_in("example-server", starter=NAMED_ADMIN, finisher=NAMED_ADMIN, server_name=None)
    (line,) = _audit_lines(audited)
    assert line["Details"]["Name"] == "example-server"


def test_a_server_name_holding_an_endpoint_is_recorded_by_digest(audited) -> None:
    _sign_in(
        "example-server",
        starter=NAMED_ADMIN,
        finisher=NAMED_ADMIN,
        existing={"ServerId": "example-server", "Name": "https://server.example.test/mcp"},
    )
    (line,) = _audit_lines(audited)
    assert line["Details"]["Name"].startswith("endpoint-sha256:")


def test_a_refused_sign_in_records_nothing(audited, audit_table) -> None:
    existing = [{"ServerId": f"s{n}"} for n in range(index.MAX_SERVERS_PER_ACCOUNT)]
    result, _, _ = _run_callback(STATE_ROW, existing)
    assert result["success"] is False
    assert _audit_lines(audited) == []
    assert audit_table.items == []


def test_a_sign_in_whose_audit_entry_cannot_be_written_still_succeeds(
    audited, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Failing:
        def put_item(self, **kwargs: Any) -> dict:
            raise RuntimeError("unavailable")

    monkeypatch.setattr(index.lma_admin_audit, "default_client", lambda: _Failing())
    result, _, _ = _sign_in("example-server", starter=NAMED_ADMIN, finisher=NAMED_ADMIN)
    assert result["success"] is True
    assert len(_audit_lines(audited)) == 1


# ---------------------------------------------------------------------------
# What the log lines hold
# ---------------------------------------------------------------------------
#
# The function has two paths, the start of a sign-in and its callback. It has
# no token refresh path to cover.

#: A server whose identifier is its own endpoint, as the UI falls back to.
ENDPOINT_ID = "https://server.example.test/mcp?key=value-to-withhold-0212"


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    """Everything the function logged, formatted as a handler would write it."""
    return caplog.text + "\n".join(r.getMessage() for r in caplog.records)


def _assert_withheld(logged: str, *extra: str) -> None:
    assert logged, "nothing was logged"
    for value in (*WITHHELD.values(), *extra):
        assert value not in logged
    assert "http://" not in logged and "https://" not in logged


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("DEBUG")
    return caplog


@pytest.mark.parametrize("server_id", ["example-server", ENDPOINT_ID])
@pytest.mark.parametrize("existing", [None, {"ServerId": "x", "Name": "Installed Example"}])
def test_log_lines_of_a_completed_sign_in_omit_urls_and_credentials(
    logs, server_id: str, existing: Optional[Dict[str, Any]]
) -> None:
    result, _, _ = _sign_in(server_id, starter=NAMED_ADMIN, finisher=NAMED_ADMIN, existing=existing)

    assert result["success"] is True
    logged = _logged(logs)
    _assert_withheld(logged, ENDPOINT_ID)
    # The server stays identifiable: by name, or by the audit entries' digest.
    assert f"OAuth flow completed for server {index.lma_admin_audit.reference(server_id)}" in logged


def test_the_start_log_line_names_the_request_shape_not_its_values(logs) -> None:
    state_table, servers_table = _init_tables([])
    fields = {
        "serverId": ENDPOINT_ID,
        "serverName": "Example Server",
        "provider": "example",
        "clientId": WITHHELD["clientId"],
        "authorizationUrl": WITHHELD["authorizationUrl"],
        "tokenUrl": WITHHELD["tokenUrl"],
        "codeChallenge": WITHHELD["codeChallenge"],
        "serverUrl": WITHHELD["serverUrl"],
        "scopes": ["read", "write"],
    }
    with mock.patch.object(
        index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)
    ):
        result = index.handler(_event("initOAuthFlow", ADMIN_CLAIMS, **fields), None)

    assert "authorizationUrl" in result
    logged = _logged(logs)
    _assert_withheld(logged, ENDPOINT_ID, result["state"])
    digest = index.lma_admin_audit.reference(ENDPOINT_ID)
    assert (
        f"server={digest} name=Example Server provider=example scopes=2 pkce=True serverUrl=True"
        in logged
    )


def test_a_rejected_start_logs_the_error_class_not_the_value(logs) -> None:
    # Neither a registry name nor a well-formed endpoint, so the rejection's
    # message, which goes back to the caller, quotes it.
    server_id = "https://server.example.test/a b?key=value-to-withhold-0213"
    with mock.patch.object(index.dynamodb, "Table", return_value=mock.Mock()):
        result = index.handler(_init_event(serverId=server_id), None)

    assert result["success"] is False
    assert server_id in result["error"]
    logged = _logged(logs)
    _assert_withheld(logged, server_id, "value-to-withhold-0213")
    assert "Rejected OAuth flow request (ValidationError)" in logged


def test_a_start_that_fails_logs_the_error_class_and_where_not_the_message(logs) -> None:
    state_table, servers_table = _init_tables([])
    state_table.put_item.side_effect = RuntimeError(WITHHELD["authorizationUrl"])
    with mock.patch.object(
        index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)
    ):
        result = index.handler(
            _init_event(
                clientId=WITHHELD["clientId"],
                authorizationUrl=WITHHELD["authorizationUrl"],
                tokenUrl=WITHHELD["tokenUrl"],
                codeChallenge=WITHHELD["codeChallenge"],
            ),
            None,
        )

    assert result["success"] is False
    logged = _logged(logs)
    _assert_withheld(logged)
    assert "Error initializing OAuth flow (RuntimeError)" in logged
    assert "init_oauth_flow" in logged


class _RefusedTokenResponse:
    """A token endpoint's refusal, whose body echoes the request."""

    status_code = 400
    text = json.dumps(
        {
            "error": "invalid_request",
            "client_id": WITHHELD["clientId"],
            "code": WITHHELD["code"],
            "token_url": WITHHELD["tokenUrl"],
        }
    )


def _callback(post: Dict[str, Any], encrypt: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    state_table = mock.Mock()
    state_table.get_item.return_value = {
        "Item": {
            **STATE_ROW,
            "ServerId": ENDPOINT_ID,
            "ClientId": WITHHELD["clientId"],
            "TokenUrl": WITHHELD["tokenUrl"],
            "CodeChallenge": WITHHELD["codeChallenge"],
            "ServerUrl": WITHHELD["serverUrl"],
        }
    }
    servers_table = mock.Mock()
    servers_table.get_item.return_value = {}
    servers_table.query.return_value = {"Items": []}
    event = _event(
        "handleOAuthCallback",
        ADMIN_CLAIMS,
        code=WITHHELD["code"],
        state=WITHHELD["state"],
        codeVerifier=WITHHELD["codeVerifier"],
    )
    with (
        mock.patch.object(index.dynamodb, "Table", side_effect=_tables(state_table, servers_table)),
        mock.patch.object(index.TOKEN_SESSION, "post", **post),
        mock.patch.object(index, "encrypt_token", **(encrypt or {"return_value": "encrypted"})),
    ):
        return index.handler(event, None)


@pytest.mark.parametrize(
    ("post", "encrypt", "expected"),
    [
        # Refused with PKCE, then refused again without it.
        ({"return_value": _RefusedTokenResponse()}, None, "Token exchange failed with HTTP 400"),
        # The endpoint cannot be reached; the error's message names it.
        (
            {"side_effect": requests.ConnectionError(WITHHELD["tokenUrl"])},
            None,
            "Token request failed (ConnectionError)",
        ),
        # A failure after the exchange, whose message holds a token.
        (
            {"return_value": _WithheldTokenResponse()},
            {"side_effect": RuntimeError(WITHHELD["access_token"])},
            "Error handling OAuth callback (RuntimeError)",
        ),
    ],
    ids=["token-refused", "token-unreachable", "after-exchange"],
)
def test_log_lines_of_a_failed_callback_omit_urls_and_credentials(
    logs, post: Dict[str, Any], encrypt: Optional[Dict[str, Any]], expected: str
) -> None:
    result = _callback(post, encrypt)

    assert result["success"] is False
    logged = _logged(logs)
    _assert_withheld(logged, ENDPOINT_ID)
    assert expected in logged


def test_a_failed_encryption_logs_the_error_class_not_the_message(logs) -> None:
    failure = RuntimeError(WITHHELD["access_token"])
    with mock.patch.object(index.kms, "encrypt", side_effect=failure):
        with pytest.raises(RuntimeError):
            index.encrypt_token(WITHHELD["access_token"])
    logged = _logged(logs)
    _assert_withheld(logged)
    assert "Token encryption failed (RuntimeError)" in logged


# --- log check: kept identical in oauth_manager/test_oauth_manager.py and
# mcp_server_manager/test_mcp_server_manager.py (a test compares the two) ---
#
# Every log call in each function passes only: text; a count or a presence
# (len, bool); an exception through _error_class or _frames; a request through
# _request_summary; one of the names, keys or attributes below; or an
# identifier through _ref, where the identifier is one of REF_IDENTIFIERS (as a
# variable, attribute, key or .get() key). Anything else, an f-string, or a
# traceback with its message fails test_every_log_call_passes_only_reviewed_values.
# Add to these lists only a value that holds no endpoint URL, credential, auth
# config, token, authorization code, PKCE value, state, client id or secret, or
# provider response body.
LOG_SAFE_CALLS = frozenset({"_error_class", "_frames", "_request_summary", "len", "bool"})
LOG_SAFE_NAMES = frozenset(
    {"ADMIN_GROUP", "ACCOUNT_ID", "account_id", "MAX_SERVERS_PER_ACCOUNT", "build_id"}
)
#: caller["username"] and caller["groups"], in _require_admin.
LOG_SAFE_KEYS = frozenset({"username", "groups"})
#: token_response.status_code, in the OAuth callback.
LOG_SAFE_ATTRIBUTES = frozenset({"status_code"})
#: What _ref may be given: a server's id or name, a provider name, a version, a field name.
REF_IDENTIFIERS = frozenset(
    {
        "server_id",
        "serverId",
        "ServerId",
        "serverName",
        "name",
        "Name",
        "provider",
        "new_version",
        "field_name",
    }
)
LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "critical", "log"})


def _is_identifier(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in REF_IDENTIFIERS
    if isinstance(node, ast.Attribute):
        return node.attr in REF_IDENTIFIERS
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in REF_IDENTIFIERS
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return (
            node.func.attr == "get"
            and bool(node.args)
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in REF_IDENTIFIERS
        )
    return False


def _log_safe(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return node.id in LOG_SAFE_NAMES
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            return False
        if node.func.id == "_ref":
            return len(node.args) == 1 and _is_identifier(node.args[0])
        return node.func.id in LOG_SAFE_CALLS
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in LOG_SAFE_KEYS
    if isinstance(node, ast.Attribute):
        return node.attr in LOG_SAFE_ATTRIBUTES
    if isinstance(node, ast.DictComp):
        # {_ref(r["Name"]): r["Action"] for r in results}: a reference and an outcome.
        return (
            isinstance(node.key, ast.Call)
            and _log_safe(node.key)
            and isinstance(node.value, ast.Subscript)
            and isinstance(node.value.slice, ast.Constant)
            and node.value.slice.value == "Action"
        )
    return False


def unreviewed_log_calls(source: str) -> list:
    """Each log call in ``source`` that passes a value outside the reviewed set."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"logger", "LOGGER", "logging"}
        ):
            continue
        method = node.func.attr
        if method == "exception":
            found.append((node.lineno, "exception() logs the message"))
            continue
        if method not in LOG_METHODS:
            continue
        if any(kw.arg in {"exc_info", "stack_info", "extra"} for kw in node.keywords):
            found.append((node.lineno, "exc_info, stack_info or extra"))
        for arg in node.args:
            if not _log_safe(arg):
                found.append((node.lineno, ast.unparse(arg)))
    return found


# --- end of log check ---


def test_every_log_call_passes_only_reviewed_values() -> None:
    source = Path(index.__file__).read_text(encoding="utf-8")
    assert unreviewed_log_calls(source) == []


@pytest.mark.parametrize(
    "line",
    [
        'logger.info("Init OAuth flow request: %s", input_data)',
        'logger.info("Token endpoint %s", token_url)',
        'logger.error(f"Token exchange failed: {error_msg}")',
        'logger.error("Token exchange failed: %s", token_response.text)',
        'logger.warning("Rejected: %s", exc)',
        'logger.info("Server %s", state_data["TokenUrl"])',
        'logger.info("Server %s", str(server_id))',
        'logger.exception("Error handling OAuth callback")',
        'logger.error("Error", exc_info=True)',
        'logger.info("Request", extra={"input": input_data})',
        'logger.info("Token endpoint %s", _ref(token_url))',
        'logger.info("Client %s", _ref(input_data.get("clientId")))',
        'logger.info("State %s", _ref(state_data["State"]))',
    ],
)
def test_the_log_check_catches_a_log_call_that_passes_an_unreviewed_value(line: str) -> None:
    assert unreviewed_log_calls(line)


def test_the_log_check_matches_the_mcp_server_manager_copy() -> None:
    """Each function directory is tested on its own, so the check is in both test files."""
    sibling = SIBLING.parent / "test_mcp_server_manager.py"
    if not sibling.is_file():
        pytest.skip(f"{sibling} not found")

    def log_check(text: str) -> str:
        start = text.index("# --- log check:")
        return text[start : text.index("# --- end of log check ---", start)]

    own = Path(__file__).read_text(encoding="utf-8")
    assert log_check(own) == log_check(sibling.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Server endpoint destinations (lma_token_endpoint.validate_server_url_destination)
# ---------------------------------------------------------------------------

INTERNAL_SERVER_URL = "https://mcp.internal.example.test/mcp"


@pytest.mark.parametrize("address", ["127.0.0.1", "::1", "169.254.169.254", "fd00:ec2::254"])
def test_rejects_server_url_on_loopback_or_link_local_address(resolved, address) -> None:
    resolved["mcp.internal.example.test"] = {address}
    with pytest.raises(index.ValidationError) as refused:
        index.validate_server_url(INTERNAL_SERVER_URL)
    assert str(refused.value) == lma_token_endpoint.SERVER_URL_DESTINATION_HELP


@pytest.mark.parametrize("answer", [{"10.0.0.5"}, OSError("no such host")])
def test_accepts_server_url_on_private_or_unresolved_host(resolved, answer) -> None:
    resolved["mcp.internal.example.test"] = answer
    assert index.validate_server_url(INTERNAL_SERVER_URL) == INTERNAL_SERVER_URL


def test_init_rejects_a_server_url_resolving_to_link_local_address(resolved) -> None:
    resolved["mcp.internal.example.test"] = {"169.254.169.254"}
    state_table = mock.Mock()

    with mock.patch.object(index.dynamodb, "Table", return_value=state_table):
        result = index.handler(_init_event(serverUrl=INTERNAL_SERVER_URL), None)

    assert result == {"success": False, "error": lma_token_endpoint.SERVER_URL_DESTINATION_HELP}
    state_table.put_item.assert_not_called()


def test_callback_creates_no_row_for_a_server_url_resolving_to_loopback_address(resolved) -> None:
    resolved["mcp.internal.example.test"] = {"127.0.0.1"}
    result, servers_table, state_table = _run_callback(
        {**STATE_ROW, "ServerUrl": INTERNAL_SERVER_URL}, []
    )

    assert result["success"] is False
    servers_table.put_item.assert_not_called()
    state_table.delete_item.assert_called_once()
