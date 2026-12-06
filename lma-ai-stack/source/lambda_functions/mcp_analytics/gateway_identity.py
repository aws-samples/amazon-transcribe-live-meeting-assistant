# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The caller of a tool call made through the BedrockAgentCore Gateway (the OAuth endpoint).

The gateway invokes this function in two roles for each request (lma-ai-stack.yaml,
MCPServerGateway and MCPServerGatewayTarget):

* As its REQUEST interceptor. The event carries ``interceptorInputVersion`` and the
  inbound request, with its headers (``PassRequestHeaders``). The gateway has already
  validated the bearer token by then (its ``CUSTOM_JWT`` authorizer). The interceptor
  returns the request body unchanged and hands the inbound ``Authorization`` header
  back to the gateway, which forwards an interceptor's ``Authorization`` header to the
  target. ``interceptor_response`` builds that answer.
* As its Lambda target. The event is the tool's arguments, and the gateway sets the
  Lambda client context: the tool's name (``bedrockAgentCoreToolName``) and the
  propagated request headers (``bedrockAgentCorePropagatedHeaders``), which hold the
  ``Authorization`` header the interceptor returned. A client sets neither: the
  client context is written by the gateway, and the target allowlists no request
  header (``Authorization`` cannot be allowlisted at all).

The caller is therefore taken from the token in the propagated headers only, never
from the event. ``resolve_caller`` verifies that token again here -- its signature
against the user pool's signing keys, its issuer, its expiry, that it is an access
token and that it was issued to the MCP server's app client -- and then reads the
user from the user pool: the user must exist, be enabled and have the token's
``sub``, and the role comes from the user's groups as the pool holds them now.
Anything missing or not matching raises ``GatewayIdentityError``, and the call is
refused before any tool runs. When the signing keys or the user pool cannot be
read, ``GatewayUnavailableError`` is raised instead: the call is refused as well,
but the client is told to try again rather than to sign in again. Any other
failure of the check is answered with a plain 500 (index.handle_gateway_call).
"""

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import boto3
import jwt
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()

# The group whose members see every meeting; the template sets it, as tools/access.py reads it.
ADMIN = os.environ.get("ADMIN_GROUP", "Admin")
PARTICIPANT = "Participant"
USER = "User"

# The Lambda client context keys the gateway sets on a target invocation.
TOOL_NAME_KEY = "bedrockAgentCoreToolName"
PROPAGATED_HEADERS_KEY = "bedrockAgentCorePropagatedHeaders"
# The gateway names a tool "<target name>___<tool name>".
TOOL_SEPARATOR = "___"
INTERCEPTOR_VERSION = "1.0"

# The MCP server's external-app client (MCPServerExternalAppClient), the only
# client whose tokens the gateway admits, and the pool that issues them.
CLIENT_ID_ENV = "MCP_SERVER_CLIENT_ID"
USER_POOL_ID_ENV = "USER_POOL_ID"

_jwks_client: Optional[jwt.PyJWKClient] = None
_cognito = None


class GatewayIdentityError(Exception):
    """The gateway call does not resolve to a caller; the message says why, for the log."""


class GatewayUnavailableError(Exception):
    """The signing keys or the user pool could not be read, so the caller is not known yet."""


@dataclass(frozen=True)
class GatewayCaller:
    """The user a gateway call was made for, as the user pool holds them now."""

    username: str
    sub: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == ADMIN


def target_context(context: Any) -> Optional[Dict[str, Any]]:
    """The gateway's client context when this invocation is a gateway target call, else None."""
    client_context = getattr(context, "client_context", None)
    custom = getattr(client_context, "custom", None)
    if not isinstance(custom, dict):
        return None
    name = custom.get(TOOL_NAME_KEY)
    if not isinstance(name, str) or not name:
        return None
    return custom


def tool_name(custom: Dict[str, Any]) -> str:
    """The tool the gateway was asked for, without its target's prefix."""
    return str(custom.get(TOOL_NAME_KEY) or "").split(TOOL_SEPARATOR, 1)[-1]


def is_interceptor_request(event: Any) -> bool:
    """Whether the event is a gateway REQUEST interceptor's input."""
    return (
        isinstance(event, dict)
        and event.get("interceptorInputVersion") == INTERCEPTOR_VERSION
        and isinstance(event.get("mcp"), dict)
    )


def _header(headers: Any, name: str) -> str:
    """A header's value by case-insensitive name, or "" when absent or not a string."""
    if not isinstance(headers, dict):
        return ""
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name and isinstance(value, str):
            return value
    return ""


def interceptor_response(event: Dict[str, Any]) -> Dict[str, Any]:
    """The REQUEST interceptor's answer: the request unchanged, with its Authorization header.

    The gateway forwards an Authorization header that its interceptor returns to the
    target, in the target's client context. Nothing from the request is logged.
    """
    request = (event.get("mcp") or {}).get("gatewayRequest") or {}
    transformed: Dict[str, Any] = {"body": request.get("body")}
    authorization = _header(request.get("headers"), "authorization")
    if authorization:
        transformed["headers"] = {"Authorization": authorization}
    else:
        # The target then refuses the call, as it refuses any call without a token.
        logger.warning("Interceptor request without an Authorization header")
    return {
        "interceptorOutputVersion": INTERCEPTOR_VERSION,
        "mcp": {"transformedGatewayRequest": transformed},
    }


