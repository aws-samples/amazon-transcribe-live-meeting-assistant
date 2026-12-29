#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The server of a local deployment of LMA (``docs/local-deployment.md``).

One process serves, on one port of this machine's loopback address:

* the web UI (the static build, and a ``runtime-config.json`` naming this
  server and the local transcriber);
* the local user's sign-in (``/local/sign-in``, ``/local/refresh``,
  ``/local/sign-out``; ``local_signin``);
* the LMA API: ``POST /op/{field}`` and the realtime WebSocket ``/ws``, by the
  deployed authorizer, dispatcher and realtime handler (``api_server``);
* LMA's MCP server, ``/mcp``, with the MCP API keys the local user creates, by
  the deployed MCP authorizer and server functions (``local_mcp``).

On a second, internal port, reached only by the other containers of the
deployment and never published, it takes the transcriber's and the Virtual
Participant's Kinesis ``PutRecord`` calls (``local_stream``), their calls to
their backend API functions, the Virtual Participant's launch jobs and its
consent evidence images (``local_vp``).

Behind those, it runs the stack's functions in processes of their own
(``workers``): the call event processor, fed in order from the local stream;
the resolver functions the API routes to; the meeting assistant, its
orchestrator and the summary. Tables are in DynamoDB Local; every other AWS
call is answered here or refused (``aws_guard``), except Amazon Bedrock, which
is called with the user's own AWS credentials, or their Amazon Bedrock API key,
when ``LMA_LOCAL_AWS=on``.

On first start it creates the tables, seeds the configuration, and generates
the local user's password and the token-signing key in the state directory.

    python3 scripts/local/local_deployment.py serve
    python3 scripts/local/local_deployment.py password     # print the sign-in password
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import mimetypes
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_guard  # noqa: E402
import local_mcp  # noqa: E402
import templates  # noqa: E402

LOGGER = logging.getLogger("lma.local.deployment")

DEFAULT_PORT = 8787
DEFAULT_INTERNAL_PORT = 8788
STREAM_NAME = "lma-local-call-data"
LOCAL_ACCOUNT = "000000000000"
CALL_EVENT_PROCESSOR = "CallEventProcessorFunction"
MEETING_ASSISTANT = "StrandsMeetingAssistFunction"
#: The backend functions a local deployment runs besides the API's resolvers.
BACKEND_FUNCTIONS = (
    CALL_EVENT_PROCESSOR,
    "AsyncAgentAssistOrchestrator",
    MEETING_ASSISTANT,
    "AsyncTranscriptSummaryOrchestrator",
    "BedrockSummaryLambda",
    "FetchTranscript",
    # The MCP server and its API key authorizer (local_mcp).
    *local_mcp.FUNCTIONS,
    # The meeting consent resolver's check of an evidence image (Amazon Bedrock).
    "ConsentEvidenceVerifierFunction",
)
CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
MEETING_ASSIST_SRC = templates.REPO / "lma-meetingassist-setup-stack" / "src"
LAYERS_DIR = templates.AI_STACK / "source" / "lambda_layers"
SEEDER_DIR = templates.AI_STACK / "source" / "lambda_functions" / "configuration_seeder"

BANNER = """
=====================================================================
 LMA LOCAL DEPLOYMENT: single user, this machine only.
 Sign in at {url} as '{user}' (password: `./lma-local password`).
 Not Amazon Cognito: a local user and a locally generated signing key.
 Data stays in DynamoDB Local on this machine. Amazon Bedrock: {bedrock}.
=====================================================================
"""


class StartupRefused(SystemExit):
    """The server will not start with these settings."""


# ── settings ────────────────────────────────────────────────────────────────


def in_container(markers=CONTAINER_MARKERS) -> bool:
    return any(Path(m).exists() for m in markers)


