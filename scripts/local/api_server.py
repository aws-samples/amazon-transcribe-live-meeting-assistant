#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The LMA API on this machine: the REST routes and the realtime WebSocket,
served by the same code as a deployed stack, against local tables.

    python3 scripts/local/api_server.py serve [--port 8787]
    python3 scripts/local/api_server.py token --username alice --role Admin   # dev auth only

What it serves (on ``127.0.0.1`` only; any other address is refused):

``POST /op/{field}``
    An ID token in ``Authorization``, checked by the API's authorizer
    (``api_authorizer``), then the request is handled by the REST API's
    dispatcher (``api_dispatcher``), as API Gateway would hand it over.
``POST /iam/op/{field}``
    A SigV4 signature (service ``execute-api``) made with this server's own AWS
    credentials, which in local mode are the AWS Emulator's (``local_auth``).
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

Tables, buckets and the pagination secret come from ``bootstrap_tables.py``,
in the AWS endpoint ``AWS_ENDPOINT_URL`` names; the server refuses to start
unless that endpoint, and every ``AWS_ENDPOINT_URL_<SERVICE>`` override, is a
loopback endpoint, so every AWS call it and the resolvers make stays local.

Auth (``--auth`` or ``LMA_LOCAL_AUTH``):

* ``cognito`` (default): tokens from the user pool given by
  ``--user-pool-id`` / ``LMA_LOCAL_USER_POOL_ID`` and app client
  ``--client-id`` / ``LMA_LOCAL_CLIENT_ID``, verified with the pool's
  published keys.
* ``dev``: tokens minted by ``api_server.py token`` with a key kept in
  ``~/.lma-local`` (``local_auth``). A banner says so at startup.

Requests from a browser must come from an allowed origin (``--allow-origin``,
by default the vite dev server, ``http://localhost:5173`` and
``http://127.0.0.1:5173``), and every request must name this server as its
``Host``.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import ipaddress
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
DEFAULT_PORT = 8787
DEFAULT_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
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


class StartupRefused(SystemExit):
    """The server will not start with these settings."""


# ── settings ────────────────────────────────────────────────────────────────


def check_bind(host: str) -> str:
    """The bind address: 127.0.0.1, and nothing else."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise StartupRefused(
            f"refusing to bind {host!r}: local mode binds 127.0.0.1 only"
        ) from None
    if str(address) != "127.0.0.1":
        raise StartupRefused(f"refusing to bind {host}: local mode binds 127.0.0.1 only")
    return "127.0.0.1"


def cognito_issuer(user_pool_id: str) -> str:
    region = user_pool_id.split("_", 1)[0]
    if not region or "_" not in user_pool_id:
        raise StartupRefused(f"{user_pool_id!r} is not a user pool id (<region>_<id>)")
    return f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"


DEV_BANNER = """
=====================================================================
 LMA local API: DEV AUTH (LMA_LOCAL_AUTH=dev)
 Tokens are minted on this machine with the key in {key}
 by `api_server.py token`. Not Cognito. Loopback and local data only.
=====================================================================
"""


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


async def serve(api: LocalApi, port: int, ready: Callable[[int], None] | None = None) -> None:
    from aiohttp import web  # noqa: PLC0415

    bound = {"port": port}

    def host_names() -> set:
        return {f"127.0.0.1:{bound['port']}", f"localhost:{bound['port']}"}

    runner = web.AppRunner(make_app(api, host_names), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    bound["port"] = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    if ready:
        ready(bound["port"])
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


# ── the command line ────────────────────────────────────────────────────────


def build_api(args: argparse.Namespace, out=print) -> LocalApi:
    import bootstrap_tables  # noqa: PLC0415

    check_bind(args.host)
    bootstrap_tables.require_local_endpoints()
    auth = (args.auth or os.environ.get("LMA_LOCAL_AUTH") or "cognito").strip().lower()
    dev_jwks = None
    user_pool_id = ""
    if auth == "dev":
        import local_auth  # noqa: PLC0415

        key_path = local_auth.default_key_path()
        dev_jwks = local_auth.dev_jwks_document(local_auth.load_or_create_dev_key(key_path))
        issuer, client_ids = local_auth.DEV_ISSUER, [local_auth.DEV_CLIENT_ID]
        print(DEV_BANNER.format(key=key_path), file=sys.stderr)
    elif auth == "cognito":
        pool = args.user_pool_id or os.environ.get("LMA_LOCAL_USER_POOL_ID", "")
        client = args.client_id or os.environ.get("LMA_LOCAL_CLIENT_ID", "")
        if not pool or not client:
            raise StartupRefused(
                "cognito auth needs --user-pool-id and --client-id (or LMA_LOCAL_USER_POOL_ID "
                "and LMA_LOCAL_CLIENT_ID), the stack's user pool and web UI app client; "
                "or set LMA_LOCAL_AUTH=dev to try the API with locally minted tokens"
            )
        issuer, client_ids = cognito_issuer(pool), [client]
        user_pool_id = pool
    else:
        raise StartupRefused(f"--auth must be cognito or dev, not {auth!r}")
    return LocalApi(
        port=args.port,
        prefix=args.prefix,
        auth=auth,
        issuer=issuer,
        client_ids=client_ids,
        allowed_origins=args.allow_origin or list(DEFAULT_ORIGINS),
        dev_jwks=dev_jwks,
        user_pool_id=user_pool_id,
    )


def announce(port: int) -> None:
    print(
        f"LMA local API listening on 127.0.0.1:{port}\n"
        f"  VITE_LMA_API_URL=http://127.0.0.1:{port}\n"
        f"  VITE_LMA_REALTIME_URL=ws://127.0.0.1:{port}/ws\n",
        flush=True,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="The LMA API on this machine (see docs/local-mode.md)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve", help="serve the REST routes and the realtime WebSocket")
    run.add_argument("--host", default="127.0.0.1", help="must be 127.0.0.1")
    run.add_argument("--port", type=int, default=DEFAULT_PORT)
    run.add_argument("--prefix", default=templates.DEFAULT_PREFIX)
    run.add_argument(
        "--auth", choices=("cognito", "dev"), help="default: LMA_LOCAL_AUTH, else cognito"
    )
    run.add_argument("--user-pool-id")
    run.add_argument("--client-id")
    run.add_argument("--allow-origin", action="append", help="a browser origin (repeatable)")
    token = commands.add_parser("token", help="mint a dev ID token (LMA_LOCAL_AUTH=dev only)")
    token.add_argument("--username", required=True)
    token.add_argument("--role", choices=("Admin", "User", "Participant"), default="User")
    token.add_argument("--email")
    token.add_argument("--seconds", type=int, default=3600)
    args = parser.parse_args(argv)

    if args.command == "token":
        import local_auth  # noqa: PLC0415

        key = local_auth.load_or_create_dev_key()
        print(
            local_auth.mint_dev_token(
                key, args.username, args.role, email=args.email, seconds=args.seconds
            )
        )
        return 0

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(name)s %(message)s"
    )
    api = build_api(args)
    try:
        asyncio.run(serve(api, args.port, announce))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
