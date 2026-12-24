# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The errors the REST API answers with, in the shape AppSync clients read.

Every error body is ``{"errors": [{"message": ..., "errorType": ...}]}``: the
web UI, the integration probes and the backends read ``errors[0].message`` and
``errors[0].errorType`` from AppSync responses, and keep doing so.

* A refusal by the group floor uses AppSync's own words, ``Not Authorized to
  access <field> on type <Type>``, with ``errorType: "Unauthorized"``.
* An error a resolver raises keeps its message and its type: for a Lambda, the
  exception class it raised (``data.errorType`` of the invoke response); for a
  port of a template, the type its ``$util.error`` names.
* A message passed through has ARNs, and twelve-digit numbers named as an
  account (``account 123456789012``, ``AccountId: ...``), replaced, so an AWS
  error text does not carry them to the client. Other twelve-digit numbers (a
  phone number, an id) are left as they are.

The HTTP status follows the type (403 for refusals, 400 for invalid input, 404
for something absent, 409 for a conflict, 504 for a timeout, 500 otherwise).
Clients key on ``errorType``; the status is for API Gateway's metrics and for
retries (a 5xx may be retried, a 4xx not).
"""

from __future__ import annotations

import re
from typing import Any

#: errorType values answered with 403.
FORBIDDEN_TYPES = frozenset(
    {
        "Unauthorized",
        "UnauthorizedException",
        "AuthorizationError",
        "PermissionError",
        "ForbiddenError",
        "Forbidden",
        "Refused",
        "AccessDenied",
        "AccessDeniedException",
    }
)
#: errorType values answered with 400.
BAD_REQUEST_TYPES = frozenset(
    {
        "BadRequest",
        "BadRequestError",
        "BadRequestException",
        "ValidationError",
        "ValueError",
        "InvalidInput",
        "MissingArgument",
    }
)
NOT_FOUND_TYPES = frozenset({"NotFound", "NotFoundError", "ResourceNotFound", "FieldUndefined"})
CONFLICT_TYPES = frozenset({"Conflict", "ConflictError", "SharingListChanged"})
TIMEOUT_TYPES = frozenset({"Timeout", "ResolverTimeout"})

_ARN = re.compile(r"\barn:aws[a-zA-Z-]*:[a-z0-9-]*:[a-z0-9-]*:\d{12}:[^\s\"',)]+")
_ACCOUNT = re.compile(r"(?i)(\baccount(?:[ _-]?id)?\b[\"'\s:=#]*)\d{12}(?!\d)")


def redact(message: object) -> str:
    """``message`` as text with ARNs and account IDs replaced."""
    text = "" if message is None else str(message)
    text = _ARN.sub("<arn>", text)
    return _ACCOUNT.sub(lambda match: match.group(1) + "<account>", text)


def status_for(error_type: str | None) -> int:
    if not error_type:
        return 500
    if error_type in FORBIDDEN_TYPES or error_type.startswith("Unauthorized"):
        return 403
    if error_type in BAD_REQUEST_TYPES or error_type.startswith("BadRequest"):
        return 400
    if error_type in NOT_FOUND_TYPES:
        return 404
    if error_type in CONFLICT_TYPES or error_type.endswith("ConditionalCheckFailedException"):
        return 409
    if error_type in TIMEOUT_TYPES:
        return 504
    return 500


class ApiError(Exception):
    """An error the API answers with.

    ``error_type`` may be None, as for ``$util.error(message)`` in a template,
    which AppSync reports without a type; such an error is answered with 500
    unless ``status`` says otherwise.
    """

    def __init__(
        self,
        message: str,
        error_type: str | None = None,
        *,
        status: int | None = None,
        data: Any = None,
        extra: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.status = status if status is not None else status_for(error_type)
        self.data = data
        self.extra = dict(extra or {})

    def body(self) -> dict:
        error: dict = {"message": redact(self.message), "errorType": self.error_type}
        if self.data is not None:
            error["data"] = self.data
        error.update(self.extra)
        return {"errors": [error]}


def unauthorized(field: str, type_name: str | None, control: str) -> ApiError:
    """AppSync's refusal of a field the caller may not access.

    ``control`` names what refused (``api-group-floor``, ``api-type-auth``,
    ``identity``), for the logs and for tests; clients key on ``errorType``.
    """
    where = f" on type {type_name}" if type_name else ""
    return ApiError(
        f"Not Authorized to access {field}{where}",
        "Unauthorized",
        status=403,
        extra={"authzControl": control},
    )


def bad_request(message: str, error_type: str = "BadRequest") -> ApiError:
    return ApiError(message, error_type, status=400)


def internal(message: str = "The request could not be completed") -> ApiError:
    return ApiError(message, "InternalError", status=500)


def from_lambda_error(payload: Any) -> ApiError:
    """The error a resolver Lambda raised (an invoke response with FunctionError)."""
    message, error_type = "The resolver failed", None
    if isinstance(payload, dict):
        message = payload.get("errorMessage") or message
        error_type = payload.get("errorType") or None
    return ApiError(str(message), error_type)
