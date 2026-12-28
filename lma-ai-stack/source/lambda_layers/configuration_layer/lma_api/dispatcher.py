# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""One API request, from the API Gateway event to the response.

``Dispatcher.handle(event)`` serves ``POST /op/{field}`` and ``POST
/iam/op/{field}`` (REST API, Lambda proxy integration):

1. ``identity.normalize`` -- the field, its arguments and the caller as AppSync
   gave it, from what API Gateway verified;
2. ``authz.enforce`` -- the group floor;
3. ``validation.validate_arguments`` -- the arguments against the schema;
4. the route (``specs/api_routes.json``): invoke the field's resolver Lambda
   with the payload its request template built and shape the result as its
   response template did (``payloads``), run the Python port of its
   templates (``ops``), or serve a field only this API has (``native``:
   ``changesSince``, read from the realtime journal);
5. ``projection`` -- the value reduced to the return type's fields;
6. publish -- a mutation that feeds subscriptions is published to them
   (``lma_realtime``), and one that changes a meeting's sharing closes the
   subscriptions it no longer allows; neither can fail the response;
7. the response: the field's value as the JSON body, or ``{"errors":
   [{"message", "errorType"}]}`` with the status of its type.

``Dispatcher.handle_backend(event, caller)`` serves a backend that invokes
its own function directly (``backend``): the same steps, with the caller taken
from the function's configuration and held to its field list after the group
floor.

``Dispatcher.call`` is steps 3 to 6 for a caller already identified, which the
in-process transport of the hot-path publishers uses.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from decimal import Decimal
from typing import Any, Callable, Mapping

from . import authz, backend, errors, ops, payloads, projection, specs, validation
from .appsync import AppSyncError, Context
from .identity import COGNITO, IAM, Request, normalize
from .ops import LambdaError

LOGGER = logging.getLogger(__name__)

RESPONSE_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}

#: Mutations after which open subscriptions to the meetings they name are
#: checked again: name -> how to find the meetings (from arguments and value).
SHARING_CHANGES: dict[str, Callable[[dict, Any], list]] = {
    "shareCall": lambda args, value: [(args.get("input") or {}).get("CallId")],
    "unshareCall": lambda args, value: [(args.get("input") or {}).get("CallId")],
    "deleteCall": lambda args, value: [(args.get("input") or {}).get("CallId")],
    "shareMeetings": lambda args, value: [
        item.get("CallId") for item in (args.get("input") or {}).get("Calls") or [] if item
    ],
    "deleteMeetings": lambda args, value: [
        item.get("CallId") for item in (args.get("input") or {}).get("Calls") or [] if item
    ],
}


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return str(value)


def allowed_origins() -> tuple:
    """The origins answered in ``Access-Control-Allow-Origin``, from
    ``LMA_API_ALLOWED_ORIGINS`` (comma-separated); ``*`` when unset. The API
    takes a bearer token in the Authorization header and no cookies."""
    configured = os.environ.get("LMA_API_ALLOWED_ORIGINS", "").strip()
    return tuple(o.strip() for o in configured.split(",") if o.strip()) or ("*",)


def id_token_fields() -> frozenset:
    """The Lambda-backed fields whose resolver is also given the caller's ID token.

    From ``LMA_API_ID_TOKEN_FIELDS`` (comma-separated), empty when unset. The
    AWS Context integration names ``sendChatMessage``: its resolver exchanges
    the token for short-lived credentials that query AWS Context as the
    signed-in user (docs/aws-context.md). The token is the one the authorizer
    verified for this request, and only a Cognito-signed request has one.
    """
    configured = os.environ.get("LMA_API_ID_TOKEN_FIELDS", "")
    return frozenset(f.strip() for f in configured.split(",") if f.strip())


def bearer_token(value: Any) -> str:
    """The token of an Authorization header value, with or without a ``Bearer`` prefix."""
    if not isinstance(value, str):
        return ""
    token = value.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    return token


def response(status: int, body: Any, origin: str | None = None) -> dict:
    headers = dict(RESPONSE_HEADERS)
    allowed = allowed_origins()
    if allowed != ("*",):
        if origin in allowed:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"
        else:
            headers.pop("Access-Control-Allow-Origin")
    return {
        "statusCode": status,
        "headers": headers,
        "body": json.dumps(body, default=_json_default, ensure_ascii=False),
    }


def error_response(error: errors.ApiError, origin: str | None = None) -> dict:
    return response(error.status, error.body(), origin)


