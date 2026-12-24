# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The LMA API, signed with the caller's AWS credentials (IAM auth).

Available as ``client.api`` (and, for existing callers, as ``client.appsync``,
the same object). Every field the schema marks ``@aws_iam`` can be called this
way, including the whole Virtual Participant surface.

Two transports, chosen by ``transport=``, else ``LMA_API_TRANSPORT``, else
by the stack: ``rest`` when ``LMA_API_URL`` is set or the stack has the
``ApiBaseUrl`` output (every release with the REST API), ``appsync`` for an
older stack:

* ``appsync``: the GraphQL operation is posted to the stack's AppSync
  endpoint, signed for ``appsync``;
* ``rest``: the root field and its arguments are read from the document and
  posted to the REST API's IAM route, ``POST <ApiBaseUrl>/iam/op/<field>``
  with ``{"arguments": {...}}``, signed for ``execute-api``; the answer is
  reduced to the document's selection set, as AppSync answered. The base URL
  is the stack's ``ApiBaseUrl`` output, or ``LMA_API_URL``.

Usage::

    data = client.api.graphql(
        "mutation Create($i: CreateVirtualParticipantInput!) "
        "{ createVirtualParticipant(input: $i) { id status Owner SharedWith } }",
        variables={"i": {...}},
    )
    vp_id = data["createVirtualParticipant"]["id"]

    # REST only: one field with its arguments, answered with every field of
    # its return type.
    call = client.api.call("getCall", {"CallId": "..."})
