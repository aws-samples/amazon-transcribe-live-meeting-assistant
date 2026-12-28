# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""LMA's MCP server in a local deployment, served as a stack serves it.

A stack serves MCP clients on a REST API (``MCPApiKeyRestApi`` in
``lma-ai-stack.yaml``): its stage is ``mcp``, so the URL is
``https://<api>/mcp`` (any path under it reaches the same function), every
request is first given to the REQUEST authorizer ``MCPApiKeyAuthorizerFunction``
(an MCP API key in ``x-api-key`` or ``Authorization: Bearer``), and an allowed
request is handed to ``MCPServerAnalyticsFunction`` as an API Gateway proxy
event with the authorizer's context. The client speaks MCP's streamable HTTP
transport, JSON-RPC 2.0 over POST, as ``docs/mcp-api-key-auth.md`` describes.

A local deployment does the same on the server's own port, under the same
path: ``http://127.0.0.1:<LMA_LOCAL_PORT>/mcp``. Both functions are the
deployed code, run in processes of their own (``workers``); the keys are the
ones the local user creates on the MCP Servers page, through the same
resolver (``MCPApiKeyManagerFunction``). The functions read the key owner's
groups from Amazon Cognito; the local deployment answers those two calls for
its one user (``cognito_handlers``), and refuses every other Cognito call.

Differences from a stack, both on what reaches the function, not on what it
answers: only ``POST`` is passed on (``GET``, which asks for a server-sent
event stream, and ``DELETE`` are answered ``405``, as the transport allows a
server that offers neither), and the OAuth endpoint is not served, because a
local deployment has no user pool to sign in to.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable

AUTHORIZER = "MCPApiKeyAuthorizerFunction"
SERVER = "MCPServerAnalyticsFunction"
#: The functions a local deployment runs for MCP, besides the API's resolvers.
FUNCTIONS = (AUTHORIZER, SERVER)
#: The stack's stage name, which is the URL's first path segment.
STAGE = "mcp"
API_ID = "lmalocalmcp"
#: The user pool id the MCP functions are given; ``cognito_handlers`` answers
#: for it only.
USER_POOL_ID = "local_lmalocal"
#: API Gateway's answer to a request its authorizer denies.
DENIED_MESSAGE = "User is not authorized to access this resource with an explicit deny"
#: The request headers the functions are given, as API Gateway would pass them,
#: without the ones that only describe this hop.
HOP_HEADERS = frozenset({"connection", "keep-alive", "transfer-encoding", "upgrade"})


def configure(specs: dict, *, web_url: str, user: dict) -> None:
    """Give the MCP functions what their templates would resolve on a stack."""
    for name in FUNCTIONS:
        spec = specs.get(name)
        if spec is None:
            continue
        spec["environment"]["USER_POOL_ID"] = USER_POOL_ID
        spec["environment"]["LMA_WEB_APP_URL"] = web_url
        spec["environment"].setdefault("ADMIN_GROUP", "Admin")
        spec["local_user"] = dict(user, pool_id=USER_POOL_ID)


def cognito_handlers(user: dict | None) -> dict:
    """Amazon Cognito's ``AdminListGroupsForUser`` and ``AdminGetUser`` for the
    local deployment's one user. Any other user, or another pool, is
    ``UserNotFoundException``, as Cognito answers for a user it does not have."""
    if not user:
        return {}

    def not_found(operation: str) -> Exception:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        return ClientError(
            {
                "Error": {"Code": "UserNotFoundException", "Message": "User does not exist."},
                "ResponseMetadata": {"HTTPStatusCode": 400},
            },
            operation,
        )

    def is_user(params: dict) -> bool:
        return params.get("UserPoolId") == user.get("pool_id") and params.get("Username") in (
            user.get("username"),
            user.get("sub"),
        )

    def list_groups(params: dict) -> dict:
        if not is_user(params):
            raise not_found("AdminListGroupsForUser")
        return {"Groups": [{"GroupName": g} for g in user.get("groups") or []]}

    def get_user(params: dict) -> dict:
        if not is_user(params):
            raise not_found("AdminGetUser")
        return {
            "Username": user.get("username"),
            "Enabled": True,
            "UserStatus": "CONFIRMED",
            "UserAttributes": [
                {"Name": "sub", "Value": user.get("sub", "")},
                {"Name": "email", "Value": user.get("email", "")},
                {"Name": "email_verified", "Value": "true"},
            ],
        }

    return {
        ("cognito-idp", "AdminListGroupsForUser"): list_groups,
        ("cognito-idp", "AdminGetUser"): get_user,
    }


def _headers(headers: Any) -> dict:
    return {k: v for k, v in headers.items() if k.lower() not in HOP_HEADERS}


