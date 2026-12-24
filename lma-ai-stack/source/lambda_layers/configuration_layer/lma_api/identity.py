# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The request an API Gateway event carries, with the caller's identity as AppSync gave it.

Every resolver reads ``identity`` as AppSync filled it, so this module builds
the same object from what API Gateway verified, and from nothing else (never
from the request body or a header the caller chose):

* ``POST /op/{field}`` (the Lambda authorizer): the user pool identity. Its
  ``username`` is the ``cognito:username`` claim, which is what AppSync put in
  ``identity.username`` and therefore what every stored ``Owner`` and SharedWith
  entry holds; ``groups`` is the ``cognito:groups`` claim, in which the pre
  token generation trigger has put the caller's one role.
* ``POST /iam/op/{field}`` (``AWS_IAM``): the IAM identity, with ``userArn``,
  ``accountId`` and ``username`` (the caller's user id), so the resolvers'
  backend-role check (``userArn`` holding ``:assumed-role/``) holds as before.

The body is ``{"arguments": {...}}``. A body naming anything else -- an
``identity`` in particular -- is refused: a caller cannot choose who they are.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from . import errors

COGNITO = "cognito"
IAM = "iam"

#: The REST resources and the auth mode each one has.
RESOURCES = {"/op/{field}": COGNITO, "/iam/op/{field}": IAM}
ROLES = ("Admin", "User", "Participant")


@dataclass
class Request:
    """One API request: the field, its arguments and who is calling."""

    field: str
    arguments: dict
    identity: dict
    auth_mode: str
    role: str | None = None
    headers: dict = field(default_factory=dict)
    source_ip: str | None = None

    @property
    def is_iam(self) -> bool:
        return self.auth_mode == IAM


def _split(value: object) -> list:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v]
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return []


def _int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def cognito_identity(
    *,
    username: str,
    sub: str,
    groups: list,
    issuer: str = "",
    email: str | None = None,
    role: str | None = None,
    source_ip: str | None = None,
    exp: int | None = None,
    iat: int | None = None,
) -> dict:
    """AppSync's user pool identity (``$ctx.identity``) for a verified ID token."""
    claims: dict = {
        "sub": sub,
        "cognito:username": username,
        "cognito:groups": list(groups),
        "token_use": "id",
    }
    if issuer:
        claims["iss"] = issuer
    if email:
        claims["email"] = email
    if role:
        claims["lma_role"] = role
    if exp is not None:
        claims["exp"] = exp
    if iat is not None:
        claims["iat"] = iat
    return {
        "sub": sub,
        "issuer": issuer,
        "username": username,
        "claims": claims,
        "sourceIp": [source_ip] if source_ip else [],
        "defaultAuthStrategy": "ALLOW",
        "groups": list(groups),
    }


def iam_identity(
    *, user_arn: str, account_id: str, username: str, source_ip: str | None = None
) -> dict:
    """AppSync's IAM identity (``$ctx.identity``) for a SigV4-signed caller."""
    return {
        "accountId": account_id,
        "cognitoIdentityAuthProvider": None,
        "cognitoIdentityAuthType": None,
        "cognitoIdentityId": None,
        "cognitoIdentityPoolId": None,
        "sourceIp": [source_ip] if source_ip else [],
        "userArn": user_arn,
        "username": username,
    }


def backend_identity(user_arn: str, account_id: str = "", username: str = "") -> dict:
    """The identity of an in-process backend caller (the hot-path publishers),
    which AppSync would have seen as an IAM caller with its role's credentials."""
    return iam_identity(
        user_arn=user_arn, account_id=account_id, username=username or user_arn.rsplit("/", 1)[-1]
    )


def _body(event: Mapping[str, Any]) -> dict:
    raw = event.get("body")
    if raw is None or raw == "":
        return {}
    if event.get("isBase64Encoded"):
        import base64  # noqa: PLC0415

        raw = base64.b64decode(raw).decode("utf-8")
    try:
        body = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as error:
        raise errors.bad_request("The request body is not JSON") from error
    if not isinstance(body, dict):
        raise errors.bad_request("The request body must be a JSON object")
    return body


def _headers(event: Mapping[str, Any]) -> dict:
    headers = event.get("headers") or {}
    return {str(k).lower(): v for k, v in headers.items() if isinstance(v, str)}


#: Seconds past a token's expiry during which a request is still served (the
#: authorizer verifies expiry with the same allowance).
EXPIRY_LEEWAY_SECONDS = 5


def normalize(event: Mapping[str, Any], clock: Callable[[], float] = time.time) -> Request:
    """The request an API Gateway (REST, proxy integration) event carries.

    Raises ``ApiError`` (403) when the event carries no identity API Gateway
    verified for its route, or a body that asserts one.
    """
    context = event.get("requestContext") or {}
    resource = event.get("resource") or context.get("resourcePath")
    mode = RESOURCES.get(resource)
    field_name = (event.get("pathParameters") or {}).get("field")
    if mode is None or not isinstance(field_name, str) or not field_name:
        raise errors.ApiError("Unknown API route", "NotFound", status=404)
    body = _body(event)
    if "identity" in body:
        raise errors.unauthorized(field_name, None, "identity")
    unknown = sorted(set(body) - {"arguments"})
    if unknown:
        raise errors.bad_request(f"Unknown request body keys: {', '.join(unknown)}")
    arguments = body.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise errors.bad_request("arguments must be a JSON object", "ValidationError")
    source = context.get("identity") or {}
    source_ip = source.get("sourceIp") if isinstance(source.get("sourceIp"), str) else None
    headers = _headers(event)

    if mode == COGNITO:
        verified = context.get("authorizer") or {}
        username = verified.get("username")
        sub = verified.get("sub")
        role = verified.get("role")
        if not (isinstance(username, str) and username and isinstance(sub, str) and sub):
            raise errors.unauthorized(field_name, None, "identity")
        if role not in ROLES:
            raise errors.unauthorized(field_name, None, "identity")
        # One role, read once: the verified role, and the token's other groups
        # without any other role name, as the pre token generation trigger
        # writes cognito:groups. The group floor and the resolvers' Admin
        # checks then read the same value.
        groups = [role, *(g for g in _split(verified.get("groups")) if g not in ROLES)]
        # API Gateway reuses the authorizer's answer for a token for a while
        # (AuthorizerResultTtlInSeconds), which can outlast the token itself; the
        # token's expiry, which the authorizer verified and passed on, is held
        # here for each request, as AppSync held it.
        exp = _int(verified.get("exp"))
        if exp is None or exp + EXPIRY_LEEWAY_SECONDS < clock():
            raise errors.ApiError("Token has expired.", "UnauthorizedException", status=401)
        identity = cognito_identity(
            username=username,
            sub=sub,
            groups=groups,
            issuer=verified.get("issuer") or "",
            email=verified.get("email") or None,
            role=role,
            source_ip=source_ip,
            exp=exp,
            iat=_int(verified.get("iat")),
        )
        return Request(field_name, arguments, identity, COGNITO, role, headers, source_ip)

    user_arn = source.get("userArn")
    if not isinstance(user_arn, str) or not user_arn.startswith("arn:"):
        raise errors.unauthorized(field_name, None, "identity")
    identity = iam_identity(
        user_arn=user_arn,
        account_id=str(source.get("accountId") or ""),
        username=str(source.get("user") or source.get("caller") or ""),
        source_ip=source_ip,
    )
    return Request(field_name, arguments, identity, IAM, None, headers, source_ip)