class Dispatcher:
    """Serves API requests.

    ``invoker`` invokes resolver Lambdas by their template logical id (see
    ``LambdaInvoker``); ``runtime`` is where the ports' tables are; ``publisher``
    (an ``lma_realtime.publisher.Publisher``) is optional: without one nothing
    is published.
    """

    def __init__(self, *, invoker: Any, runtime: ops.Runtime, publisher: Any = None) -> None:
        self.invoker = invoker
        self.runtime = runtime
        if runtime.invoker is None:
            runtime.invoker = invoker
        self.publisher = publisher

    # ── the REST request ────────────────────────────────────────────────────

    def handle(self, event: Mapping[str, Any]) -> dict:
        headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
        origin = headers.get("origin")
        try:
            request = normalize(event)
            authz.enforce(request)
            value = self.call(request)
            return response(200, value, origin)
        except errors.ApiError as error:
            if error.status >= 500:
                LOGGER.error("API error %s: %s", error.error_type, errors.redact(error.message))
            return error_response(error, origin)
        except Exception:  # noqa: BLE001
            LOGGER.exception("unexpected API failure")
            return error_response(errors.internal(), origin)

    def handle_backend(self, event: Any, caller: "backend.BackendCaller | None") -> dict:
        """A direct invocation by the backend ``caller`` (see ``lma_api.backend``),
        answered as the IAM route answers."""
        try:
            request = backend.backend_request(event, caller)
            type_name = authz.enforce(request)
            if caller is None or not caller.admits(request.field):
                raise errors.unauthorized(request.field, type_name, backend.CONTROL)
            value = self.call(request)
            return response(200, value)
        except errors.ApiError as error:
            if error.status >= 500:
                LOGGER.error("API error %s: %s", error.error_type, errors.redact(error.message))
            return error_response(error)
        except Exception:  # noqa: BLE001
            LOGGER.exception("unexpected API failure")
            return error_response(errors.internal())

    # ── one field ───────────────────────────────────────────────────────────

    def call(self, request: Request) -> Any:
        """The projected value of ``request.field`` (group floor already applied)."""
        field = request.field
        arguments = validation.validate_arguments(field, request.arguments)
        route = specs.routes()["fields"].get(field)
        if route is None:
            raise errors.ApiError(f"Field '{field}' is not served", "FieldUndefined", status=404)
        try:
            if route["route"] == "lambda":
                value = self._lambda(route, field, arguments, request)
            elif route["route"] == "native":
                value = self._native(route, field, arguments, request)
            else:
                value = self._port(route, field, arguments, request)
        except AppSyncError as error:
            if error.error_type == "Unauthorized" and error.message == "Unauthorized":
                # $util.unauthorized(): AppSync words it for the field.
                raise errors.unauthorized(field, route["type"], "resolver") from None
            raise errors.ApiError(
                error.message,
                error.error_type,
                status=error.status or errors.status_for(error.error_type, error.message),
                data=error.data,
            ) from None
        projected = projection.project_field(
            value, field, auth_mode=request.auth_mode, role=request.role
        )
        if value is not None and projected.value is None and projected.errors:
            if any(e.get("errorType") == "Unauthorized" for e in projected.errors):
                raise errors.unauthorized(field, route["type"], "api-type-auth")
        if projected.errors:
            LOGGER.warning("projection of %s: %s", field, projected.errors[:5])
        if route["type"] == "Mutation":
            self._after_mutation(field, arguments, value)
        return projected.value

    def _lambda(self, route: dict, field: str, arguments: dict, request: Request) -> Any:
        payload = payloads.build(
            route["payload"],
            field=field,
            parent_type=route["type"],
            arguments=arguments,
            identity=request.identity,
            headers=request.headers,
        )
        if request.auth_mode == COGNITO and field in id_token_fields():
            # Beside the payload AppSync's template built, which is unchanged.
            token = bearer_token(request.headers.get("authorization"))
            if token:
                payload["lmaIdToken"] = token
        if not self.invoker.deployed(route["function"]):
            # A field whose function this stack does not deploy has no resolver
            # in AppSync either, which answers it with null.
            return None
        error, cause = None, None
        try:
            result = self.invoker.invoke(route["function"], payload)
        except LambdaError as raised:
            # AppSync reports every error a resolver Lambda raises as
            # Lambda:Unhandled (measured on every Lambda-backed field); the
            # exception's own class still decides the HTTP status.
            result, cause = raised.payload, raised.error_type
            error = {"type": UNHANDLED, "message": raised.message}
        try:
            return payloads.shape(route["response"], result, error)
        except AppSyncError as shaped:
            if shaped.error_type == UNHANDLED and cause:
                raise errors.ApiError(
                    shaped.message, UNHANDLED, status=errors.status_for(cause), data=shaped.data
                ) from None
            raise

    def _native(self, route: dict, field: str, arguments: dict, request: Request) -> Any:
        if route.get("handler") != "realtime.changes_since" or self.publisher is None:
            # A stack (or a local server) without the realtime table.
            raise errors.ApiError(f"Field '{field}' is not served", "FieldUndefined", status=404)
        from lma_realtime.journal import changes_since  # noqa: PLC0415

        fields = arguments.get("Fields")
        return changes_since(
            self.publisher.store,
            request.identity,
            request.role,
            call_id=arguments.get("CallId") or None,
            scope=arguments.get("Scope") or None,
            since=arguments.get("Since") or None,
            fields=[f for f in fields if isinstance(f, str)] if isinstance(fields, list) else None,
            read_meeting=self._meeting,
            read_items=self._read_items,
        )

    def _port(self, route: dict, field: str, arguments: dict, request: Request) -> Any:
        resolver = ops.registry().get(field)
        if resolver is None:
            raise errors.ApiError(f"Field '{field}' has no port", "FieldUndefined", status=404)
        ctx = Context(
            arguments,
            request.identity,
            info={
                "fieldName": field,
                "parentTypeName": route["type"],
                "variables": {},
                "selectionSetList": [],
                "selectionSetGraphQL": "",
            },
            request={"headers": dict(request.headers)},
        )
        return ops.run(resolver, ctx, self.runtime)

    def _after_mutation(self, field: str, arguments: dict, value: Any) -> None:
        if self.publisher is None:
            return
        try:
            if field in specs.subscription_map()["mutations"]:
                self.publisher.publish(field, value)
            finder = SHARING_CHANGES.get(field)
            if finder:
                # Each meeting as it is now (None when it is gone, which a
                # deletion that went through leaves), all checked and closed
                # under one time budget.
                call_ids = list(dict.fromkeys(c for c in finder(arguments, value) if c))
                meetings = []
                for call_id in call_ids:
                    try:
                        meetings.append((call_id, self._meeting(call_id)))
                    except Exception:  # noqa: BLE001 - the others are still checked
                        LOGGER.exception("reading a meeting after %s failed", field)
                        self.publisher.count_failures(1)
                self.publisher.revoke_meetings(meetings)
        except Exception:  # noqa: BLE001 - never fail the write that preceded
            LOGGER.exception("realtime work after %s failed", field)
            self.publisher.count_failures(1)

    #: BatchGetItem's most keys per request.
    BATCH_KEYS = 100
    #: Attempts at reading the keys a batch left unprocessed (throttling).
    BATCH_ATTEMPTS = 5

    def _read_items(self, table_ref: str, item_keys: list) -> list:
        """The items of ``table_ref`` (a template Ref name) with these keys, read
        consistently, so an item written just before its journal entry is
        found. A key with no item is left out; keys DynamoDB leaves unprocessed
        are asked for again, and if some still are, the read fails, so the
        client asks again rather than move its cursor past them."""
        from .dynamodb import item as plain_item  # noqa: PLC0415

        table = self.runtime.table(table_ref)
        client = self.runtime.dynamodb
        found: list = []
        for start in range(0, len(item_keys), self.BATCH_KEYS):
            pending = {
                table: {
                    "Keys": [
                        {name: {"S": str(value)} for name, value in key.items()}
                        for key in item_keys[start : start + self.BATCH_KEYS]
                    ],
                    "ConsistentRead": True,
                }
            }
            for attempt in range(self.BATCH_ATTEMPTS):
                answer = client.batch_get_item(RequestItems=pending)
                found += [plain_item(raw) for raw in answer.get("Responses", {}).get(table, [])]
                pending = {
                    name: {**spec, "ConsistentRead": True}
                    for name, spec in (answer.get("UnprocessedKeys") or {}).items()
                }
                if not pending or attempt == self.BATCH_ATTEMPTS - 1:
                    break
                time.sleep(min(0.05 * 2**attempt, 0.5) + random.random() * 0.05)
            if pending:
                LOGGER.error(
                    "changesSince: items left unread after %d attempts", self.BATCH_ATTEMPTS
                )
                raise errors.ApiError(
                    "The changes could not be read; try again", "ServiceUnavailable", status=503
                )
        return found

    def _meeting(self, call_id: str) -> dict | None:
        from .dynamodb import execute  # noqa: PLC0415

        key = f"c#{call_id}"
        return execute(
            {
                "operation": "GetItem",
                "key": {"PK": {"S": key}, "SK": {"S": key}},
                "consistentRead": True,
            },
            self.runtime.table("EventSourcingTable"),
            self.runtime.dynamodb,
        )


