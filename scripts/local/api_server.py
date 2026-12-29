# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The LMA API in one process: the REST routes and the realtime WebSocket,
served by the same code as a deployed stack, against local tables
(``LocalApi``, and ``make_app`` for its HTTP and WebSocket routes).

What ``make_app`` serves:

``POST /op/{field}``
    An ID token in ``Authorization``, checked by the API's authorizer
    (``api_authorizer``), then the request is handled by the REST API's
    dispatcher (``api_dispatcher``), as API Gateway would hand it over.
``POST /iam/op/{field}``
    A SigV4 signature (service ``execute-api``) made with this server's own AWS
    credentials (``local_auth``).
``GET /ws``
    The realtime WebSocket: the authorizer checks the token the client offers
    as a subprotocol, then each frame goes to the realtime handler
    (``realtime_handler``), whose frames come back over the socket
    (``lma_realtime.sender.LocalSender``).

The handler modules are imported from ``lma-ai-stack/source/lambda_functions``
and their module-level wiring is replaced by local parts: resolver functions
run in process (``local_invoker.LocalInvoker``) and realtime frames go to the
sockets of this server. Everything else -- authorization, validation, the
resolvers, projection, publishing, the journal -- is the deployed code.

Requests from a browser must come from an allowed origin, and every request
must name this server as its ``Host``. This module starts no server: whatever
serves ``make_app`` keeps it reachable from this machine only, and points
``LocalApi``'s DynamoDB client at a local DynamoDB, not at an AWS account's
tables.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import secrets
import sys
import uuid
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import templates  # noqa: E402

FUNCTIONS_DIR = templates.AI_STACK / "source" / "lambda_functions"
LOCAL_ACCOUNT = "000000000000"
REST_STAGE = "prod"
REALTIME_STAGE = "live"
#: The local IAM caller, as API Gateway reports a role session; the resolvers'
#: backend check reads an assumed-role ARN.
LOCAL_BACKEND_ARN = f"arn:aws:sts::{LOCAL_ACCOUNT}:assumed-role/lma-local-backend/local"
MAX_BODY_BYTES = 1024 * 1024
MAX_WS_MESSAGE_BYTES = 128 * 1024
CORS_HEADERS = "authorization,content-type,x-amz-date,x-amz-security-token,x-amz-content-sha256"

LOGGER = logging.getLogger("lma.local")


def local_names(prefix: str, api_url: str, tables: dict, buckets: dict, region: str) -> dict:
    """Template logical ids and pseudo parameters -> local values, for
    resolving the resolver functions' environments."""
    names = dict(tables)
    names.update({k: v for k, v in buckets.items() if not k.startswith("_")})
    recordings = buckets.get("_recordings", f"{prefix}-recordings")
    names.update(
        {
            "AWS::Region": region,
            "AWS::AccountId": LOCAL_ACCOUNT,
            "AWS::Partition": "aws",
            "AWS::URLSuffix": "amazonaws.com",
            "AWS::StackName": prefix,
            "LMAStackName": prefix,
            "AIStackName": prefix,
            "S3BucketName": recordings,
            "RecordingsBucketName": recordings,
            "LMAApiUrl": api_url,
            "RealtimeStack.Outputs.ApiBaseUrl": api_url,
            "RealtimeStack.Outputs.RealtimeTableName": tables.get("RealtimeTable", ""),
            "UserSignInTableName": tables.get("UserSignInTable", ""),
        }
    )
    return names


# ── loading the deployed handlers ───────────────────────────────────────────