def check_bind(host: str, environ=os.environ, markers=CONTAINER_MARKERS) -> str:
    """127.0.0.1; or 0.0.0.0 inside a container whose port the compose file
    publishes on the host's 127.0.0.1 only (``LMA_LOCAL_CONTAINER=1``)."""
    try:
        address = str(ipaddress.ip_address(host))
    except ValueError:
        raise StartupRefused(f"refusing to bind {host!r}: not an IP address") from None
    if address == "127.0.0.1":
        return address
    if address == "0.0.0.0" and environ.get("LMA_LOCAL_CONTAINER") == "1" and in_container(markers):
        return address
    raise StartupRefused(
        f"refusing to bind {host}: the local deployment binds 127.0.0.1, or 0.0.0.0 "
        "inside its container (LMA_LOCAL_CONTAINER=1), whose port is published on "
        "127.0.0.1 only"
    )


def local_endpoints(environ=os.environ) -> dict:
    """The data services' local endpoints (DynamoDB Local)."""
    url = (environ.get("AWS_ENDPOINT_URL_DYNAMODB") or "").strip()
    if not url:
        raise StartupRefused("AWS_ENDPOINT_URL_DYNAMODB is not set (DynamoDB Local's URL)")
    if not aws_guard.is_local_endpoint(url):
        raise StartupRefused(f"AWS_ENDPOINT_URL_DYNAMODB={url!r} is not a local endpoint")
    return {"dynamodb": url}


def bedrock_enabled(environ=os.environ) -> bool:
    return (environ.get("LMA_LOCAL_AWS") or "off").strip().lower() in ("on", "true", "1", "yes")


def bedrock_description(enabled: bool, environ=os.environ) -> str:
    """How Amazon Bedrock is reached, for the banner (never the key itself)."""
    if not enabled:
        return "off (LMA_LOCAL_AWS=on to use it)"
    if aws_guard.bedrock_api_key(environ):
        return "on, with your Amazon Bedrock API key"
    return "on, with your AWS credentials"


# ── what the functions run with ─────────────────────────────────────────────


def function_names(prefix: str, region: str, tables: dict, specs: dict) -> dict:
    """Template logical ids and pseudo parameters -> local values."""
    import api_server  # noqa: PLC0415
    from workers import function_arn  # noqa: PLC0415

    names = api_server.local_names(prefix, "https://lma-local.internal/prod", tables, {}, region)
    for name in specs:
        names[name] = name
        names[f"{name}.Arn"] = function_arn(name, region)
    # The resolver stack's outputs, as the AI stack's template reads them.
    for name in specs:
        if name.endswith("Function"):
            names[f"LambdaResolversStack.Outputs.{name}Arn"] = function_arn(name, region)
    names.update(
        {
            "AsyncAgentAssistOrchestratorArn": function_arn("AsyncAgentAssistOrchestrator", region),
            "SkillsTableName": tables.get("SkillsTable", ""),
            "MCPServersTableName": tables.get("MCPServersTable", ""),
            "CallDataStream": STREAM_NAME,
            "CallDataStreamName": STREAM_NAME,
            "CallDataStream.Arn": f"arn:aws:kinesis:{region}:{LOCAL_ACCOUNT}:stream/{STREAM_NAME}",
            "ApiStack.Outputs.PageTokenSecretArn": token_secret_name(prefix),
            "RealtimeStack.Outputs.RealtimeManagementEndpoint": "",
            # The meeting assistant's template parameters.
            "ConfigurationTableName": tables.get("ConfigurationTable", ""),
            "EventSourcingTableName": tables.get("EventSourcingTable", ""),
            "FetchTranscriptFunctionArn": function_arn("FetchTranscript", region),
            "AgentAssistExistingLambdaFunctionArn": function_arn(MEETING_ASSISTANT, region),
            "LMAApiUrl": "https://lma-local.internal/prod",
        }
    )
    return names


