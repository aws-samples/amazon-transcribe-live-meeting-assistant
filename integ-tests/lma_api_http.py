# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Calling the LMA REST API.

The REST API serves one GraphQL root field per request: ``POST
<ApiBaseUrl>/op/<field>`` with a user pool ID token in ``Authorization``, or
``POST <ApiBaseUrl>/iam/op/<field>`` signed with SigV4 (service
``execute-api``); the body is ``{"arguments": {...}}``. A success answers the
field's value as the body; a failure answers ``{"errors": [{"message",
"errorType"}]}``.

``graphql_call`` sends a GraphQL document to the REST API and answers in the
GraphQL response shape, ``(status, {"data", "errors"})``, so a probe asserts on
one shape: a field's error (the dispatcher's ``{"errors"}`` body) is answered
with status 200 and ``data`` naming the field as null, and a refusal by API
Gateway itself (no token, a denied token, an unsigned IAM call) keeps its
status and carries no ``data``. ``api_url`` picks the URL the tests call the
API at.

``full_selection`` builds a selection set of every field of a type (to a depth),
and ``select`` reduces a REST value (every field of the return type) to a
document's selection.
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
class Transports:
    """The two routes of one stack's REST API: ID token and SigV4."""

    api_base_url: str
    session: Any  # boto3 session, for SigV4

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


# ── one GraphQL document ───────────────────────────────────────────────────


def is_rest_url(url: str) -> bool:
    """Whether ``url`` is the REST API's base URL (an ``execute-api`` host)."""
    return ".execute-api." in (urlparse(url).hostname or "")


def api_url(outputs: dict) -> str | None:
    """The URL the tests call the API at: the REST API's ``ApiBaseUrl``."""
    return str(outputs.get("ApiBaseUrl") or "").rstrip("/") or None


def realtime_url(outputs: dict) -> str | None:
    """The realtime WebSocket API's URL (the ``RealtimeUrl`` output), or None."""
    return str(outputs.get("RealtimeUrl") or "") or None


def _root(document: str, variables: dict | None):
    import sys  # pylint: disable=import-outside-toplevel
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    try:
        from lma_sdk._core.graphql_document import parse_root_field  # pylint: disable=import-outside-toplevel
    except ImportError:  # the SDK not installed: the repository's copy
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "lma_sdk"))
        from lma_sdk._core.graphql_document import parse_root_field  # pylint: disable=import-outside-toplevel
    return parse_root_field(document, variables or {})


#: The errorTypes of the stack's gateway responses refusing a request.
GATEWAY_REFUSALS = ("UnauthorizedException", "MissingAuthenticationTokenException")


def graphql_shaped(status: int, body: Any, root) -> tuple[int, dict]:
    """A REST answer in the GraphQL response shape (see the module docstring)."""
    from lma_sdk._core.graphql_document import select  # pylint: disable=import-outside-toplevel

    if 200 <= status < 300:
        return 200, {"data": {root.name: select(body, root.selections)}}
    errors = body.get("errors") if isinstance(body, dict) else None
    refused_request = (
        status in (401, 403)
        and isinstance(errors, list)
        and bool(errors)
        and all(isinstance(e, dict) and e.get("errorType") in GATEWAY_REFUSALS for e in errors)
    )
    if isinstance(errors, list) and errors and not refused_request:
        # The API's own error body: a field's error, answered with 200.
        return 200, {"data": {root.name: None}, "errors": errors}
    if refused_request:
        # API Gateway refusing the request: it keeps its status.
        return status, {"errors": errors}
    message = body.get("message") if isinstance(body, dict) else None
    error_type = "UnauthorizedException" if status in (401, 403) else f"HTTP{status}"
    return status, {"errors": [{"errorType": error_type, "message": str(message or f"HTTP {status}")}]}


def graphql_call(
    url: str,
    document: str,
    variables: dict | None = None,
    *,
    headers: dict | None = None,
    session: Any = None,
    response_headers: dict | None = None,
) -> tuple[int, dict]:
    """``(status, body)`` of one GraphQL document in the GraphQL response
    shape, sent to the REST API at ``url`` (its base URL); signed with
    ``session``'s credentials (SigV4, the IAM route) when given, else with
    ``headers`` (an ``Authorization`` ID token, or none)."""
    if not is_rest_url(url):
        raise ValueError(f"{url!r} is not the REST API's base URL (an execute-api host)")
    root = _root(document, variables)
    target = f"{url.rstrip('/')}/{'iam/op' if session is not None else 'op'}/{root.name}"
    data = json.dumps({"arguments": root.arguments}).encode()
    request_headers = {"Content-Type": "application/json", **(headers or {})}
    if session is not None:
        request_headers = _sigv4_headers(session, target, data, "execute-api")
    status, answer_headers, raw = http("POST", target, request_headers, data)
    if response_headers is not None:
        response_headers.update({k: v for k, v in answer_headers.items()})
    return graphql_shaped(status, _json(raw), root)


def _sigv4_headers(session: Any, url: str, data: bytes, service: str) -> dict:
    from botocore.auth import SigV4Auth  # pylint: disable=import-outside-toplevel
    from botocore.awsrequest import AWSRequest  # pylint: disable=import-outside-toplevel

    host = urlparse(url).hostname or ""
    parts = host.split(".")
    region = parts[2] if len(parts) > 3 else session.region_name
    request = AWSRequest(
        method="POST", url=url, data=data, headers={"Content-Type": "application/json", "Host": host}
    )
    SigV4Auth(session.get_credentials().get_frozen_credentials(), service, region).add_auth(request)
    return dict(request.headers)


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
    """``value`` reduced to ``selection``, as a GraphQL server answers it."""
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