def load_handler_module(directory: str, name: str) -> Any:
    """Import ``lambda_functions/<directory>/index.py`` as ``name``, with its
    directory on the path (``api_authorizer`` imports its ``id_tokens``)."""
    source = FUNCTIONS_DIR / directory
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    spec = importlib.util.spec_from_file_location(name, source / "index.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class LocalApi:
    """The deployed handlers, wired to local parts."""

    def __init__(
        self,
        *,
        port: int,
        prefix: str,
        auth: str,
        issuer: str,
        client_ids: list,
        allowed_origins: list,
        session: Any = None,
        dev_jwks: dict | None = None,
        user_pool_id: str = "",
        invoker: Any = None,
        names: dict | None = None,
    ) -> None:
        import boto3  # noqa: PLC0415

        self.port = port
        self.prefix = prefix
        self.auth = auth
        self.allowed_origins = list(allowed_origins)
        self.session = session or boto3.Session()
        self.region = self.session.region_name or "us-east-1"
        self.api_url = f"https://127.0.0.1:{port}/{REST_STAGE}"
        tables = {k: templates.table_name(prefix, k) for k in templates.tables()}
        buckets = {k: templates.bucket_name(prefix, k) for k in templates.buckets()}
        buckets["_recordings"] = f"{prefix}-recordings"
        self.tables = tables

        sys.path.insert(0, str(templates.CONFIGURATION_LAYER))
        import bootstrap_tables  # noqa: PLC0415

        os.environ.update(
            {
                "EVENT_SOURCING_TABLE": tables["EventSourcingTable"],
                "VIRTUAL_PARTICIPANT_TABLE": tables["VirtualParticipantTable"],
                "REALTIME_TABLE": tables["RealtimeTable"],
                "REALTIME_MANAGEMENT_ENDPOINT": f"https://127.0.0.1:{port}/{REALTIME_STAGE}",
                "LMA_API_TOKEN_SECRET_ARN": bootstrap_tables.token_secret_name(prefix),
                "USER_POOL_ISSUER": issuer,
                "ALLOWED_CLIENT_IDS": ",".join(client_ids),
                "LMA_API_ALLOWED_ORIGINS": ",".join(self.allowed_origins),
                "AWS_REGION": self.region,
            }
        )
        from lma_api.dispatcher import Dispatcher  # noqa: PLC0415
        from lma_api.ops import Runtime  # noqa: PLC0415
        from lma_realtime.connections import Connections  # noqa: PLC0415
        from lma_realtime.publisher import Publisher  # noqa: PLC0415
        from lma_realtime.sender import LocalSender  # noqa: PLC0415
        from lma_realtime.store import DynamoStore  # noqa: PLC0415
        from local_invoker import LocalInvoker  # noqa: PLC0415

        self.authorizer = load_handler_module("api_authorizer", "lma_local_api_authorizer")
        self.dispatcher_module = load_handler_module("api_dispatcher", "lma_local_api_dispatcher")
        self.realtime_module = load_handler_module("realtime_handler", "lma_local_realtime_handler")

        dynamodb = self.dispatcher_module._DYNAMODB  # noqa: SLF001 - the handler's own client
        self.store = DynamoStore(dynamodb, tables["RealtimeTable"])
        self.sender = LocalSender()
        names = dict(names or local_names(prefix, self.api_url, tables, buckets, self.region))
        if user_pool_id:
            names["UserPoolId"] = user_pool_id
        self.names = names
        self.invoker = invoker if invoker is not None else LocalInvoker(names)
        self.dispatcher = Dispatcher(
            invoker=self.invoker,
            runtime=Runtime(
                dynamodb=dynamodb,
                tables=dict(tables),
                config={
                    "MeetingRecordExpirationInDays": os.environ.get(
                        "MEETING_RECORD_EXPIRATION_IN_DAYS", "90"
                    )
                },
            ),
            publisher=Publisher(self.store, self.sender),
        )
        self.dispatcher_module.DISPATCHER = self.dispatcher
        self.realtime_module.CONNECTIONS = Connections(
            self.store, self.sender, self.realtime_module.read_meeting
        )
        self.authorizer.STORE = self.store
        if dev_jwks is not None:
            document = dev_jwks
            self.authorizer.JWKS = self.authorizer.tokens.Jwks(issuer, fetch=lambda _url: document)
        self._install_backend_sender()

    # ── authorizing ─────────────────────────────────────────────────────────

    def authorize_token(self, token: str | None, field: str) -> dict | None:
        """The authorizer's context for a REST request's token, or None (401)."""
        event = {
            "type": "TOKEN",
            "authorizationToken": token or "",
            "methodArn": (
                f"arn:aws:execute-api:{self.region}:{LOCAL_ACCOUNT}:local/{REST_STAGE}/POST/op/{field}"
            ),
        }
        try:
            return self.authorizer.handler(event, None)["context"]
        except self.authorizer.Unauthorized:
            return None

    def authorize_connect(self, headers: dict, source_ip: str) -> dict | None:
        event = {
            "type": "REQUEST",
            "methodArn": f"arn:aws:execute-api:{self.region}:{LOCAL_ACCOUNT}:local/{REALTIME_STAGE}/$connect",
            "headers": headers,
            "requestContext": {"routeKey": "$connect", "identity": {"sourceIp": source_ip}},
        }
        try:
            return self.authorizer.handler(event, None)["context"]
        except self.authorizer.Unauthorized:
            return None

    def authorize_iam(self, method: str, url: str, headers: dict, body: bytes) -> str | None:
        """The access key a backend request is signed with, or None (403)."""
        from local_auth import SignatureRejected, verify_sigv4  # noqa: PLC0415

        try:
            return verify_sigv4(method, url, headers, body, self.session.get_credentials())
        except SignatureRejected as rejected:
            LOGGER.info("IAM route refused: %s", rejected.reason)
            return None

    # ── the REST routes ─────────────────────────────────────────────────────

    def rest_event(
        self, resource: str, field: str, headers: dict, body: bytes, context: dict
    ) -> dict:
        return {
            "resource": resource,
            "path": resource.replace("{field}", field),
            "httpMethod": "POST",
            "headers": headers,
            "pathParameters": {"field": field},
            "body": body.decode("utf-8") if body else "",
            "isBase64Encoded": False,
            "requestContext": {
                "requestId": str(uuid.uuid4()),
                "resourcePath": resource,
                "stage": REST_STAGE,
                **context,
            },
        }

    def serve_rest(self, field: str, headers: dict, body: bytes) -> tuple:
        """``POST /op/{field}``: (status, headers, body)."""
        verified = self.authorize_token(headers.get("authorization"), field)
        if verified is None:
            return 401, {}, json.dumps({"message": "Unauthorized"}).encode()
        event = self.rest_event(
            "/op/{field}",
            field,
            headers,
            body,
            {"authorizer": verified, "identity": {"sourceIp": "127.0.0.1"}},
        )
        return self._answer(self.dispatcher_module.handler(event, None))

    def serve_iam(self, field: str, method: str, url: str, headers: dict, body: bytes) -> tuple:
        """``POST /iam/op/{field}``: (status, headers, body)."""
        key = self.authorize_iam(method, url, headers, body)
        if key is None:
            return 403, {}, json.dumps({"message": "Forbidden"}).encode()
        identity = {
            "userArn": LOCAL_BACKEND_ARN,
            "accountId": LOCAL_ACCOUNT,
            "user": key,
            "caller": key,
            "sourceIp": "127.0.0.1",
        }
        event = self.rest_event("/iam/op/{field}", field, headers, body, {"identity": identity})
        return self._answer(self.dispatcher_module.handler(event, None))

    def serve_backend(self, field: str, body: bytes) -> tuple:
        """The IAM route for a function this server runs, which reaches it
        through its own process's pipe (``workers``) rather than over HTTP: the
        pipe identifies it, so there is no signature to check."""
        identity = {
            "userArn": LOCAL_BACKEND_ARN,
            "accountId": LOCAL_ACCOUNT,
            "user": "lma-local-backend",
            "caller": "lma-local-backend",
            "sourceIp": "127.0.0.1",
        }
        headers = {"content-type": "application/json"}
        event = self.rest_event("/iam/op/{field}", field, headers, body, {"identity": identity})
        return self._answer(self.dispatcher_module.handler(event, None))

    @staticmethod
    def _answer(answer: dict) -> tuple:
        body = answer.get("body") or ""
        return (
            int(answer.get("statusCode") or 500),
            dict(answer.get("headers") or {}),
            body.encode("utf-8") if isinstance(body, str) else body,
        )

    def _install_backend_sender(self) -> None:
        """Requests the resolver functions send to this server's IAM route
        (``LMA_API_URL``) are delivered in process, still signed and verified,
        since the functions' client sends HTTPS only and this server listens on
        HTTP. Any other URL goes out as before."""
        import lma_api_client  # noqa: PLC0415

        original = lma_api_client._urllib3_send  # noqa: SLF001 - the client's test seam
        prefix = self.api_url + "/iam/op/"

        def send(method: str, url: str, body: bytes, headers: dict, timeout: float) -> tuple:
            if not url.startswith(prefix):
                return original(method, url, body, headers, timeout)
            lowered = {str(k).lower(): v for k, v in headers.items()}
            lowered.setdefault("host", f"127.0.0.1:{self.port}")
            status, _headers, answer = self.serve_iam(
                url[len(prefix) :], method, url, lowered, body or b""
            )
            return status, answer

        lma_api_client._urllib3_send = send  # noqa: SLF001

    # ── the realtime routes ─────────────────────────────────────────────────

    def realtime(self, event: dict) -> dict:
        return self.realtime_module.handler(event, None)


# ── HTTP and WebSocket ──────────────────────────────────────────────────────


def make_app(api: LocalApi, host_names: Callable[[], set], *, iam_route: bool = True) -> Any:
    from aiohttp import WSMsgType, web  # noqa: PLC0415

    def cors(origin: str | None) -> dict:
        if origin and origin in api.allowed_origins:
            return {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Headers": CORS_HEADERS,
                "Access-Control-Allow-Methods": "POST,OPTIONS",
                "Vary": "Origin",
            }
        return {}

    def refused(request: Any) -> Any:
        """A request this server does not take: another Host (a name that
        resolves to this machine), or a browser origin not allowed."""
        if request.headers.get("Host", "") not in host_names():
            return web.Response(status=421, text="Misdirected request")
        origin = request.headers.get("Origin")
        if origin is not None and origin not in api.allowed_origins:
            return web.Response(status=403, text="Origin not allowed")
        return None

    async def run(work: Callable, *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(None, work, *args)

    def headers_of(request: Any) -> dict:
        return {k.lower(): v for k, v in request.headers.items()}

    async def preflight(request: Any) -> Any:
        stop = refused(request)
        return stop or web.Response(status=204, headers=cors(request.headers.get("Origin")))

    async def rest(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        body = await request.read()
        field = request.match_info["field"]
        status, headers, answer = await run(api.serve_rest, field, headers_of(request), body)
        headers.update(cors(request.headers.get("Origin")))
        return web.Response(status=status, body=answer, headers=headers, content_type=None)

    async def iam(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        body = await request.read()
        field = request.match_info["field"]
        # The URL as the client signed it: its Host and the path it sent.
        url = f"https://{request.headers.get('Host')}{request.raw_path}"
        status, headers, answer = await run(
            api.serve_iam, field, request.method, url, headers_of(request), body
        )
        return web.Response(status=status, body=answer, headers=headers, content_type=None)

    async def websocket(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        headers = headers_of(request)
        verified = await run(api.authorize_connect, headers, "127.0.0.1")
        if verified is None:
            return web.Response(status=401, text="Unauthorized")
        connection = secrets.token_urlsafe(9)
        connect = {
            "requestContext": {
                "routeKey": "$connect",
                "connectionId": connection,
                "authorizer": verified,
                "identity": {"sourceIp": "127.0.0.1"},
            },
            "headers": headers,
            "queryStringParameters": dict(request.query),
        }
        answer = await run(api.realtime, connect)
        if answer.get("statusCode") != 200:
            return web.Response(status=int(answer.get("statusCode") or 500))

        loop = asyncio.get_running_loop()
        outgoing: asyncio.Queue = asyncio.Queue()
        api.sender.attach(
            connection,
            lambda data: loop.call_soon_threadsafe(outgoing.put_nowait, data),
            lambda: loop.call_soon_threadsafe(outgoing.put_nowait, None),
        )
        socket = web.WebSocketResponse(
            protocols=("lma-realtime",), max_msg_size=MAX_WS_MESSAGE_BYTES, autoping=True
        )
        await socket.prepare(request)

        async def write() -> None:
            while True:
                data = await outgoing.get()
                if data is None:
                    await socket.close()
                    return
                await socket.send_str(data.decode("utf-8") if isinstance(data, bytes) else data)

        writer = asyncio.create_task(write())
        try:
            async for message in socket:
                if message.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                    continue
                text = (
                    message.data
                    if message.type == WSMsgType.TEXT
                    else message.data.decode("utf-8", "replace")
                )
                try:
                    action = json.loads(text).get("action")
                except (ValueError, AttributeError):
                    action = None
                route = action if action in ("subscribe", "unsubscribe", "ping") else "$default"
                event = {
                    "requestContext": {"routeKey": route, "connectionId": connection},
                    "body": text,
                    "isBase64Encoded": False,
                }
                await run(api.realtime, event)
        finally:
            api.sender.detach(connection)
            writer.cancel()
            await run(
                api.realtime,
                {"requestContext": {"routeKey": "$disconnect", "connectionId": connection}},
            )
        return socket

    app = web.Application(client_max_size=MAX_BODY_BYTES)
    app.router.add_route("OPTIONS", "/op/{field}", preflight)
    app.router.add_route("OPTIONS", f"/{REST_STAGE}/op/{{field}}", preflight)
    app.router.add_post("/op/{field}", rest)
    app.router.add_post(f"/{REST_STAGE}/op/{{field}}", rest)
    if iam_route:
        app.router.add_post("/iam/op/{field}", iam)
        app.router.add_post(f"/{REST_STAGE}/iam/op/{{field}}", iam)
    app.router.add_get("/ws", websocket)
    return app