#: Settings a local deployment gives its functions over their templates' defaults.
OVERRIDES = {
    "IS_LAMBDA_AGENT_ASSIST_ENABLED": "true",
    "IS_SENTIMENT_ANALYSIS_ENABLED": "false",
    "MEETING_EVENT_BUS_NAME": "",
    "DISCARDED_RECORDS_QUEUE_URL": "",
    "POWERTOOLS_TRACE_DISABLED": "true",
    "POWERTOOLS_METRICS_DISABLED": "true",
    "KB_ID": "",
    "TRANSCRIPT_KB_ID": "",
    "TAVILY_API_KEY_SECRET_ARN": "",
    "BEDROCK_GUARDRAIL_ID": "",
    "BEDROCK_GUARDRAIL_VERSION": "",
    "MCP_SERVERS_TABLE": "",
    "AWS_CONTEXT_AGENT_CONTEXT_ARNS": "",
    "AWS_CONTEXT_USER_ROLE_ARN": "",
    "S3_BUCKET_NAME": "lma-local-recordings",
    "S3_PREFIX": "lma-transcripts/",
    "LOG_LEVEL": "INFO",
}
#: Settings that keep a function's API requests on its pipe to this server.
FORCED = {
    "LMA_API_TRANSPORT": "rest",
    "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": "1024",
}
#: Names a function must not see: they would publish around this server.
UNSET = ("REALTIME_MANAGEMENT_ENDPOINT", "AWS_ENDPOINT_URL")


def worker_specs(names: dict, region: str, environ=os.environ) -> dict:
    """Each function's spec for ``workers.WorkerPool``."""
    from workers import INTERNAL_API_URL  # noqa: PLC0415

    found = templates.functions(extra=BACKEND_FUNCTIONS)
    specs = {}
    for name, spec in found.items():
        environment = {}
        for key, value in (spec.get("environment") or {}).items():
            local = templates.resolve(value, names)
            if local is not None:
                environment[key] = local
        environment.update({k: v for k, v in OVERRIDES.items() if k in environment})
        environment.update(FORCED)
        environment["LMA_API_URL"] = INTERNAL_API_URL
        environment["AWS_REGION"] = region
        environment["AWS_DEFAULT_REGION"] = region
        environment["AWS_LAMBDA_FUNCTION_NAME"] = name
        paths = [str(LAYERS_DIR / layer) for layer in spec.get("layers") or []]
        if name == MEETING_ASSISTANT:
            paths = [str(LAYERS_DIR / "configuration_layer")]
            environment["ENABLE_STREAMING"] = "true"
            environment["LMA_API_INPROCESS_FIELDS"] = ""
        specs[name] = {
            "source": str(spec["source"]),
            "handler": spec["handler"],
            "paths": paths,
            "environment": environment,
            "unset": list(UNSET),
            "timeout": function_timeout(spec.get("timeout"), names),
        }
    return specs


#: Lambda's timeout for a function whose template gives none.
LAMBDA_DEFAULT_TIMEOUT_SECONDS = 3


def function_timeout(value, names: dict) -> int:
    """A function's timeout in seconds, as its template gives it to Lambda: a
    number, or a reference to a parameter's default; Lambda's default otherwise.

    Lambda's default is 3 seconds, so a function added to the local deployment
    from a template that gives it no Timeout (and no Globals one) times out after
    3 seconds here as it would on a stack: give it a Timeout in its template."""
    if isinstance(value, bool):
        return LAMBDA_DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, int):
        return value
    resolved = templates.resolve(value, names) if value is not None else None
    try:
        return int(str(resolved))
    except ValueError:
        return LAMBDA_DEFAULT_TIMEOUT_SECONDS


# ── state ───────────────────────────────────────────────────────────────────


def token_secret_name(prefix: str) -> str:
    """The pagination secret's name, as the API's handlers are given it."""
    import bootstrap_tables  # noqa: PLC0415

    return bootstrap_tables.token_secret_name(prefix)


def load_or_create_secret(state: Path, name: str) -> str:
    path = state / name
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    value = secrets.token_urlsafe(48)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")
    return value


def wait_for_dynamodb(client: Any, seconds: float = 120, sleep=time.sleep) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            client.list_tables(Limit=1)
            return
        except Exception as error:  # noqa: BLE001 - retried until the deadline
            if time.monotonic() > deadline:
                raise StartupRefused(f"DynamoDB Local is not answering: {error}") from None
            sleep(1)