# ── invokers ────────────────────────────────────────────────────────────────

#: The errorType AppSync gives every error a resolver Lambda raises.
UNHANDLED = "Lambda:Unhandled"

#: Invoke failures that never ran the resolver, worth one more attempt: the
#: function was throttled, or could not be given a network interface. Any other
#: failure (a Lambda service error included) may have run it, and a mutation run
#: twice is worse than one refused, so it is not retried.
RETRYABLE_INVOKE_ERRORS = frozenset(
    {"TooManyRequestsException", "EC2ThrottledException", "ENILimitReachedException"}
)


class LambdaInvoker:
    """Invokes resolver Lambdas by logical id, through a map of id -> ARN.

    The map comes from ``FIELD_FUNCTION_MAP`` (JSON) or the SSM parameter named
    by ``FIELD_FUNCTION_MAP_PARAM``. One attempt, retried once only for an
    error that never ran the resolver; connect 3 s, read 25 s (the REST
    integration ends at 29 s).
    """

    def __init__(self, functions: Mapping[str, str] | None = None, client: Any = None) -> None:
        self.functions = dict(functions) if functions is not None else self._load_map()
        if client is None:
            import boto3  # noqa: PLC0415
            from botocore.config import Config  # noqa: PLC0415

            client = boto3.client(
                "lambda",
                config=Config(
                    connect_timeout=3,
                    read_timeout=25,
                    retries={"mode": "standard", "total_max_attempts": 1},
                ),
            )
        self.client = client

    @staticmethod
    def _load_map() -> dict:
        inline = os.environ.get("FIELD_FUNCTION_MAP")
        if inline:
            return json.loads(inline)
        name = os.environ.get("FIELD_FUNCTION_MAP_PARAM")
        if not name:
            return {}
        import boto3  # noqa: PLC0415

        value = boto3.client("ssm").get_parameter(Name=name)["Parameter"]["Value"]
        return json.loads(value)

    def deployed(self, function: str) -> bool:
        """Whether the stack deploys the function (an empty ARN: it does not)."""
        return bool(self.functions.get(function))

    def invoke(self, function: str, payload: Any) -> Any:
        from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError  # noqa: PLC0415

        arn = self.functions.get(function)
        if not arn:
            raise errors.ApiError(
                "This operation is not available on this stack", "NotFound", status=404
            )
        body = json.dumps(payload, default=_json_default).encode("utf-8")
        for attempt in (1, 2):
            try:
                answer = self.client.invoke(
                    FunctionName=arn, InvocationType="RequestResponse", Payload=body
                )
                break
            except (ReadTimeoutError, ConnectTimeoutError) as error:
                raise errors.ApiError(
                    "The resolver did not answer in time", "Timeout", status=504
                ) from error
            except ClientError as error:
                code = error.response.get("Error", {}).get("Code", "")
                if attempt == 2 or code not in RETRYABLE_INVOKE_ERRORS:
                    LOGGER.error("invoking %s failed: %s", function, code or type(error).__name__)
                    raise errors.internal() from error
                time.sleep(0.1 + random.random() * 0.2)
        raw = answer["Payload"].read()
        data = json.loads(raw) if raw else None
        if answer.get("FunctionError"):
            data = data if isinstance(data, dict) else {}
            raise LambdaError(
                data.get("errorType"), str(data.get("errorMessage") or "The resolver failed"), None
            )
        return data


class CallableInvoker:
    """Invokes Python callables by logical id (tests, and the local API server)."""

    def __init__(self, functions: Mapping[str, Callable[[Any, Any], Any]]) -> None:
        self.functions = dict(functions)

    def deployed(self, function: str) -> bool:
        return function in self.functions

    def invoke(self, function: str, payload: Any) -> Any:
        handler = self.functions.get(function)
        if handler is None:
            raise errors.ApiError(
                "This operation is not available on this stack", "NotFound", status=404
            )
        try:
            return handler(json.loads(json.dumps(payload, default=_json_default)), None)
        except Exception as error:  # a resolver raising, as Lambda reports it
            raise LambdaError(type(error).__name__, str(error), None) from error


__all__ = ["CallableInvoker", "Dispatcher", "IAM", "LambdaInvoker", "error_response", "response"]