"""

from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import botocore.httpsession
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from lma_sdk._core.graphql_document import DocumentError, parse_root_field, select
from lma_sdk.exceptions import (
    LMAApiError,
    LMAConfigurationError,
    LMAResourceNotFoundError,
)

if TYPE_CHECKING:
    from lma_sdk.client import LMAClient

logger = logging.getLogger(__name__)

TRANSPORT_ENV = "LMA_API_TRANSPORT"
API_URL_ENV = "LMA_API_URL"
APPSYNC = "appsync"
REST = "rest"
#: The SDK runs outside the stack, so it has no in-process transport.
TRANSPORTS = (APPSYNC, REST)

_APPSYNC_ALIASES = (
    "GraphqlApiUrl",
    "AppSyncGraphqlUrl",
    "GraphQLApiURL",
    "GraphQLApiUrl",
)


def transport_name(value: str | None = None, default: str = APPSYNC) -> str:
    """The transport: ``value``, else ``LMA_API_TRANSPORT``, else ``default``."""
    name = (value or os.environ.get(TRANSPORT_ENV) or "").strip().lower() or default
    if name not in TRANSPORTS:
        raise LMAConfigurationError(
            f"{TRANSPORT_ENV}={name!r} is not one of {', '.join(TRANSPORTS)}"
        )
    return name


class ApiOperations:
    """SigV4-signed LMA API calls, available as ``client.api``."""

    def __init__(self, client: LMAClient, transport: str | None = None) -> None:
        self._client = client
        self._transport = transport
        self._graphql_url: str | None = None
        self._api_url: str | None = None
        self._detected: str | None = None

    @property
    def transport(self) -> str:
        return transport_name(self._transport, default=self._stack_transport())

    def _stack_transport(self) -> str:
        """``rest`` for a stack with the REST API (or with ``LMA_API_URL`` set),
        ``appsync`` for an older one. Read once from the stack's outputs."""
        if (self._transport or os.environ.get(TRANSPORT_ENV) or "").strip():
            return APPSYNC  # not used: an explicit choice wins
        if os.environ.get(API_URL_ENV):
            return REST
        if self._detected is None:
            try:
                outputs = self._outputs("transport")
            except LMAConfigurationError:
                outputs = {}
            self._detected = REST if outputs.get("ApiBaseUrl") else APPSYNC
        return self._detected

    # ── URL resolution ────────────────────────────────────────

    def _outputs(self, what: str) -> dict[str, str]:
        try:
            outputs = self._client.stack.outputs()
        except LMAResourceNotFoundError as err:
            raise LMAConfigurationError(f"Could not resolve the {what}: {err}") from err
        return {k: o.value for k, o in outputs.items()}

    @property
    def graphql_url(self) -> str:
        """The stack's AppSync GraphQL URL, from its CloudFormation outputs.

        Searches ``GraphqlApiUrl`` / ``AppSyncGraphqlUrl`` / ``GraphQLApiURL``
        and the space-separated ``LocalUITestingEnv`` output
        (``VITE_APPSYNC_GRAPHQL_URL=<url>``), the most reliable in current
        LMA versions.
        """
        if self._graphql_url:
            return self._graphql_url
        url = _extract_appsync_url(self._outputs("AppSync URL"))
        if not url:
            raise LMAConfigurationError(
                "Could not determine AppSync GraphQL URL from stack outputs. "
                "Expected one of: GraphqlApiUrl, AppSyncGraphqlUrl, or "
                "LocalUITestingEnv with VITE_APPSYNC_GRAPHQL_URL=<url>."
            )
        self._graphql_url = url
        return url

    @property
    def api_url(self) -> str:
        """The REST API's base URL: ``LMA_API_URL``, else the stack's
        ``ApiBaseUrl`` output."""
        if self._api_url:
            return self._api_url
        url = os.environ.get(API_URL_ENV) or self._outputs("LMA REST API URL").get("ApiBaseUrl")
        if not url:
            raise LMAConfigurationError(
                "The stack has no ApiBaseUrl output (its release has no REST API); "
                f"set {API_URL_ENV}, or use {TRANSPORT_ENV}=appsync."
            )
        self._api_url = url.rstrip("/")
        return self._api_url

    # ── calls ─────────────────────────────────────────────────

    def graphql(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        operation_name: str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run one GraphQL query or mutation; the response's ``data`` (never None).

        Args:
            query: GraphQL document.
            variables: Its variables.
            operation_name: For a document with several operations (AppSync
                only: the REST API serves one root field per request).
            timeout_s: HTTP read timeout.

        Raises:
            LMAApiError: The API answered with errors, or a non-2xx status.
            LMAConfigurationError: No URL or no credentials.
        """
        if self.transport == REST:
            try:
                root = parse_root_field(query, variables)
            except DocumentError as err:
                raise LMAConfigurationError(f"The REST API cannot serve this document: {err}") from err
            if root.operation == "subscription":
                raise LMAConfigurationError("Subscriptions are not sent through client.api")
            value = self._rest(root.name, root.arguments, timeout_s)
            return {root.name: select(value, root.selections)}
        return self._appsync(query, variables, operation_name, timeout_s)

    def call(
        self, field: str, arguments: dict[str, Any] | None = None, timeout_s: float = 30.0
    ) -> Any:
        """One root field through the REST API, whichever transport is
        configured; the field's value with every field of its return type."""
        return self._rest(field, dict(arguments or {}), timeout_s)

    # ── transports ────────────────────────────────────────────

    def _appsync(
        self,
        query: str,
        variables: dict[str, Any] | None,
        operation_name: str | None,
        timeout_s: float,
    ) -> dict[str, Any]:
        url = self.graphql_url
        body: dict[str, Any] = {"query": query}
        if variables is not None:
            body["variables"] = variables
        if operation_name:
            body["operationName"] = operation_name
        logger.debug("AppSync POST %s (op=%s)", url, operation_name or "<inline>")
        status, text = self._post(url, body, "appsync", timeout_s)
        if status >= 400:
            raise LMAApiError(
                f"AppSync HTTP {status}: {text}",
                details={"status": status, "body": text, "url": url},
            )
        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError as err:
            raise LMAApiError(f"AppSync returned non-JSON response: {text[:500]}") from err
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            raise _errors(errors, url, "AppSync GraphQL error")
        data = payload.get("data") if isinstance(payload, dict) else None
        return data if isinstance(data, dict) else {}

    def _rest(self, field: str, arguments: dict[str, Any], timeout_s: float) -> Any:
        url = f"{self.api_url}/iam/op/{field}"
        logger.debug("LMA API POST %s", url)
        status, text = self._post(url, {"arguments": arguments}, "execute-api", timeout_s)
        try:
            payload = json.loads(text) if text else None
        except json.JSONDecodeError as err:
            raise LMAApiError(
                f"LMA API HTTP {status}: {text[:500]}",
                details={"status": status, "body": text, "url": url},
            ) from err
        if 200 <= status < 300:
            return payload
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if not errors and isinstance(payload, dict) and payload.get("message"):
            errors = [{"message": payload["message"], "errorType": "Unauthorized" if status in (401, 403) else None}]
        raise _errors(errors or [{"message": f"HTTP {status}"}], url, f"LMA API HTTP {status}", status)

    def _post(self, url: str, body: dict[str, Any], service: str, timeout_s: float) -> tuple[int, str]:
        creds = self._client.session.get_credentials()
        if creds is None:
            raise LMAConfigurationError(
                "No AWS credentials available. Configure AWS_PROFILE or "
                "environment credentials before calling the LMA API."
            )
        parsed = urlparse(url)
        region = _region_of(parsed.hostname or "", self._client.region)
        request = AWSRequest(
            method="POST",
            url=url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Host": parsed.hostname or "",
            },
        )
        SigV4Auth(creds.get_frozen_credentials(), service, region).add_auth(request)
        # botocore's HTTP client (bundled with boto3): no dependency on
        # urllib3 or requests of the SDK's own.
        response = botocore.httpsession.URLLib3Session(timeout=timeout_s).send(request.prepare())
        return response.status_code, response.text or ""


def _region_of(host: str, fallback: str) -> str:
    """The Region an API host names (``<id>.execute-api.<region>.<suffix>``,
    ``<id>.appsync-api.<region>.<suffix>``) in any partition, else ``fallback``:
    the stack's Region when the caller's default differs."""
    parts = host.split(".")
    if len(parts) > 3 and parts[1] in ("execute-api", "appsync-api"):
        return parts[2]
    return fallback


def _errors(errors: list, url: str, prefix: str, status: int | None = None) -> LMAApiError:
    messages = "; ".join(
        e.get("message", "unknown") if isinstance(e, dict) else str(e) for e in errors
    )
    details: dict[str, Any] = {"errors": errors, "url": url}
    if status is not None:
        details["status"] = status
    return LMAApiError(f"{prefix}: {messages}", details=details)


def _extract_appsync_url(raw_outputs: dict[str, str]) -> str | None:
    """Find the AppSync GraphQL URL in a dict of CFN outputs."""
    for key in _APPSYNC_ALIASES:
        val = raw_outputs.get(key)
        if val:
            return val
    local_env = raw_outputs.get("LocalUITestingEnv") or ""
    for pair in local_env.split():
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        if k == "VITE_APPSYNC_GRAPHQL_URL" and v.strip():
            return v.strip()
    return None