#: The AI features a local deployment turns on over the shipped defaults: those
#: that need nothing from AWS but Amazon Bedrock. (The meeting assistant, its
#: wake phrase, the summary, speaker naming and the agenda are on by default.)
AI_FEATURES = {
    "meeting_assist": {
        "guidance": {"defaultEnabled": True},
        "whiteboards": {"defaultEnabled": True},
    }
}
#: Meeting consent, on in a local deployment: participants are told the meeting
#: is recorded and transcribed, and an objection stops it (the "Internal
#: meetings - notify participants" preset's mode). The Configuration page
#: changes it, and a change is kept across restarts.
LOCAL_CONSENT = {"meeting_consent": {"mode": "notify"}}


def seed_configuration(table: str, *, asr_local: bool, out=print) -> str:
    """Seed the configuration table as the stack's seeder does, with the local
    deployment's choices laid over the shipped defaults: no recording (there is
    no local object store), the AI features of ``AI_FEATURES`` on, meeting
    consent in notify mode and, with the local ASR engine, meetings on it."""
    for path in (str(LAYERS_DIR / "configuration_layer"), str(SEEDER_DIR)):
        if path not in sys.path:
            sys.path.insert(0, path)
    import lambda_function as seeder  # noqa: PLC0415  # pylint: disable=import-error
    from lma_config import ConfigurationStore  # noqa: PLC0415  # pylint: disable=import-error

    store = ConfigurationStore(table)
    custom = {
        "recording": {
            "recordAudio": False,
            "recordScreenVideo": False,
            "recordVpMeetingVideo": False,
        },
        **json.loads(json.dumps(AI_FEATURES)),
    }
    if asr_local:
        # The Virtual Participant's meetings too: its container streams to the
        # local engine (docs/local-deployment.md#virtual-participant).
        custom["asr_engine"] = {
            "streamingEngineMicrovm": True,
            "virtualParticipantEngineMicrovm": True,
        }
    custom.update(LOCAL_CONSENT)
    outcome = seeder.seed(
        store,
        domain="default",
        parameter_values={},
        deployment_settings={"AsrEngineAvailable": "true" if asr_local else "false"},
        custom_sections=custom,
    )
    try:
        outcome["ProfileFormat"] = seeder.settle_profiles(store, seeder._adoption_outcomes(outcome))  # noqa: SLF001
    except Exception:  # noqa: BLE001 - as the stack's seeder, the next start tries again
        LOGGER.warning("could not settle the configuration profiles now", exc_info=True)
    out(f"configuration {table}: {outcome}")
    return str(outcome)


# ── the server ──────────────────────────────────────────────────────────────