def propagated_token(custom: Dict[str, Any]) -> str:
    """The bearer token in the gateway's propagated headers, or "" without one."""
    headers = custom.get(PROPAGATED_HEADERS_KEY)
    if isinstance(headers, str):
        # The JSON_STRING encoding of the propagated headers.
        try:
            headers = json.loads(headers)
        except ValueError:
            return ""
    value = _header(headers, "authorization")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _issuer() -> str:
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
    pool_id = os.environ.get(USER_POOL_ID_ENV, "")
    if not region or not pool_id:
        raise GatewayIdentityError("the user pool is not configured")
    return f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"


def _signing_keys() -> jwt.PyJWKClient:
    global _jwks_client  # pylint: disable=global-statement
    if _jwks_client is None:
        _jwks_client = jwt.PyJWKClient(f"{_issuer()}/.well-known/jwks.json", timeout=5)
    return _jwks_client


def verify_access_token(token: str) -> Dict[str, Any]:
    """The claims of a user pool access token issued to the MCP server's app client.

    Raises GatewayIdentityError for anything else: no token, a bad signature, another
    issuer, an expired token, an ID token, or a token issued to another client.
    """
    if not token:
        raise GatewayIdentityError("no token in the gateway's propagated headers")
    client_id = os.environ.get(CLIENT_ID_ENV, "")
    if not client_id:
        raise GatewayIdentityError("the MCP server's app client is not configured")
    issuer = _issuer()
    try:
        key = _signing_keys().get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=issuer,
            # A user pool access token carries client_id instead of aud.
            options={"require": ["exp", "iat", "iss", "sub"], "verify_aud": False},
        )
    except jwt.PyJWKClientConnectionError as error:
        raise GatewayUnavailableError("the user pool's signing keys could not be read") from error
    except (jwt.PyJWTError, ValueError) as error:
        raise GatewayIdentityError(f"the token does not verify ({type(error).__name__})") from error
    if claims.get("token_use") != "access":
        raise GatewayIdentityError("the token is not an access token")
    if claims.get("client_id") != client_id:
        raise GatewayIdentityError("the token was issued to another app client")
    if not isinstance(claims.get("username"), str) or not claims["username"]:
        raise GatewayIdentityError("the token names no user")
    return claims


def effective_role(groups: List[str]) -> str:
    """A role from group names: Admin, then Participant, then User (role-matrix.json)."""
    if ADMIN in groups:
        return ADMIN
    if PARTICIPANT in groups:
        return PARTICIPANT
    return USER


def _cognito_client():
    global _cognito  # pylint: disable=global-statement
    if _cognito is None:
        _cognito = boto3.client(
            "cognito-idp", config=Config(retries={"mode": "adaptive", "max_attempts": 3})
        )
    return _cognito


def pool_user(username: str, sub: str) -> GatewayCaller:
    """The user as the user pool holds them now: enabled, with the token's sub, and their role."""
    pool_id = os.environ.get(USER_POOL_ID_ENV, "")
    cognito = _cognito_client()
    try:
        user = cognito.admin_get_user(UserPoolId=pool_id, Username=username)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "UserNotFoundException":
            raise GatewayIdentityError("the user pool has no such user") from error
        raise GatewayUnavailableError("the user pool could not be read") from error
    except BotoCoreError as error:
        raise GatewayUnavailableError("the user pool could not be read") from error
    if not user.get("Enabled"):
        raise GatewayIdentityError("the user is disabled")
    pool_sub = next(
        (a.get("Value") for a in user.get("UserAttributes") or [] if a.get("Name") == "sub"),
        None,
    )
    if not pool_sub or pool_sub != sub:
        raise GatewayIdentityError("the token's sub is not the user's")
    groups: List[str] = []
    kwargs: Dict[str, Any] = {"UserPoolId": pool_id, "Username": username, "Limit": 60}
    while True:
        try:
            page = cognito.admin_list_groups_for_user(**kwargs)
        except (ClientError, BotoCoreError) as error:
            raise GatewayUnavailableError("the user's groups could not be read") from error
        groups.extend(group.get("GroupName") for group in page.get("Groups", []))
        if not page.get("NextToken"):
            break
        kwargs["NextToken"] = page["NextToken"]
    return GatewayCaller(
        username=user.get("Username") or username, sub=sub, role=effective_role(groups)
    )


def resolve_caller(custom: Dict[str, Any]) -> GatewayCaller:
    """The caller of a gateway target call, from the gateway's propagated token only."""
    claims = verify_access_token(propagated_token(custom))
    return pool_user(claims["username"], claims["sub"])
