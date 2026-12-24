# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Calling the LMA REST API (deployed alongside AppSync), and AppSync itself, the same way.

The REST API serves one GraphQL root field per request: ``POST
<ApiBaseUrl>/op/<field>`` with a user pool ID token in ``Authorization``, or
``POST <ApiBaseUrl>/iam/op/<field>`` signed with SigV4 (service
``execute-api``); the body is ``{"arguments": {...}}``. A success answers the
field's value as the body; a failure answers ``{"errors": [{"message",
"errorType"}]}``.

``Outcome`` puts an answer from either transport in one shape, so that
test_transport_parity.py can compare them: whether the call was refused (at the
request, or at the field in AppSync's words), the first error's type and
message, and the value.

``full_selection`` builds a selection set of every field of a type (to a depth),
for comparing whole values: AppSync answers only the fields a document selects,
the REST API every field of the return type, and ``select`` reduces a REST value
to the same selection.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


def http(
    method: str,
    url: str,
    headers: dict | None = None,
    body: bytes | None = None,
    timeout: float = 60,
):
    """(status, response headers, body bytes); never raises for an HTTP status."""
    request = urllib.request.Request(
        url, data=body, headers=headers or {}, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310 - https stack endpoint
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers or {}), error.read()


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw or b"null")
    except json.JSONDecodeError:
        return None


@dataclass
class Outcome:
    """One answer, from either transport."""

    status: int
    refused: bool
    error_type: str | None
    message: str | None
    value: Any
    raw: Any = None

    def summary(self) -> str:
        if self.error_type or self.message:
            return f"HTTP {self.status} {self.error_type}: {str(self.message)[:160]}"
        return f"HTTP {self.status} value"


def _first_error(body: Any) -> tuple[str | None, str | None]:
    errors = (body or {}).get("errors") if isinstance(body, dict) else None
    if not errors:
        return None, None
    first = errors[0] or {}
    return first.get("errorType"), first.get("message")


def _refusal(
    field: str, type_name: str, error_type: str | None, message: str | None
) -> bool:
    return error_type in ("Unauthorized", "UnauthorizedException") and (
        error_type == "UnauthorizedException"
        or f"Not Authorized to access {field} on type {type_name}" in (message or "")
    )


def appsync_outcome(status: int, body: Any, field: str, type_name: str) -> Outcome:
    error_type, message = _first_error(body)
    value = (
        ((body or {}).get("data") or {}).get(field) if isinstance(body, dict) else None
    )
    refused = (status in (401, 403) and "data" not in (body or {})) or _refusal(
        field, type_name, error_type, message
    )
    return Outcome(status, refused, error_type, message, value, body)


def rest_outcome(status: int, body: Any, field: str, type_name: str) -> Outcome:
    if status == 200:
        return Outcome(status, False, None, None, body, body)
    error_type, message = _first_error(body)
    refused = status in (401, 403) and (
        error_type in ("UnauthorizedException",)
        or _refusal(field, type_name, error_type, message)
    )
    return Outcome(status, refused, error_type, message, None, body)


@dataclass
class Transports:
    """The two ways of calling the API of one stack."""

    graphql_url: str
    api_base_url: str
    session: Any  # boto3 session, for SigV4

    # ── AppSync ─────────────────────────────────────────────────────────────

    def appsync(
        self, document: str, variables: dict, token: str | None
    ) -> tuple[int, Any]:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = token
        status, _, raw = http(
            "POST",
            self.graphql_url,
            headers,
            json.dumps({"query": document, "variables": variables}).encode(),
        )
        return status, _json(raw)

    def appsync_iam(self, document: str, variables: dict) -> tuple[int, Any]:
        data = json.dumps({"query": document, "variables": variables}).encode()
        return self._signed(self.graphql_url, data, "appsync")

    # ── the REST API ────────────────────────────────────────────────────────

    def rest(
        self,
        field: str,
        arguments: dict,
        token: str | None,
        extra_headers: dict | None = None,
    ):
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        if token is not None:
            headers["Authorization"] = token
        status, response_headers, raw = http(
            "POST",
            f"{self.api_base_url}/op/{field}",
            headers,
            json.dumps({"arguments": arguments}).encode(),
        )
        return status, _json(raw), response_headers

    def rest_iam(self, field: str, arguments: dict) -> tuple[int, Any]:
        data = json.dumps({"arguments": arguments}).encode()
        return self._signed(f"{self.api_base_url}/iam/op/{field}", data, "execute-api")

    def preflight(self, field: str, origin: str) -> tuple[int, dict]:
        status, headers, _ = http(
            "OPTIONS",
            f"{self.api_base_url}/op/{field}",
            {
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        return status, {k.lower(): v for k, v in headers.items()}

    def _signed(self, url: str, data: bytes, service: str) -> tuple[int, Any]:
        from botocore.auth import SigV4Auth  # pylint: disable=import-outside-toplevel
        from botocore.awsrequest import AWSRequest  # pylint: disable=import-outside-toplevel

        host = urlparse(url).hostname or ""
        request = AWSRequest(
            method="POST",
            url=url,
            data=data,
            headers={"Content-Type": "application/json", "Host": host},
        )
        credentials = self.session.get_credentials().get_frozen_credentials()
        SigV4Auth(credentials, service, self.session.region_name).add_auth(request)
        status, _, raw = http("POST", url, dict(request.headers), data)
        return status, _json(raw)


# ── whole values ────────────────────────────────────────────────────────────


def full_selection(schema, type_name: str, depth: int = 2) -> dict:
    """{field: sub-selection or None} for every field of an object type that
    takes no required argument, to ``depth`` levels of object fields."""
    from graphql import (  # pylint: disable=import-outside-toplevel
        GraphQLNonNull,
        get_named_type,
        is_object_type,
    )

    graphql_type = schema.get_type(type_name)
    found: dict = {}
    for name, field in graphql_type.fields.items():
        if any(isinstance(arg.type, GraphQLNonNull) for arg in field.args.values()):
            continue
        named = get_named_type(field.type)
        if is_object_type(named):
            if depth > 1:
                found[name] = full_selection(schema, named.name, depth - 1)
        else:
            found[name] = None
    return found


def selection_text(selection: dict) -> str:
    parts = []
    for name, sub in selection.items():
        parts.append(f"{name} {{ {selection_text(sub)} }}" if sub is not None else name)
    return " ".join(parts) or "__typename"


def select(value: Any, selection: dict | None) -> Any:
    """``value`` reduced to ``selection``, as AppSync would have answered it."""
    if selection is None or value is None:
        return value
    if isinstance(value, list):
        return [select(item, selection) for item in value]
    if not isinstance(value, dict):
        return value
    return {name: select(value.get(name), sub) for name, sub in selection.items()}


def normalized(value: Any) -> Any:
    """AWSJSON strings parsed, so two serializations of one value compare equal."""
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalized(v) for v in value]
    if isinstance(value, str) and value[:1] in "{[":
        try:
            return normalized(json.loads(value))
        except json.JSONDecodeError:
            return value
    return value