def authorizer_event(method: str, path: str, headers: dict, query: dict, region: str) -> dict:
    """The REQUEST authorizer's event, as API Gateway builds it."""
    request_id = str(uuid.uuid4())
    return {
        "type": "REQUEST",
        "methodArn": f"arn:aws:execute-api:{region}:000000000000:{API_ID}/{STAGE}/{method}{path}",
        "resource": "/{proxy+}" if path != "/" else "/",
        "path": path,
        "httpMethod": method,
        "headers": headers,
        "queryStringParameters": query or None,
        "pathParameters": {"proxy": path.lstrip("/")} if path != "/" else None,
        "stageVariables": None,
        "requestContext": {
            "requestId": request_id,
            "stage": STAGE,
            "httpMethod": method,
            "resourcePath": "/{proxy+}" if path != "/" else "/",
            "path": f"/{STAGE}{path}",
            "apiId": API_ID,
            "identity": {"sourceIp": "127.0.0.1"},
        },
    }


def allowed(answer: Any) -> bool:
    """Whether an authorizer's answer lets the request through: an Allow of
    ``execute-api:Invoke`` and no Deny."""
    if not isinstance(answer, dict):
        return False
    statements = (answer.get("policyDocument") or {}).get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    effects = set()
    for statement in statements:
        if not isinstance(statement, dict):
            return False
        actions = statement.get("Action")
        actions = actions if isinstance(actions, list) else [actions]
        if "execute-api:Invoke" in actions or "*" in actions:
            effects.add(statement.get("Effect"))
    return "Allow" in effects and "Deny" not in effects


def proxy_event(authorizer_answer: dict, request: dict, body: str) -> dict:
    """The server function's proxy event, with the authorizer's context as
    API Gateway passes it (every value a string, and ``principalId``)."""
    context = {
        str(k): ("" if v is None else str(v).lower() if isinstance(v, bool) else str(v))
        for k, v in (authorizer_answer.get("context") or {}).items()
    }
    context["principalId"] = str(authorizer_answer.get("principalId") or "")
    event = {key: value for key, value in request.items() if key not in ("type", "methodArn")}
    event["requestContext"] = dict(request["requestContext"], authorizer=context)
    event["body"] = body
    event["isBase64Encoded"] = False
    return event


def _plain(status: int, body: dict, **headers: str) -> tuple:
    return status, {"Content-Type": "application/json", **headers}, json.dumps(body).encode()


def answer(
    invoke: Callable[[str, Any], Any],
    method: str,
    path: str,
    headers: dict,
    query: dict,
    body: bytes,
    region: str,
) -> tuple:
    """``(status, headers, body)`` for one MCP request (blocking)."""
    if method != "POST":
        return _plain(405, {"message": "Method Not Allowed"}, Allow="POST")
    request = authorizer_event(method, path, _headers(headers), query, region)
    try:
        decision = invoke(AUTHORIZER, request)
    except Exception:  # noqa: BLE001 - as API Gateway answers a failed authorizer
        return _plain(500, {"message": None})
    if not allowed(decision):
        return _plain(403, {"Message": DENIED_MESSAGE})
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return _plain(400, {"message": "The request body is not UTF-8"})
    try:
        result = invoke(SERVER, proxy_event(decision, request, text))
    except Exception:  # noqa: BLE001 - as API Gateway answers a failed integration
        return _plain(502, {"message": "Internal server error"})
    if not isinstance(result, dict) or not isinstance(result.get("statusCode"), int):
        return _plain(502, {"message": "Internal server error"})
    out = {str(k): str(v) for k, v in (result.get("headers") or {}).items()}
    payload = result.get("body") or ""
    return result["statusCode"], out, payload.encode("utf-8") if isinstance(payload, str) else b""


def add_routes(
    app: Any, deployment: Any, refused: Callable[[Any], Any], security_headers: dict | None = None
) -> None:
    """``/mcp`` and every path under it, before the web UI's catch-all route.

    ``refused`` is the server's Host and Origin check: MCP clients send no
    ``Origin``, which it lets through; a browser page on another origin is
    refused, as is any request that does not name the server as its ``Host``.
    """
    import asyncio  # noqa: PLC0415

    from aiohttp import web  # noqa: PLC0415

    async def route(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        tail = request.match_info.get("tail", "")
        path = "/" + tail if tail else "/"
        body = await request.read()
        status, headers, payload = await asyncio.get_running_loop().run_in_executor(
            None,
            answer,
            deployment.pool.invoke,
            request.method,
            path,
            dict(request.headers),
            dict(request.query),
            body,
            deployment.region,
        )
        headers["Cache-Control"] = "no-store"
        headers.setdefault("X-Content-Type-Options", "nosniff")
        for name, value in (security_headers or {}).items():
            headers.setdefault(name, value)
        content_type = headers.pop("Content-Type", None) or headers.pop("content-type", None)
        response = web.Response(status=status, body=payload, headers=headers)
        if content_type:
            response.headers["Content-Type"] = content_type
        return response

    app.router.add_route("*", f"/{STAGE}", route)
    app.router.add_route("*", f"/{STAGE}/{{tail:.*}}", route)


__all__ = [
    "AUTHORIZER",
    "FUNCTIONS",
    "SERVER",
    "STAGE",
    "USER_POOL_ID",
    "add_routes",
    "allowed",
    "answer",
    "authorizer_event",
    "cognito_handlers",
    "configure",
    "proxy_event",
]
