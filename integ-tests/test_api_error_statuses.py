# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The REST API answers a request it cannot serve as asked with a 4xx status, against a live stack.

docs/api-and-realtime.md (Errors) says invalid arguments are answered with 400,
a field the caller may not use or a meeting they may not read with 403, and
something that does not exist with 404; 5xx answers are retried by clients.
Each test sends one such request as a temporary Admin, who may call every
field, and checks the status and that the body has the documented error shape.

Default run (no meeting needed, under a minute, self-cleaning). One temporary
Admin is created with a permanent password and no invitation message, signs in
with SRP as the web UI does, and is deleted in teardown.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import lma_api_http
import role_access_probe as rbac

UNKNOWN = "integ-unknown-id"
#: A nextToken in the API's format (``<body>.<signature>``) that it did not issue.
FOREIGN_TOKEN = "eyJQSyI6eyJTIjoieCJ9fQ.bm90LWEtc2lnbmF0dXJl"


@pytest.fixture(scope="module")
def admin(stack_name, region):
    deployment = rbac.Deployment.find(stack_name, region)
    if not deployment.api_base_url:
        pytest.skip("the stack has no REST API (ApiBaseUrl)")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    users = rbac.create_role_users(deployment, stamp, (("statuses", "Admin"),))
    try:
        rbac.sign_in(deployment, users[0])
        yield deployment, users[0]
    finally:
        rbac.delete_role_users(deployment, users)


def _call(admin, field: str, arguments: dict) -> tuple[int, dict]:
    deployment, user = admin
    status, _, raw = lma_api_http.http(
        "POST",
        f"{deployment.api_base_url}/op/{field}",
        {"Authorization": user.tokens["id"], "Content-Type": "application/json"},
        json.dumps({"arguments": arguments}).encode(),
    )
    try:
        body = json.loads(raw or b"null")
    except json.JSONDecodeError:
        body = None
    return status, body if isinstance(body, dict) else {}


@pytest.mark.parametrize(
    "field, arguments, expected",
    [
        ("getAsrConfig", {"AsrConfigId": UNKNOWN}, 400),
        ("getChatButtonConfig", {"ChatButtonConfigId": UNKNOWN}, 400),
        ("getTranscriptSegments", {"callId": UNKNOWN, "nextToken": FOREIGN_TOKEN}, 400),
        (
            "listCallsDateRange",
            {
                "startDateTime": "2026-01-01T00:00:00.000Z",
                "endDateTime": "2026-01-02T00:00:00.000Z",
                "nextToken": FOREIGN_TOKEN,
            },
            400,
        ),
        ("getMeetingArchive", {"CallId": UNKNOWN, "ArchiveId": "../other"}, 400),
        ("getConfigurationRevision", {"Profile": UNKNOWN, "Revision": 1}, 404),
        ("meetingGuidanceStatus", {"CallId": UNKNOWN}, 403),
        ("searchAccounts", {"text": 'abc"def'}, 400),
        ("getConfiguration", {"Profile": "not a profile name!"}, 400),
        ("reopenMeeting", {"input": {"CallId": UNKNOWN}}, 404),
        ("createVncEdgeToken", {"vpId": UNKNOWN}, 404),
        ("endVirtualParticipant", {"input": {"id": UNKNOWN, "endReason": "integ test"}}, 404),
        ("getCall", {"CallId": "x" * 1000}, 400),
        ("getMeetingWhiteboard", {"CallId": "x" * 1000, "WhiteboardId": "w"}, 400),
        ("setUserAccountNames", {"input": {"username": "not a username %1!s", "displayName": "N"}}, 400),
        # The meeting is checked before the profile name.
        ("updateCallSummaryProfile", {"input": {"CallId": UNKNOWN, "SummaryProfile": "not-a-profile"}}, 403),
    ],
)
def test_a_request_the_api_cannot_serve_as_asked_is_answered_with_a_client_error(
    admin, field, arguments, expected
) -> None:
    status, body = _call(admin, field, arguments)
    errors = body.get("errors") or []
    assert status == expected, (field, status, errors[:1])
    assert errors and isinstance(errors[0].get("message"), str), (field, body)


def test_mcp_api_key_requests_it_cannot_serve_are_client_errors(admin) -> None:
    deployment, _ = admin
    if not deployment.outputs.get("MCPServerApiKeyEndpoint"):
        pytest.skip("the stack has no MCP server")
    status, _ = _call(admin, "generateMCPApiKey", {"scope": "not-a-scope"})
    assert status == 400
    status, _ = _call(admin, "revokeMCPApiKey", {"keyPrefix": "lma_notakey0"})
    assert status == 404
    status, body = _call(admin, "generateMCPApiKey", {"scope": "read"})
    assert status == 200, body
    try:
        status, _ = _call(admin, "generateMCPApiKey", {"scope": "read"})
        assert status == 409
    finally:
        _call(admin, "revokeMCPApiKey", {"keyPrefix": body.get("keyPrefix")})
