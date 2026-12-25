# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""API requests from a backend that invokes the API's function instead of calling it over HTTPS.

The backend tasks that run inside the VPC (the WebSocket transcriber and the
Virtual Participant) reach the API by invoking a function of their own with
``lambda:InvokeFunction``, rather than through API Gateway: each has its own
function in ``lma-ai-api.yaml`` (``<Caller>BackendApiFunction``), and the
caller's role is granted ``lambda:InvokeFunction`` on that function only.

Lambda does not tell a function who invoked it, so nothing in the event names
the caller: the function's own configuration does.

* ``LMA_BACKEND_CALLER`` -- the caller's name, for the access log;
* ``LMA_BACKEND_IDENTITY_ARN`` -- the assumed-role ARN the request's identity
  carries, as the IAM route's identity carries the signer's (the resolvers'
  backend check reads ``userArn``);
* ``LMA_BACKEND_FIELDS`` -- the fields this caller may call, comma-separated,
  or ``*`` for every field the API admits IAM callers to;
* ``LMA_BACKEND_DENIED_FIELDS`` -- fields taken out of that list.

The transcriber's list is its START read and consent fields; the Virtual
Participant's is every field the API admits IAM callers to, less the
administrator mutations. The group floor
(``api_rbac_manifest.json``) applies as on the IAM route. A function whose
configuration is missing or malformed refuses every request.

The event is ``{"field": "<name>", "arguments": {...}}`` and nothing else; the
answer is the IAM route's response (``statusCode``, ``headers``, ``body``), so
the client reads both the same way.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Mapping

from . import errors
from .identity import IAM, Request, iam_identity

CALLER_ENV = "LMA_BACKEND_CALLER"
IDENTITY_ARN_ENV = "LMA_BACKEND_IDENTITY_ARN"
FIELDS_ENV = "LMA_BACKEND_FIELDS"
DENIED_ENV = "LMA_BACKEND_DENIED_FIELDS"

#: The keys a request may have.
EVENT_KEYS = frozenset({"field", "arguments"})
#: Keys that would assert who is calling, or that the request came through API
#: Gateway; refused as the IAM route refuses a body naming an identity.
IDENTITY_KEYS = frozenset({"identity", "requestContext", "headers", "multiValueHeaders"})
#: What the field list control is called in a refusal (``authzControl``).
CONTROL = "backend-field-list"

_ROLE_ARN = re.compile(
    r"^arn:(?P<partition>aws[a-z-]*):sts::(?P<account>\d{12}):assumed-role/"
    r"(?P<role>[\w+=,.@-]{1,64})/(?P<session>[\w+=,.@-]{2,64})$"
)
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class BackendCaller:
    """The caller a backend function serves, from its configuration."""

    name: str
    user_arn: str
    account_id: str
    session: str
    #: None: every field the API admits IAM callers to.
    allowed: frozenset | None
    denied: frozenset

    def admits(self, field: str) -> bool:
        if field in self.denied:
            return False
        return self.allowed is None or field in self.allowed


def _names(value: str) -> frozenset | None:
    names = frozenset(part.strip() for part in value.split(",") if part.strip())
    if not all(_NAME.match(name) for name in names):
        return None
    return names


def caller_from_environment(env: Mapping[str, str] | None = None) -> BackendCaller | None:
    """The caller this function serves, or None when its configuration is unusable."""
    env = os.environ if env is None else env
    name = (env.get(CALLER_ENV) or "").strip()
    match = _ROLE_ARN.match((env.get(IDENTITY_ARN_ENV) or "").strip())
    fields = (env.get(FIELDS_ENV) or "").strip()
    denied = _names(env.get(DENIED_ENV) or "")
    if not name or match is None or not fields or denied is None:
        return None
    if fields == "*":
        allowed = None
    else:
        allowed = _names(fields)
        if not allowed:
            return None
    return BackendCaller(
        name=name,
        user_arn=match.group(0),
        account_id=match.group("account"),
        session=match.group("session"),
        allowed=allowed,
        denied=denied,
    )


def _field_name(event: Any) -> str:
    field = event.get("field") if isinstance(event, dict) else None
    return field if isinstance(field, str) else ""


def backend_request(event: Any, caller: BackendCaller | None) -> Request:
    """The request a direct invocation carries, as the caller ``caller``.

    Raises ``ApiError``: 403 when the function serves no caller or the event
    asserts an identity, 404 for a missing field name, 400 for anything else
    the event holds.
    """
    field = _field_name(event)
    if caller is None:
        raise errors.unauthorized(field or "the API", None, "identity")
    if not isinstance(event, dict):
        raise errors.bad_request("The request must be a JSON object")
    if IDENTITY_KEYS & set(event):
        raise errors.unauthorized(field or "the API", None, "identity")
    unknown = sorted(set(event) - EVENT_KEYS)
    if unknown:
        raise errors.bad_request(f"Unknown request keys: {', '.join(unknown)}")
    if not field:
        raise errors.ApiError("Unknown API route", "NotFound", status=404)
    arguments = event.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise errors.bad_request("arguments must be a JSON object", "ValidationError")
    identity = iam_identity(
        user_arn=caller.user_arn,
        account_id=caller.account_id,
        username=caller.session,
    )
    return Request(field, arguments, identity, IAM)
