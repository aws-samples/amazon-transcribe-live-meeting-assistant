# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The one client every Python backend uses to call the LMA API.

``graphql(query, variables)`` sends one GraphQL operation with the function's
IAM role and returns the response's ``data`` (raising ``LmaApiError`` for its
first error); ``execute(query, variables)`` returns the whole response,
``{"data": ..., "errors": [...]}``, for a caller that reads the errors itself.
Both answer in AppSync's shape whichever transport carries the request, so a
caller does not change when the transport does.

The transport is ``LMA_API_TRANSPORT``:

* ``appsync`` (the default): the operation is posted to the AppSync GraphQL
  endpoint (``APPSYNC_GRAPHQL_URL``), signed for the ``appsync`` service, as
  every backend did before this client existed; the document is not parsed;
* ``rest``: the root field and its arguments are read from the document
  (``document.parse_root_field``) and posted to the REST API's IAM route,
  ``POST <LMA_API_URL>/iam/op/<field>`` with ``{"arguments": {...}}``, signed
  for ``execute-api``; the answer (the field's value) is reduced to the
  document's selection set, as AppSync answered;
* ``inprocess``: for the hot-path publishers, a field the API serves from
  DynamoDB is run in this process by ``lma_api.dispatcher.Dispatcher`` with
  the function's IAM identity, under the same group floor, validation and
  projection as the REST API, and published to realtime subscribers from here
  when ``REALTIME_TABLE`` and ``REALTIME_MANAGEMENT_ENDPOINT`` are set; a field
  served by a resolver Lambda goes to the REST API, as with ``rest``. Only the
  fields ``LMA_API_INPROCESS_FIELDS`` names are run or sent (the fields the
  function's role is granted on the IAM route); any other is refused.

With ``rest`` or ``inprocess`` the request does not reach AppSync, so AppSync
subscribers are not told of a mutation it makes: those transports are for a
stack whose clients listen on the realtime WebSocket API.

The client needs only the standard library and the boto3/botocore (with
urllib3) that the Lambda Python runtime provides; ``inprocess`` imports
``lma_api`` and ``lma_realtime`` from this layer.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlparse

from .document import DocumentError, RootField, parse_root_field, select

LOGGER = logging.getLogger(__name__)

TRANSPORT_ENV = "LMA_API_TRANSPORT"
APPSYNC_URL_ENV = "APPSYNC_GRAPHQL_URL"
API_URL_ENV = "LMA_API_URL"
APPSYNC = "appsync"
REST = "rest"
INPROCESS = "inprocess"
#: The fields a function may run in process: comma-separated names, ``*`` for
#: every field, and ``-name`` for one left out of ``*``. Unset or empty: none.
INPROCESS_FIELDS_ENV = "LMA_API_INPROCESS_FIELDS"
TRANSPORTS = (APPSYNC, REST, INPROCESS)
DEFAULT_TRANSPORT = APPSYNC
DEFAULT_TIMEOUT = 30.0

#: ``(method, url, body, headers, timeout) -> (status, body bytes)``; injected in tests.
HttpSender = Callable[[str, str, bytes, dict, float], tuple]

__all__ = [
    "APPSYNC",
    "DEFAULT_TRANSPORT",
    "INPROCESS",
    "REST",
    "TRANSPORTS",
    "Client",
    "DocumentError",
    "LmaApiError",
    "default_client",
    "execute",
    "graphql",
    "parse_root_field",
    "select",
    "transport_name",
]


class LmaApiError(Exception):
    """The API's first error: ``message``, ``error_type`` (AppSync's
    ``errorType``, or None), all ``errors`` and the partial ``data``."""

    def __init__(
        self,
        message: str,
        error_type: Optional[str] = None,
        errors: Optional[list] = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.errors = list(errors or [])
        self.data = data


def inprocess_fields(environ: Optional[Mapping[str, str]] = None) -> Callable[[str], bool]:
    """Whether a field may run in process, from ``LMA_API_INPROCESS_FIELDS``.

    In process, a field is not reached through an IAM grant naming it, so the
    function's own list stands in for the grant: the same fields its role is
    given ``execute-api:Invoke`` on. A function that names none runs none.
    """
    env = os.environ if environ is None else environ
    entries = [e.strip() for e in (env.get(INPROCESS_FIELDS_ENV) or "").split(",") if e.strip()]
    excluded = {e[1:] for e in entries if e.startswith("-")}
    named = {e for e in entries if not e.startswith("-")}
    every = "*" in named
    return lambda field: field not in excluded and (every or field in named)


def transport_name(environ: Optional[Mapping[str, str]] = None) -> str:
    """The configured transport; ``appsync`` when ``LMA_API_TRANSPORT`` is unset
    or empty. An unknown name raises ``ValueError``: a typo must not quietly
    send a stack's writes somewhere else."""
    env = os.environ if environ is None else environ
    name = (env.get(TRANSPORT_ENV) or "").strip().lower() or DEFAULT_TRANSPORT
    if name not in TRANSPORTS:
        raise ValueError(f"{TRANSPORT_ENV}={name!r} is not one of {', '.join(TRANSPORTS)}")
    return name


# ── HTTP and signing ────────────────────────────────────────────────────────

_POOL = None
_POOL_LOCK = threading.Lock()


def _urllib3_send(method: str, url: str, body: bytes, headers: dict, timeout: float) -> tuple:
    """One HTTPS request through a shared urllib3 pool (urllib3 ships with botocore)."""
    global _POOL  # pylint: disable=global-statement
    import urllib3  # pylint: disable=import-outside-toplevel

    with _POOL_LOCK:
        if _POOL is None:
            _POOL = urllib3.PoolManager(maxsize=16, retries=False)
    response = _POOL.request(
        method,
        url,
        body=body,
        headers=headers,
        timeout=urllib3.Timeout(connect=min(5.0, timeout), read=timeout),
        retries=False,
        redirect=False,
    )
    return response.status, response.data


def _send(method: str, url: str, body: bytes, headers: dict, timeout: float) -> tuple:
    """The default sender, looked up when called (tests replace ``_urllib3_send``)."""
    return _urllib3_send(method, url, body, headers, timeout)


def _region_of(url: str, fallback: Optional[str]) -> str:
    host = urlparse(url).hostname or ""
    parts = host.split(".")
    # <id>.execute-api.<region>.<suffix> and <id>.appsync-api.<region>.<suffix>
    if len(parts) > 3 and parts[1] in ("execute-api", "appsync-api"):
        return parts[2]
    return fallback or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""


class _Signer:
    """SigV4 with the function's credentials (refreshed by botocore)."""

    def __init__(self, session: Any = None) -> None:
        self._session = session

    def _credentials(self) -> Any:
        session = self._session
        if session is None:
            # A session per request, as the callers before this client made:
            # botocore resolves the role's credentials from the environment.
            import boto3  # pylint: disable=import-outside-toplevel

            session = boto3.Session()
        credentials = session.get_credentials()
        if credentials is None:
            raise LmaApiError("No AWS credentials to sign the LMA API request with", "Credentials")
        return credentials

    def headers(self, service: str, region: str, url: str, body: bytes) -> dict:
        # pylint: disable=import-outside-toplevel
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        request = AWSRequest(
            method="POST", url=url, data=body, headers={"Content-Type": "application/json"}
        )
        SigV4Auth(self._credentials(), service, region).add_auth(request)
        return dict(request.headers)


def _errors_of(status: int, raw: bytes, what: str) -> list:
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        body = None
    if isinstance(body, dict) and isinstance(body.get("errors"), list) and body["errors"]:
        return [e if isinstance(e, dict) else {"message": str(e)} for e in body["errors"]]
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        # API Gateway's own refusals (a missing or wrong signature) carry
        # {"message": ...} without errors.
        error_type = "Unauthorized" if status in (401, 403) else "HttpError"
        return [{"message": body["message"], "errorType": error_type}]
    return [{"message": f"HTTP {status} from {what}", "errorType": "HttpError"}]


# ── transports ──────────────────────────────────────────────────────────────


class _AppSyncTransport:
    name = APPSYNC

    def __init__(self, url: str, region: Optional[str], signer: _Signer, send: HttpSender) -> None:
        if not url.startswith("https://"):
            raise LmaApiError(
                f"{APPSYNC_URL_ENV} is not set to the AppSync endpoint", "Configuration"
            )
        self.url = url
        self.region = _region_of(url, region)
        self.signer = signer
        self.send = send

    def execute(self, query: str, variables: Mapping[str, Any], timeout: float) -> dict:
        body = json.dumps({"query": query, "variables": dict(variables)}).encode("utf-8")
        headers = self.signer.headers("appsync", self.region, self.url, body)
        status, raw = self.send("POST", self.url, body, headers, timeout)
        try:
            answer = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, ValueError):
            answer = None
        if isinstance(answer, dict) and ("data" in answer or "errors" in answer):
            return answer
        return {"data": None, "errors": _errors_of(status, raw, "the AppSync API")}


class _RestTransport:
    name = REST

    def __init__(self, url: str, region: Optional[str], signer: _Signer, send: HttpSender) -> None:
        if not url.startswith("https://"):
            raise LmaApiError(f"{API_URL_ENV} is not set to the LMA REST API", "Configuration")
        self.base = url.rstrip("/")
        self.region = _region_of(url, region)
        self.signer = signer
        self.send = send

    def call(self, root: RootField, timeout: float) -> dict:
        url = f"{self.base}/iam/op/{root.name}"
        body = json.dumps({"arguments": root.arguments}).encode("utf-8")
        headers = self.signer.headers("execute-api", self.region, url, body)
        status, raw = self.send("POST", url, body, headers, timeout)
        if 200 <= status < 300:
            try:
                value = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, ValueError):
                return _failed(
                    root,
                    [
                        {
                            "message": "The LMA API answered with a body that is not JSON",
                            "errorType": "HttpError",
                        }
                    ],
                )
            return {"data": {root.name: select(value, root.selections)}}
        return _failed(root, _errors_of(status, raw, "the LMA API"), refused=status in (401, 403))

    def execute(self, query: str, variables: Mapping[str, Any], timeout: float) -> dict:
        return self.call(_root_of(query, variables), timeout)


def _root_of(query: str, variables: Mapping[str, Any]) -> RootField:
    root = parse_root_field(query, variables)
    if root.operation == "subscription":
        raise DocumentError("Subscriptions are not sent through lma_api_client")
    return root


def _failed(root: RootField, errors: list, refused: bool = False) -> dict:
    """AppSync's answer to a failed field: ``data`` null for a refused request,
    ``{field: null}`` for a field that failed, each error with its ``path``."""
    for error in errors:
        error.setdefault("path", [root.name])
    return {"data": None if refused else {root.name: None}, "errors": errors}


class _InProcessTransport:
    """Fields served from DynamoDB run here; Lambda-backed fields go to REST."""

    name = INPROCESS

    def __init__(
        self,
        rest: Optional[_RestTransport],
        dispatcher: Any = None,
        identity: Any = None,
        admits: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.rest = rest
        self._admits = admits or inprocess_fields()
        self._dispatcher = dispatcher
        self._identity = identity
        self._lock = threading.Lock()

    def _ready(self) -> tuple:
        with self._lock:
            if self._dispatcher is None:
                self._dispatcher = _dispatcher_from_environment()
            if self._identity is None:
                self._identity = _caller_identity()
            return self._dispatcher, self._identity

    def execute(self, query: str, variables: Mapping[str, Any], timeout: float) -> dict:
        # pylint: disable=import-outside-toplevel
        from lma_api import authz, errors, specs
        from lma_api.identity import IAM, Request

        root = _root_of(query, variables)
        route = specs.routes()["fields"].get(root.name) or {}
        if not self._admits(root.name):
            return _failed(
                root,
                errors.unauthorized(root.name, route.get("type"), "inprocess-fields").body()[
                    "errors"
                ],
                refused=True,
            )
        if route.get("route") == "lambda":
            if self.rest is None:
                raise LmaApiError(
                    f"{root.name} is served by a resolver Lambda, which needs {API_URL_ENV}",
                    "Configuration",
                )
            return self.rest.call(root, timeout)
        dispatcher, identity = self._ready()
        request = Request(root.name, dict(root.arguments), dict(identity), IAM)
        try:
            authz.enforce(request)
            value = dispatcher.call(request)
        except errors.ApiError as error:
            return _failed(root, error.body()["errors"], refused=error.status in (401, 403))
        return {"data": {root.name: select(value, root.selections)}}


def _caller_identity() -> dict:
    """This function's IAM identity as AppSync saw it (an assumed-role ARN)."""
    # pylint: disable=import-outside-toplevel
    import boto3
    from lma_api.identity import backend_identity

    found = boto3.client("sts").get_caller_identity()
    user_id = str(found.get("UserId") or "")
    return backend_identity(found["Arn"], str(found.get("Account") or ""), user_id)


def _dispatcher_from_environment() -> Any:
    """The dispatcher the REST API's handler builds, from the same variables,
    except that a field's resolver Lambda is never invoked from here."""
    # pylint: disable=import-outside-toplevel
    import boto3
    from botocore.config import Config
    from lma_api.dispatcher import Dispatcher
    from lma_api.dynamodb import TOKEN_SECRET_ENV
    from lma_api.ops import Runtime

    if not os.environ.get(TOKEN_SECRET_ENV) and os.environ.get(f"{TOKEN_SECRET_ENV}_ARN"):
        secret = boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ[f"{TOKEN_SECRET_ENV}_ARN"]
        )["SecretString"]
        os.environ[TOKEN_SECRET_ENV] = secret
    dynamodb = boto3.client(
        "dynamodb", config=Config(connect_timeout=2, read_timeout=5, retries={"mode": "standard"})
    )
    # Each table under the first of its names the function's environment sets.
    # The call event processor already names the meeting table
    # STATE_DYNAMODB_TABLE_NAME, and a Lambda environment holds at most 4 KB,
    # so it is not named twice.
    tables = {}
    for ref, names in (
        ("EventSourcingTable", ("EVENT_SOURCING_TABLE", "STATE_DYNAMODB_TABLE_NAME")),
        ("VirtualParticipantTable", ("VIRTUAL_PARTICIPANT_TABLE",)),
    ):
        value = next((os.environ[name] for name in names if os.environ.get(name)), None)
        if value:
            tables[ref] = value
    publisher = None
    table, endpoint = (
        os.environ.get("REALTIME_TABLE"),
        os.environ.get("REALTIME_MANAGEMENT_ENDPOINT"),
    )
    if table and endpoint:
        from lma_realtime.publisher import Publisher
        from lma_realtime.sender import ApiGatewayManagementSender
        from lma_realtime.store import DynamoStore

        publisher = Publisher(DynamoStore(dynamodb, table), ApiGatewayManagementSender(endpoint))
    else:
        LOGGER.warning(
            "LMA_API_TRANSPORT=inprocess without REALTIME_TABLE and "
            "REALTIME_MANAGEMENT_ENDPOINT: writes are not published to realtime subscribers"
        )
    return Dispatcher(
        invoker=_NoInvoker(),
        runtime=Runtime(
            dynamodb=dynamodb,
            tables=tables,
            config={
                "MeetingRecordExpirationInDays": os.environ.get(
                    "MEETING_RECORD_EXPIRATION_IN_DAYS", "90"
                )
            },
        ),
        publisher=publisher,
    )


class _NoInvoker:
    """In process, a resolver Lambda is reached through the REST API instead."""

    def invoke(self, function: str, payload: Any) -> Any:  # pragma: no cover - routed before
        raise LmaApiError(f"{function} is not invoked in process", "Configuration")


# ── the client ──────────────────────────────────────────────────────────────


class Client:
    """One configured client. ``transport`` and the URLs default to the
    environment (``LMA_API_TRANSPORT``, ``APPSYNC_GRAPHQL_URL``,
    ``LMA_API_URL``, and ``LMA_API_INPROCESS_FIELDS`` as ``allowed_fields``);
    ``send``, ``session``, ``dispatcher`` and ``identity`` are for tests."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        transport: Optional[str] = None,
        *,
        appsync_url: Optional[str] = None,
        api_url: Optional[str] = None,
        region: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        session: Any = None,
        send: Optional[HttpSender] = None,
        dispatcher: Any = None,
        identity: Optional[Mapping[str, Any]] = None,
        allowed_fields: Optional[str] = None,
    ) -> None:
        self.transport_name = transport_name({TRANSPORT_ENV: transport} if transport else None)
        self.timeout = timeout
        signer = _Signer(session)
        sender = send or _send
        appsync_url = (
            appsync_url if appsync_url is not None else os.environ.get(APPSYNC_URL_ENV, "")
        )
        api_url = api_url if api_url is not None else os.environ.get(API_URL_ENV, "")
        if self.transport_name == APPSYNC:
            self._transport: Any = _AppSyncTransport(appsync_url, region, signer, sender)
        elif self.transport_name == REST:
            self._transport = _RestTransport(api_url, region, signer, sender)
        else:
            rest = _RestTransport(api_url, region, signer, sender) if api_url else None
            admits = (
                inprocess_fields({INPROCESS_FIELDS_ENV: allowed_fields})
                if allowed_fields is not None
                else None
            )
            self._transport = _InProcessTransport(rest, dispatcher, identity, admits)

    def execute(
        self,
        query: str,
        variables: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict:
        """The response, ``{"data": ..., "errors": [...]}`` (``errors`` only when
        there are any). Raises ``DocumentError`` for a document the REST API
        cannot serve, ``LmaApiError`` for a client that is not configured, and
        the HTTP library's exception when the request cannot be sent."""
        return self._transport.execute(query, dict(variables or {}), timeout or self.timeout)

    def graphql(
        self,
        query: str,
        variables: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> dict:
        """The response's ``data``; ``LmaApiError`` for its first error."""
        answer = self.execute(query, variables, timeout=timeout)
        errors = answer.get("errors") or []
        if errors:
            first = errors[0] if isinstance(errors[0], dict) else {"message": str(errors[0])}
            raise LmaApiError(
                str(first.get("message") or "The request failed"),
                first.get("errorType"),
                errors,
                answer.get("data"),
            )
        return answer.get("data") or {}


_DEFAULT: dict = {}
_DEFAULT_LOCK = threading.Lock()


def default_client() -> Client:
    """The client the environment configures, built once per configuration."""
    key = (
        os.environ.get(TRANSPORT_ENV, ""),
        os.environ.get(APPSYNC_URL_ENV, ""),
        os.environ.get(API_URL_ENV, ""),
        os.environ.get(INPROCESS_FIELDS_ENV, ""),
    )
    with _DEFAULT_LOCK:
        client = _DEFAULT.get(key)
        if client is None:
            client = _DEFAULT[key] = Client()
        return client


def execute(
    query: str, variables: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
) -> dict:
    """``default_client().execute(...)``."""
    return default_client().execute(query, variables, timeout=timeout)


def graphql(
    query: str, variables: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
) -> dict:
    """``default_client().graphql(...)``."""
    return default_client().graphql(query, variables, timeout=timeout)
