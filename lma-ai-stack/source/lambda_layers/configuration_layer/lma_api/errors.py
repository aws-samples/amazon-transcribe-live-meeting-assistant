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
        # A nextToken list_calls_gsi_resolver did not issue.
        "InvalidPaginationTokenError",
        # lma_consent's refusal of a name or search the caller typed.
        "InvalidNames",
        # lma_config's refusal of a configuration profile name.
        "InvalidProfileName",
        "MissingArgument",
    }
)
NOT_FOUND_TYPES = frozenset(
    {"NotFound", "NotFoundError", "ResourceNotFound", "FieldUndefined", "MeetingNotFound"}
)
CONFLICT_TYPES = frozenset({"Conflict", "ConflictError", "SharingListChanged"})
TIMEOUT_TYPES = frozenset({"Timeout", "ResolverTimeout"})

_ARN = re.compile(r"\barn:aws[a-zA-Z-]*:[a-z0-9-]*:[a-z0-9-]*:\d{12}:[^\s\"',)]+")
_ACCOUNT = re.compile(r"(?i)(\baccount(?:[ _-]?id)?\b[\"'\s:=#]*)\d{12}(?!\d)")


def redact(message: object) -> str:
    """``message`` as text with ARNs and account IDs replaced."""
    text = "" if message is None else str(message)
    text = _ARN.sub("<arn>", text)
    return _ACCOUNT.sub(lambda match: match.group(1) + "<account>", text)


#: DynamoDB ValidationException messages that come from what the caller sent (a
#: nextToken this API did not issue, an argument too long for a key), answered
#: with 400; any other ValidationException is the API's own fault and stays 500.
_CALLER_INPUT = re.compile(
    r"^Invalid nextToken$|exceeded the maximum size limit|Size of (?:hash|range)key", re.I
)


def status_for(error_type: str | None, message: str | None = None) -> int:
    # An error without a type is one a resolver's template raised itself
    # ($util.error(message)), such as a condition the request did not meet:
    # AppSync answered it as a field error, not as a server failure, so it is
    # a refused request here too. The API's own failures say 500 explicitly.
    if not error_type:
        return 400
    if error_type in FORBIDDEN_TYPES or error_type.startswith("Unauthorized"):
        return 403
    if (
        error_type in BAD_REQUEST_TYPES
        or error_type.startswith("BadRequest")
        or (error_type == "DynamoDB:ValidationException" and _CALLER_INPUT.search(message or ""))
    ):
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
    which AppSync reports without a type; such an error is answered with 400
    (a refused request, as AppSync reported it among the field's errors) unless
    ``status`` says otherwise.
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
