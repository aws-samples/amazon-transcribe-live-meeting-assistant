# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The caller of a tool call through the BedrockAgentCore Gateway (the OAuth endpoint).

The caller is taken only from the access token in the gateway's propagated headers
(the Lambda client context), verified against the user pool's signing keys, and
from the user pool's record of that user: never from the event, which is the tool's
arguments. Tokens are signed here with a key generated for the test, and the user
pool is a fake that answers as Cognito would.
"""

import importlib.util
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import jwt
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric import rsa

os.environ["LOG_LEVEL"] = "WARNING"
os.environ.setdefault("LMA_API_URL", "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod")
os.environ.setdefault("LMA_WEB_APP_URL", "https://test-lma.example.com")

TOOL_MODULES = [
    "tools",
    "tools.search_meetings",
    "tools.get_transcript",
    "tools.get_summary",
    "tools.list_meetings",
    "tools.schedule_meeting",
    "tools.start_meeting_now",
]


def _load_index():
    """This directory's index.py under a name of its own, with its tools mocked.

    The mocks are removed again afterwards, so test_jsonrpc.py, collected in the
    same run, installs and patches its own (as test_roles.py does).
    """
    saved = {name: sys.modules.get(name) for name in TOOL_MODULES}
    for name in TOOL_MODULES:
        sys.modules[name] = MagicMock()
    try:
        spec = importlib.util.spec_from_file_location(
            "mcp_analytics_index_gateway", Path(__file__).resolve().parent / "index.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


import gateway_identity  # noqa: E402

index = _load_index()

REGION = "us-east-1"
POOL_ID = "us-east-1_TestPool"
CLIENT_ID = "mcp-external-app-client"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}"
ENVIRONMENT = {
    "AWS_REGION": REGION,
    "USER_POOL_ID": POOL_ID,
    "MCP_SERVER_CLIENT_ID": CLIENT_ID,
}

SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

OWNER = {"username": "owner@example.com", "sub": "sub-owner"}
OTHER = {"username": "other@example.com", "sub": "sub-other"}


def access_token(user=None, key=SIGNING_KEY, **overrides):
    """A user pool access token for `user`, as Cognito issues one to the MCP client."""
    user = user or OWNER
    now = int(time.time())
    claims = {
        "sub": user["sub"],
        "username": user["username"],
        "client_id": CLIENT_ID,
        "token_use": "access",  # nosec B105 - a JWT claim value
        "iss": ISSUER,
        "iat": now,
        "exp": now + 3600,
        "scope": "openid email profile",
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})


class FakeSigningKeys:
    """The user pool's published signing keys: the test's key only."""

    def get_signing_key_from_jwt(self, _token):
        return MagicMock(key=SIGNING_KEY.public_key())


class FakeUserPool:
    """admin_get_user and admin_list_groups_for_user, as Cognito answers them."""

    def __init__(self, users):
        # username -> {"sub": ..., "groups": [...], "enabled": bool}
        self.users = users
        self.calls = []

    def _user(self, username, operation):
        self.calls.append((operation, username))
        if username not in self.users:
            raise ClientError(
                {"Error": {"Code": "UserNotFoundException", "Message": "User does not exist."}},
                operation,
            )
        return self.users[username]

    def admin_get_user(self, UserPoolId, Username):  # noqa: N803
        assert UserPoolId == POOL_ID
        user = self._user(Username, "AdminGetUser")
        return {
            "Username": Username,
            "Enabled": user.get("enabled", True),
            "UserAttributes": [{"Name": "sub", "Value": user["sub"]}],
        }

    def admin_list_groups_for_user(self, UserPoolId, Username, Limit, NextToken=None):  # noqa: N803
        """One group per page when the user has page_size 1, as a paged answer would come."""
        assert UserPoolId == POOL_ID
        user = self._user(Username, "AdminListGroupsForUser")
        groups = user.get("groups", [])
        size = user.get("page_size") or max(len(groups), 1)
        start = int(NextToken or 0)
        page = {"Groups": [{"GroupName": g} for g in groups[start : start + size]]}
        if start + size < len(groups):
            page["NextToken"] = str(start + size)
        return page


def target_context(tool, token=None, encoding="nested", headers=None):
    """The Lambda context the gateway invokes its target with."""
    custom = {
        "bedrockAgentCoreToolName": f"LMAAnalyticsTarget___{tool}",
        "bedrockAgentCoreGatewayId": "gw-1",
        "bedrockAgentCoreTargetId": "target-1",
    }
    propagated = dict(headers or {})
    if token is not None:
        propagated["Authorization"] = f"Bearer {token}"
    if propagated:
        custom["bedrockAgentCorePropagatedHeaders"] = (
            json.dumps(propagated) if encoding == "string" else propagated
        )
    context = MagicMock()
    context.client_context.custom = custom
    return context


class GatewayTestCase(unittest.TestCase):
    """Each test runs with the test's signing keys, a fake user pool and mocked tools."""

    def setUp(self):
        self.pool = FakeUserPool({})
        self.reset_pool()
        self.handlers = {name: MagicMock(return_value={"ok": True}) for name in index.TOOL_HANDLERS}
        for patcher in (
            patch.dict(os.environ, ENVIRONMENT),
            patch.object(gateway_identity, "_jwks_client", FakeSigningKeys()),
            patch.object(gateway_identity, "_cognito", self.pool),
            patch.dict(index.TOOL_HANDLERS, self.handlers),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def reset_pool(self):
        """The owner and the other user, each a User (no groups)."""
        self.pool.users.clear()
        self.pool.users[OWNER["username"]] = {"sub": OWNER["sub"], "groups": []}
        self.pool.users[OTHER["username"]] = {"sub": OTHER["sub"], "groups": []}

    def call(self, arguments, context, tool="list_meetings"):
        result = index.lambda_handler(dict(arguments), context)
        return result, self.handlers[tool]

    def served_caller(self, result, handler):
        self.assertEqual(result["statusCode"], 200, result["body"])
        handler.assert_called_once()
        return handler.call_args.args[0]

    def assert_refused(self, result, status=403, message=None):
        self.assertEqual(result["statusCode"], status, result["body"])
        if message is not None:
            self.assertEqual(json.loads(result["body"])["error"]["message"], message)
        for handler in self.handlers.values():
            handler.assert_not_called()


class TestTheCallerComesFromTheGatewayChannelOnly(GatewayTestCase):
    def test_a_gateway_call_runs_for_the_user_its_propagated_token_names(self):
        result, handler = self.call({"limit": 5}, target_context("list_meetings", access_token()))

        caller = self.served_caller(result, handler)
        self.assertEqual(caller.user_id, OWNER["username"])
        self.assertFalse(caller.is_admin)
        self.assertEqual(caller.scope, index.GATEWAY_SCOPE)
        self.assertEqual(handler.call_args.args[1], {"limit": 5})

    def test_propagated_headers_in_the_json_string_encoding_are_read(self):
        context = target_context("list_meetings", access_token(), encoding="string")
        caller = self.served_caller(*self.call({"limit": 5}, context))
        self.assertEqual(caller.user_id, OWNER["username"])

    def test_tool_arguments_cannot_change_the_gateway_caller(self):
        """Identity written into the arguments, in any shape, leaves the caller the token's user."""
        admin_claims = {
            "sub": OTHER["sub"],
            "username": OTHER["username"],
            "cognito:username": OTHER["username"],
            "cognito:groups": ["Admin"],
        }
        written = (
            {"requestContext": {"authorizer": {"claims": admin_claims}}},
            {"requestContext": {"authorizer": {"userId": OTHER["username"], "isAdmin": "true"}}},
            {"username": OTHER["username"], "sub": OTHER["sub"], "isAdmin": True},
            {"bedrockAgentCorePropagatedHeaders": {"Authorization": "Bearer x"}},
            {"interceptorInputVersion": "1.0", "mcp": {"gatewayRequest": {"headers": {}}}},
        )
        for extra in written:
            with self.subTest(extra=sorted(extra)):
                self.handlers["list_meetings"].reset_mock()
                result, handler = self.call(
                    {"limit": 5, **extra}, target_context("list_meetings", access_token())
                )
                caller = self.served_caller(result, handler)
                self.assertEqual(caller.user_id, OWNER["username"])
                self.assertFalse(caller.is_admin)

    def test_an_event_from_neither_front_door_is_refused_whatever_it_claims(self):
        """Without the gateway's client context or an API Gateway proxy event there is no caller."""
        event = {
            "limit": 5,
            "requestContext": {
                "authorizer": {"claims": {"sub": OWNER["sub"], "cognito:groups": "Admin"}}
            },
            "bedrockAgentCorePropagatedHeaders": {"Authorization": f"Bearer {access_token()}"},
        }
        for context in (None, MagicMock(client_context=None)):
            with self.subTest(context=context):
                result = index.lambda_handler(dict(event), context)
                self.assert_refused(result, message=index.GATEWAY_IDENTITY_MESSAGE)


class TestGroupsComeFromTheUserPool(GatewayTestCase):
    def test_the_gateway_callers_role_is_the_user_pools_not_the_tokens(self):
        """A group claim in the token is not read; the pool's groups decide Admin."""
        token_with_admin_claim = access_token(**{"cognito:groups": ["Admin"]})
        context = target_context("list_meetings", token_with_admin_claim)
        caller = self.served_caller(*self.call({"limit": 5}, context))
        self.assertFalse(caller.is_admin)

        self.pool.users[OWNER["username"]]["groups"] = ["Admin"]
        self.handlers["list_meetings"].reset_mock()
        caller = self.served_caller(
            *self.call({"limit": 5}, target_context("list_meetings", access_token()))
        )
        self.assertTrue(caller.is_admin)
        self.assertIn(("AdminListGroupsForUser", OWNER["username"]), self.pool.calls)

    def test_every_page_of_the_users_groups_is_read(self):
        """An Admin group on a later page of AdminListGroupsForUser still makes an Admin."""
        self.pool.users[OWNER["username"]].update(groups=["Team", "Other", "Admin"], page_size=1)
        caller = self.served_caller(
            *self.call({"limit": 5}, target_context("list_meetings", access_token()))
        )
        self.assertTrue(caller.is_admin)
        pages = [c for c in self.pool.calls if c[0] == "AdminListGroupsForUser"]
        self.assertEqual(len(pages), 3)

    def test_a_gateway_caller_whose_role_has_no_mcp_access_is_refused(self):
        for groups in (["Participant"], ["Participant", "User"]):
            with self.subTest(groups=groups):
                self.pool.users[OWNER["username"]]["groups"] = groups
                result, _ = self.call({"limit": 5}, target_context("list_meetings", access_token()))
                self.assert_refused(result, message=index.ROLE_REFUSAL_MESSAGE)

    def test_admin_and_user_roles_are_served_on_the_gateway(self):
        for groups, is_admin in (([], False), (["Admin"], True), (["Admin", "Participant"], True)):
            with self.subTest(groups=groups):
                self.pool.users[OWNER["username"]]["groups"] = groups
                self.handlers["list_meetings"].reset_mock()
                caller = self.served_caller(
                    *self.call({"limit": 5}, target_context("list_meetings", access_token()))
                )
                self.assertEqual(caller.is_admin, is_admin)


class TestAnAbsentOrUnverifiableIdentityIsRefused(GatewayTestCase):
    def test_a_gateway_call_without_a_propagated_token_is_refused(self):
        contexts = {
            "no propagated headers": target_context("list_meetings"),
            "other headers only": target_context("list_meetings", headers={"x-trace": "1"}),
            "a token without the Bearer scheme": target_context(
                "list_meetings", headers={"Authorization": access_token()}
            ),
            "an empty bearer": target_context(
                "list_meetings", headers={"Authorization": "Bearer "}
            ),
            "propagated headers that are not JSON": MagicMock(
                client_context=MagicMock(
                    custom={
                        "bedrockAgentCoreToolName": "t___list_meetings",
                        "bedrockAgentCorePropagatedHeaders": "{not json",
                    }
                )
            ),
        }
        for label, context in contexts.items():
            with self.subTest(label):
                result, _ = self.call({"limit": 5}, context)
                self.assert_refused(result, message=index.GATEWAY_IDENTITY_MESSAGE)

    def test_a_gateway_call_with_a_token_that_does_not_verify_is_refused(self):
        now = int(time.time())
        tokens = {
            "signed by another key": access_token(key=OTHER_KEY),
            "expired": access_token(iat=now - 7200, exp=now - 3600),
            "from another issuer": access_token(
                iss="https://cognito-idp.us-east-1.amazonaws.com/other"
            ),
            "an ID token": access_token(token_use="id"),  # nosec B106 - a JWT claim value
            "issued to another app client": access_token(client_id="web-ui-client"),
            "without an expiry": access_token(exp=None),
            "naming no user": access_token(username=None),
            "unsigned": jwt.encode(
                {
                    "sub": OWNER["sub"],
                    "username": OWNER["username"],
                    "client_id": CLIENT_ID,
                    "token_use": "access",  # nosec B105 - a JWT claim value
                    "iss": ISSUER,
                    "iat": now,
                    "exp": now + 3600,
                },
                key=None,
                algorithm="none",
            ),
            "not a token": "garbage",
        }
        for label, token in tokens.items():
            with self.subTest(label):
                result, _ = self.call({"limit": 5}, target_context("list_meetings", token))
                self.assert_refused(result, message=index.GATEWAY_IDENTITY_MESSAGE)

    def test_a_gateway_call_for_a_user_the_pool_does_not_hold_as_named_is_refused(self):
        cases = {
            "no such user": lambda: self.pool.users.pop(OWNER["username"]),
            "a disabled user": lambda: self.pool.users[OWNER["username"]].update(enabled=False),
            "another sub": lambda: self.pool.users[OWNER["username"]].update(sub="sub-recreated"),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.reset_pool()
                change()
                result, _ = self.call({"limit": 5}, target_context("list_meetings", access_token()))
                self.assert_refused(result, message=index.GATEWAY_IDENTITY_MESSAGE)

    def test_a_gateway_call_runs_no_tool_and_may_be_retried_when_the_user_pool_cannot_be_read(self):
        throttled = ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Admin")
        for operation in ("admin_get_user", "admin_list_groups_for_user"):
            with self.subTest(operation):
                with patch.object(self.pool, operation, MagicMock(side_effect=throttled)):
                    result, _ = self.call(
                        {"limit": 5}, target_context("list_meetings", access_token())
                    )
                self.assert_refused(result, status=503, message=index.GATEWAY_UNAVAILABLE_MESSAGE)

    def test_a_gateway_call_runs_no_tool_and_may_be_retried_when_the_signing_keys_cannot_be_read(
        self,
    ):
        unreachable = MagicMock()
        unreachable.get_signing_key_from_jwt.side_effect = jwt.PyJWKClientConnectionError(
            "timed out"
        )
        with patch.object(gateway_identity, "_jwks_client", unreachable):
            result, _ = self.call({"limit": 5}, target_context("list_meetings", access_token()))
        self.assert_refused(result, status=503, message=index.GATEWAY_UNAVAILABLE_MESSAGE)

    def test_a_gateway_call_runs_no_tool_and_gets_a_plain_500_when_the_check_fails_otherwise(self):
        broken = MagicMock(side_effect=KeyError("value-to-withhold-1541"))
        with patch.object(gateway_identity, "resolve_caller", broken):
            result, _ = self.call({"limit": 5}, target_context("list_meetings", access_token()))
        self.assert_refused(result, status=500, message=index.GATEWAY_CHECK_FAILED_MESSAGE)
        self.assertNotIn("value-to-withhold-1541", result["body"])

    def test_a_token_whose_key_the_user_pool_does_not_publish_is_refused(self):
        unknown = MagicMock()
        unknown.get_signing_key_from_jwt.side_effect = jwt.PyJWKClientError("no matching key")
        with patch.object(gateway_identity, "_jwks_client", unknown):
            result, _ = self.call({"limit": 5}, target_context("list_meetings", access_token()))
        self.assert_refused(result, message=index.GATEWAY_IDENTITY_MESSAGE)

    def test_a_gateway_call_is_refused_when_the_app_client_is_not_configured(self):
        with patch.dict(os.environ, {"MCP_SERVER_CLIENT_ID": ""}):
            result, _ = self.call({"limit": 5}, target_context("list_meetings", access_token()))
        self.assert_refused(result, message=index.GATEWAY_IDENTITY_MESSAGE)


class TestTheGatewayServesTheOriginalTools(GatewayTestCase):
    def test_the_gateway_serves_only_the_original_tools(self):
        for tool in ("delete_meeting", "share_meeting", "not_a_tool"):
            with self.subTest(tool=tool):
                result = index.lambda_handler(
                    {"meetingId": "m1"}, target_context(tool, access_token())
                )
                self.assert_refused(result, status=400)

    def test_every_original_tool_is_served_for_the_tokens_user(self):
        for tool in sorted(index.GATEWAY_TOOL_NAMES):
            with self.subTest(tool=tool):
                result, handler = self.call({}, target_context(tool, access_token()), tool=tool)
                self.assertEqual(self.served_caller(result, handler).user_id, OWNER["username"])

    def test_the_gateway_keeps_the_original_arguments_of_the_virtual_participant_tools(self):
        caller = index.CallerInfo(OWNER["username"], False, index.GATEWAY_SCOPE)
        with self.assertRaises(PermissionError):
            index._vp_preparation(caller, "schedule_meeting", {"labels": ["x"]})  # pylint: disable=protected-access


class TestTheInterceptorHandsOnTheCallersToken(unittest.TestCase):
    BODY = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "LMAAnalyticsTarget___list_meetings", "arguments": {"limit": 5}},
    }

    def interceptor_event(self, headers):
        return {
            "interceptorInputVersion": "1.0",
            "mcp": {
                "rawGatewayRequest": {"body": json.dumps(self.BODY)},
                "gatewayRequest": {
                    "path": "/mcp",
                    "httpMethod": "POST",
                    "headers": headers,
                    "body": self.BODY,
                },
            },
        }

    def test_the_interceptor_returns_the_body_unchanged_with_only_the_authorization_header(self):
        event = self.interceptor_event(
            {
                "authorization": "Bearer abc",
                "Mcp-Session-Id": "s",
                "x-tenant": "t",
                "User-Agent": "u",
            }
        )
        with patch.dict(index.TOOL_HANDLERS, {n: MagicMock() for n in index.TOOL_HANDLERS}):
            result = index.lambda_handler(event, None)
            for handler in index.TOOL_HANDLERS.values():
                handler.assert_not_called()
        self.assertEqual(
            result,
            {
                "interceptorOutputVersion": "1.0",
                "mcp": {
                    "transformedGatewayRequest": {
                        "body": self.BODY,
                        "headers": {"Authorization": "Bearer abc"},
                    }
                },
            },
        )

    def test_the_interceptor_adds_no_authorization_header_the_request_did_not_carry(self):
        result = index.lambda_handler(self.interceptor_event({"Mcp-Session-Id": "s"}), None)
        self.assertNotIn("headers", result["mcp"]["transformedGatewayRequest"])

    def test_an_interceptor_shaped_event_on_a_target_call_is_a_target_call(self):
        """Arguments shaped like interceptor input, on a target call, are arguments: no echo."""
        event = self.interceptor_event({"Authorization": "Bearer abc"})
        result = index.lambda_handler(event, target_context("list_meetings"))
        self.assertEqual(result["statusCode"], 403)
        self.assertNotIn("interceptorOutputVersion", result)


if __name__ == "__main__":
    unittest.main()