class Deployment:
    """Everything the server runs (see the module docstring)."""

    def __init__(self, args: argparse.Namespace, environ=os.environ) -> None:
        import boto3  # noqa: PLC0415

        self.args = args
        self.region = environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION") or "us-east-1"
        # botocore reads AWS_DEFAULT_REGION; Lambda sets both.
        environ.setdefault("AWS_REGION", self.region)
        environ.setdefault("AWS_DEFAULT_REGION", self.region)
        self.prefix = args.prefix
        self.state = Path(args.state)
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.browser_port = args.browser_port or args.port
        self.bedrock = bedrock_enabled(environ)
        self.asr_local = (environ.get("LMA_LOCAL_SPEECH") or "asr").strip().lower() == "asr"
        self.transcriber_url = environ.get(
            "LMA_LOCAL_TRANSCRIBER_URL", "ws://127.0.0.1:8081/api/v1/ws"
        )
        self.token_secret = load_or_create_secret(self.state, "api-token-secret")
        from local_objects import LocalObjectStore  # noqa: PLC0415

        self.objects = LocalObjectStore(self.state / "objects")
        endpoints = local_endpoints(environ)
        from local_stream import StreamQueue  # noqa: PLC0415
        from workers import WorkerPool  # noqa: PLC0415

        self.stream = StreamQueue(self._consume, stream_name=STREAM_NAME, region=self.region)
        self.pool: Any = None
        aws_guard.install(
            local_endpoints=endpoints,
            handlers=self._server_handlers(),
            real_services=aws_guard.AI_SERVICES if self.bedrock else frozenset(),
            region=self.region,
        )
        dynamodb = boto3.client("dynamodb", region_name=self.region)
        wait_for_dynamodb(dynamodb)
        import bootstrap_tables  # noqa: PLC0415

        self.tables = bootstrap_tables.create_tables(dynamodb, self.prefix, out=LOGGER.info)
        seed_configuration(
            self.tables["ConfigurationTable"], asr_local=self.asr_local, out=LOGGER.info
        )

        import local_signin  # noqa: PLC0415

        self.signin = local_signin.LocalSignIn(self.state, username=args.username)
        self.signin.publish_jwks(Path(args.public_dir) if args.public_dir else None)

        specs = worker_specs({}, self.region)
        names = function_names(self.prefix, self.region, self.tables, specs)
        specs = worker_specs(names, self.region)
        for spec in specs.values():
            spec["local_tokens"] = {"issuer": local_signin.ISSUER, "jwks": self.signin.jwks}
        local_mcp.configure(
            specs,
            web_url=f"http://127.0.0.1:{self.browser_port}",
            user={
                "username": self.signin.username,
                "sub": self.signin.sub,
                "email": self.signin.email,
                "groups": ["Admin"],
            },
        )
        self.pool = WorkerPool(
            specs,
            services={
                "api": self._serve_api,
                "kinesis": lambda _caller, arguments: self.stream.put(arguments["Records"]),
                "secret": lambda _caller, arguments: self._secret(arguments.get("SecretId", "")),
                "s3": self._serve_s3,
            },
            guard={
                "local_endpoints": endpoints,
                "real_services": sorted(aws_guard.AI_SERVICES) if self.bedrock else [],
                "region": self.region,
            },
            region=self.region,
        )
        import api_server  # noqa: PLC0415
        from workers import WorkerInvoker  # noqa: PLC0415

        origins = [
            f"http://127.0.0.1:{self.browser_port}",
            f"http://localhost:{self.browser_port}",
        ]
        self.api = api_server.LocalApi(
            port=args.port,
            prefix=self.prefix,
            auth="local",
            issuer=local_signin.ISSUER,
            client_ids=[local_signin.CLIENT_ID],
            allowed_origins=origins,
            dev_jwks=self.signin.jwks,
            invoker=WorkerInvoker(self.pool),
            names=names,
        )
        import local_vp  # noqa: PLC0415

        self.vp = local_vp.install(self, environ)
        self.stream.start()

    # The boto3 operations this process answers itself.
    def _server_handlers(self) -> dict:
        def invoke(params: dict) -> dict:
            from workers import child_handlers  # noqa: PLC0415

            class _Direct:
                def call(inner, kind, arguments, timeout=None):  # noqa: N805, ANN001
                    return self.pool.serve("server", kind, arguments)

            return child_handlers(_Direct(), self.region)[("lambda", "Invoke")](params)

        def put_record(params: dict) -> dict:
            data = params.get("Data") or b""
            (sequence,) = self.stream.put(
                [
                    {
                        "Data": data if isinstance(data, bytes) else str(data).encode(),
                        "PartitionKey": params.get("PartitionKey", ""),
                    }
                ]
            )
            return {"ShardId": "shardId-000000000000", "SequenceNumber": sequence}

        return {
            **self.objects.handlers(),
            ("lambda", "Invoke"): invoke,
            ("kinesis", "PutRecord"): put_record,
            ("secretsmanager", "GetSecretValue"): lambda p: {
                "Name": p.get("SecretId", ""),
                "SecretString": self._secret(p.get("SecretId", "")),
            },
            ("sts", "GetCallerIdentity"): lambda _p: {
                "UserId": "lma-local-backend",
                "Account": LOCAL_ACCOUNT,
                "Arn": f"arn:aws:sts::{LOCAL_ACCOUNT}:assumed-role/lma-local-backend/local",
            },
        }

    def _secret(self, secret_id: str) -> str:
        if secret_id.endswith(token_secret_name(self.prefix)) or secret_id == token_secret_name(
            self.prefix
        ):
            return self.token_secret
        raise KeyError(f"no local secret {secret_id}")

    def _serve_s3(self, _caller: str, arguments: dict) -> dict:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        handler = self.objects.handlers()[("s3", arguments["operation"])]
        try:
            response = handler(dict(arguments["params"]))
        except ClientError as error:
            return {
                "ok": False,
                "code": error.response["Error"]["Code"],
                "message": error.response["Error"]["Message"],
                "status": error.response["ResponseMetadata"]["HTTPStatusCode"],
            }
        except (KeyError, ValueError) as error:
            return {"ok": False, "code": "InvalidRequest", "message": str(error), "status": 400}
        if "Body" in response:
            response = dict(response)
            response["_body"] = response.pop("Body").read()
        return {"ok": True, "response": response}

    def _serve_api(self, _caller: str, arguments: dict) -> dict:
        status, _headers, body = self.api.serve_backend(
            arguments["field"], arguments.get("body") or b""
        )
        return {"status": status, "body": body}

    def _consume(self, event: dict) -> Any:
        return self.pool.invoke(CALL_EVENT_PROCESSOR, event)

    # ── what the browser reads ──────────────────────────────────────────────

    def host_names(self) -> set:
        ports = {self.browser_port, self.args.port}
        return {f"{host}:{port}" for host in ("127.0.0.1", "localhost") for port in ports}

    def runtime_config(self, host: str) -> dict:
        """The web UI's runtime-config.json for a page loaded from ``host``."""
        origin = f"http://{host}"
        settings = {
            "WSEndpoint": self.transcriber_url,
            "StackName": "LMA local",
            "Version": (templates.REPO / "VERSION").read_text(encoding="utf-8").strip()
            if (templates.REPO / "VERSION").exists()
            else "local",
            "recordingDisclaimer": "This local deployment does not record meeting audio.",
            "AsrEngineAvailable": "true" if self.asr_local else "false",
            "IsSentimentAnalysisEnabled": "false",
            "ShouldUseTranscriptKnowledgeBase": "false",
            "VoiceEnrollmentAvailable": "false",
            # Only when vp containers run (local_vp).
            **(
                {"VPLaunchType": "LOCAL"}
                if getattr(getattr(self, "vp", None), "launcher", None) and self.vp.launcher.enabled
                else {}
            ),
        }
        return {
            "VITE_LMA_LOCAL_MODE": "true",
            "VITE_LMA_LOCAL_SIGNIN_URL": f"{origin}/local",
            "VITE_LMA_LOCAL_SETTINGS": json.dumps(settings),
            "VITE_LMA_API_URL": origin,
            "VITE_LMA_REALTIME_URL": f"ws://{host}/ws",
            "VITE_LMA_REALTIME_MODE": "websocket",
            "VITE_AWS_REGION": self.region,
            "VITE_ENABLE_AGENT_ASSIST": "true",
            "VITE_AGENT_ASSIST_MODE": "STRANDS_BEDROCK",
            "VITE_SHOULD_HIDE_SIGN_UP": "true",
            # The MCP server, with API keys only (local_mcp).
            "VITE_ENABLE_MCP_SERVER": "true",
            "VITE_MCP_SERVER_API_KEY_ENDPOINT": f"{origin}/{local_mcp.STAGE}",
        }

    def banner(self) -> str:
        return BANNER.format(
            url=f"http://127.0.0.1:{self.browser_port}",
            user=self.signin.username,
            bedrock=bedrock_description(self.bedrock),
        )

    def stop(self) -> None:
        self.stream.stop()
        if self.pool is not None:
            self.pool.stop()


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def make_public_app(deployment: Deployment) -> Any:
    """The browser-facing app: the UI, sign-in and the API."""
    import api_server  # noqa: PLC0415
    from aiohttp import web  # noqa: PLC0415
    from local_signin import SignInRefused  # noqa: PLC0415

    app = api_server.make_app(deployment.api, deployment.host_names, iam_route=False)
    ui_dir = Path(deployment.args.ui_dir).resolve() if deployment.args.ui_dir else None

    def refused(request: Any) -> Any:
        if request.headers.get("Host", "") not in deployment.host_names():
            return web.Response(status=421, text="Misdirected request")
        origin = request.headers.get("Origin")
        if origin is not None and origin not in deployment.api.allowed_origins:
            return web.Response(status=403, text="Origin not allowed")
        return None

    def no_store(response: Any) -> Any:
        response.headers["Cache-Control"] = "no-store"
        response.headers.update(SECURITY_HEADERS)
        return response

    async def runtime_config(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        return no_store(web.json_response(deployment.runtime_config(request.headers["Host"])))

    async def read_json(request: Any) -> dict:
        if request.content_type != "application/json":
            raise SignInRefused("Send JSON.", status=415)
        try:
            body = await request.json()
        except ValueError:
            raise SignInRefused("Send JSON.", status=400) from None
        if not isinstance(body, dict):
            raise SignInRefused("Send a JSON object.", status=400)
        return body

    def signin_route(work):
        async def route(request: Any) -> Any:
            stop = refused(request)
            if stop:
                return stop
            # A browser always sends Origin on a POST; a page on another site
            # cannot make one from an allowed origin.
            if request.headers.get("Origin") is None and request.headers.get("Sec-Fetch-Site"):
                return web.Response(status=403, text="Origin required")
            try:
                body = await read_json(request)
                answer = work(body)
            except SignInRefused as refusal:
                return no_store(
                    web.json_response({"message": refusal.reason}, status=refusal.status)
                )
            return no_store(web.json_response(answer))

        return route

    def sign_out(body: dict) -> dict:
        deployment.signin.sign_out(str(body.get("refreshToken") or ""))
        return {"signedOut": True}

    async def health(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        return no_store(
            web.json_response(
                {
                    "status": "ok",
                    "bedrock": deployment.bedrock,
                    "speech": "asr" if deployment.asr_local else "transcribe",
                    "stream": {
                        "pending": deployment.stream.pending(),
                        "delivered": deployment.stream.delivered,
                        "dropped": deployment.stream.dropped,
                    },
                }
            )
        )

    async def static(request: Any) -> Any:
        stop = refused(request)
        if stop:
            return stop
        if ui_dir is None:
            return web.Response(status=404, text="No web UI build is configured (--ui-dir)")
        relative = request.match_info.get("path", "")
        candidate = (ui_dir / relative).resolve() if relative else ui_dir / "index.html"
        if not str(candidate).startswith(str(ui_dir) + os.sep):
            return web.Response(status=404)
        if not candidate.is_file():
            # The UI routes in the browser: any other path is the app.
            candidate = ui_dir / "index.html"
        response = web.FileResponse(candidate)
        response.headers.update(SECURITY_HEADERS)
        if candidate.name == "index.html":
            response.headers["Cache-Control"] = "no-store"
        return response

    app.router.add_get("/runtime-config.json", runtime_config)
    app.router.add_post(
        "/local/sign-in",
        signin_route(
            lambda b: deployment.signin.sign_in(
                str(b.get("username") or ""), str(b.get("password") or "")
            )
        ),
    )
    app.router.add_post(
        "/local/refresh",
        signin_route(lambda b: deployment.signin.refresh(str(b.get("refreshToken") or ""))),
    )
    app.router.add_post("/local/sign-out", signin_route(sign_out))
    app.router.add_get("/local/health", health)
    # Before the web UI's catch-all route.
    local_mcp.add_routes(app, deployment, refused, SECURITY_HEADERS)
    import local_vp  # noqa: PLC0415

    # Consent evidence images, by the links the meeting page is given (local_vp).
    local_vp.add_public_routes(app, deployment.vp.links, deployment.host_names)
    app.router.add_get("/", static)
    app.router.add_get("/{path:.*}", static)
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("application/javascript", ".mjs")
    return app


def make_internal_app(deployment: Deployment) -> Any:
    """The containers-only app: the call data stream's Kinesis endpoint, and
    the backend containers' endpoint (``local_vp``)."""
    from aiohttp import web  # noqa: PLC0415
    from local_stream import JSON_CONTENT_TYPE, kinesis_response  # noqa: PLC0415

    async def kinesis(request: Any) -> Any:
        if request.headers.get("Origin") is not None:
            return web.Response(status=403, text="Not for browsers")
        status, answer = kinesis_response(
            deployment.stream, request.headers.get("X-Amz-Target", ""), await request.read()
        )
        return web.Response(
            status=status, text=json.dumps(answer), content_type=JSON_CONTENT_TYPE.split(";")[0]
        )

    async def health(_request: Any) -> Any:
        return web.json_response({"status": "ok"})

    # Up to a consent evidence image (local_vp.MAX_EVIDENCE_BYTES).
    app = web.Application(client_max_size=9 * 1024 * 1024)
    app.router.add_post("/", kinesis)
    app.router.add_get("/health", health)
    import local_vp  # noqa: PLC0415

    # The backends' API function, evidence images and launch jobs (local_vp).
    local_vp.add_routes(app, deployment.vp.endpoint, local_vp.SERVER_HOST)
    return app


async def serve(deployment: Deployment, host: str, port: int, internal_port: int) -> None:
    from aiohttp import web  # noqa: PLC0415

    public = web.AppRunner(make_public_app(deployment), access_log=None)
    internal = web.AppRunner(make_internal_app(deployment), access_log=None)
    await public.setup()
    await internal.setup()
    await web.TCPSite(public, host, port).start()
    await web.TCPSite(internal, host, internal_port).start()
    print(deployment.banner(), file=sys.stderr, flush=True)
    LOGGER.info("serving on %s:%s (internal %s:%s)", host, port, host, internal_port)
    try:
        await asyncio.Event().wait()
    finally:
        await public.cleanup()
        await internal.cleanup()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="The server of a local deployment of LMA")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve")
    run.add_argument("--host", default=os.environ.get("LMA_LOCAL_BIND", "127.0.0.1"))
    run.add_argument(
        "--port", type=int, default=int(os.environ.get("LMA_LOCAL_PORT", DEFAULT_PORT))
    )
    run.add_argument(
        "--browser-port",
        type=int,
        default=int(os.environ.get("LMA_LOCAL_BROWSER_PORT", "0") or 0),
        help="the port the browser uses, when a container publishes --port as another",
    )
    run.add_argument(
        "--internal-port",
        type=int,
        default=int(os.environ.get("LMA_LOCAL_INTERNAL_PORT", DEFAULT_INTERNAL_PORT)),
    )
    run.add_argument(
        "--prefix", default=os.environ.get("LMA_LOCAL_PREFIX", templates.DEFAULT_PREFIX)
    )
    run.add_argument(
        "--state",
        default=os.environ.get("LMA_LOCAL_STATE", str(Path.home() / ".lma-local" / "state")),
    )
    run.add_argument("--ui-dir", default=os.environ.get("LMA_LOCAL_UI_DIR", ""))
    run.add_argument(
        "--public-dir",
        default=os.environ.get("LMA_LOCAL_PUBLIC_DIR", ""),
        help="where to write jwks.json for the transcriber (default: the state directory)",
    )
    run.add_argument("--username", default=os.environ.get("LMA_LOCAL_USERNAME", "admin"))
    show = commands.add_parser("password", help="print the local user's sign-in password")
    show.add_argument(
        "--state",
        default=os.environ.get("LMA_LOCAL_STATE", str(Path.home() / ".lma-local" / "state")),
    )
    args = parser.parse_args(argv)

    if args.command == "password":
        import local_signin  # noqa: PLC0415

        print(local_signin.load_or_create_password(Path(args.state)))
        return 0

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(name)s %(message)s"
    )
    # An Amazon Bedrock API key in the environment never reaches the log.
    aws_guard.redact_logs()
    host = check_bind(args.host)
    deployment = Deployment(args)
    try:
        asyncio.run(serve(deployment, host, args.port, args.internal_port))
    except KeyboardInterrupt:
        pass
    finally:
        deployment.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
