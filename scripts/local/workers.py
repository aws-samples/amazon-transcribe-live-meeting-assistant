# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The stack's Lambda functions, each in a process of its own.

A local deployment runs the functions a meeting needs (the call event
processor, the resolvers the API routes to, the meeting assistant and its
orchestrator, the summary) on this machine. As on Lambda, each function gets
a process of its own, started on its first invocation, with the environment
its template gives it and its handler imported once. One invocation runs at a
time in each process. An invocation of a function whose processes are all
busy gets another process, as Lambda starts another execution environment, up
to ``MAX_ENVIRONMENTS``: a function that calls the LMA API for a field it
serves itself (a whiteboard run creating the meeting's whiteboard) is then
answered by a second process instead of waiting for its own.

The process reaches the rest of the deployment only through the pipe to the
server that started it (``WorkerPool``). Its boto3 calls are routed by
``aws_guard``: Lambda ``Invoke``, Kinesis ``PutRecord(s)``, Secrets Manager
``GetSecretValue``, STS ``GetCallerIdentity`` and the Virtual Participant
launch calls (Step Functions ``StartExecution``, ECS ``StopTask`` and
``DescribeTasks``, Scheduler ``DeleteSchedule``) are answered by the server;
DynamoDB goes to the local tables; Amazon Bedrock goes to AWS when the user
allowed it; anything else is refused. Its LMA API requests
(``lma_api_client``, ``LMA_API_URL``) are carried over the pipe to the
server's IAM route handler as the function's backend identity: the pipe is
the credential, as the function's IAM role is on a stack.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import itertools
import json
import logging
import multiprocessing
import os
import sys
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping

LOGGER = logging.getLogger("lma.local.workers")

#: What ``LMA_API_URL`` is set to in a function's process. Never contacted:
#: requests under it are carried over the pipe (``.internal`` is reserved for
#: private use, so the name cannot resolve to anything else).
INTERNAL_API_URL = "https://lma-local.internal/prod"
LOCAL_ACCOUNT = "000000000000"
DEFAULT_TIMEOUT_SECONDS = 900
#: The most processes (execution environments) one function has at a time. A
#: further invocation waits for one of them to finish its invocation.
MAX_ENVIRONMENTS = 4
#: The S3 operations a function's process hands to the server (``local_objects``).
S3_OPERATIONS = ("PutObject", "GetObject", "HeadObject", "DeleteObject", "ListObjectsV2")
#: The Virtual Participant launch operations a function's process hands to the
#: server (``local_vp``), which takes them from the Virtual Participant Manager only.
VP_OPERATIONS = (
    ("stepfunctions", "StartExecution"),
    ("ecs", "StopTask"),
    ("ecs", "DescribeTasks"),
    ("scheduler", "DeleteSchedule"),
)


class FunctionFailed(Exception):
    """The handler raised: ``error_type`` and ``message`` as Lambda reports them."""

    def __init__(self, error_type: str, message: str, trace: str = "") -> None:
        super().__init__(f"{error_type}: {message}")
        self.error_type = error_type
        self.message = message
        self.trace = trace


def function_name_of(name_or_arn: str) -> str:
    """``arn:aws:lambda:<region>:<account>:function:<name>[:<qualifier>]``,
    ``<account>:function:<name>`` or a bare name -> ``<name>``."""
    text = str(name_or_arn or "")
    if ":function:" in text:
        text = text.split(":function:", 1)[1]
    return text.split(":", 1)[0]


def function_arn(name: str, region: str) -> str:
    return f"arn:aws:lambda:{region}:{LOCAL_ACCOUNT}:function:{name}"


# ── the function's process ──────────────────────────────────────────────────


class _ChildChannel:
    """The function's end of the pipe: invocations in, calls to the server out."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.send_lock = threading.Lock()
        self.ids = itertools.count(1)
        self.pending: dict = {}
        self.invocations: list = []
        self.ready = threading.Condition()
        self.closed = False
        threading.Thread(target=self._read, name="lma-local-pipe", daemon=True).start()

    def _read(self) -> None:
        while True:
            try:
                message = self.connection.recv()
            except (EOFError, OSError):
                with self.ready:
                    self.closed = True
                    self.ready.notify_all()
                for future in list(self.pending.values()):
                    future.set_exception(ConnectionError("the server closed the pipe"))
                return
            kind = message[0]
            if kind == "reply":
                _, call_id, ok, value = message
                future = self.pending.pop(call_id, None)
                if future is not None:
                    if ok:
                        future.set_result(value)
                    else:
                        future.set_exception(RuntimeError(value))
            elif kind == "invoke":
                with self.ready:
                    self.invocations.append(message)
                    self.ready.notify_all()

    def send(self, message: tuple) -> None:
        with self.send_lock:
            self.connection.send(message)

    def call(self, kind: str, arguments: dict, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Any:
        call_id = next(self.ids)
        future: Future = Future()
        self.pending[call_id] = future
        self.send(("call", call_id, kind, arguments))
        return future.result(timeout=timeout)

    def next_invocation(self) -> tuple | None:
        with self.ready:
            while not self.invocations and not self.closed:
                self.ready.wait()
            return self.invocations.pop(0) if self.invocations else None


class LocalContext:
    """The part of Lambda's context object the functions read."""

    def __init__(self, function: str, region: str, timeout: int) -> None:
        import time  # noqa: PLC0415

        self.function_name = function
        self.invoked_function_arn = function_arn(function, region)
        self.aws_request_id = "local"
        self.memory_limit_in_mb = 1024
        self.log_group_name = f"/local/{function}"
        self.log_stream_name = "local"
        self._deadline = time.monotonic() + timeout

    def get_remaining_time_in_millis(self) -> int:
        import time  # noqa: PLC0415

        return max(0, int((self._deadline - time.monotonic()) * 1000))


def _streaming_body(data: bytes) -> Any:
    from botocore.response import StreamingBody  # noqa: PLC0415

    return StreamingBody(io.BytesIO(data), len(data))


def child_handlers(channel: Any, region: str) -> dict:
    """The boto3 operations a function's process hands to the server."""

    def invoke(params: dict) -> dict:
        payload = params.get("Payload") or b"{}"
        if hasattr(payload, "read"):
            payload = payload.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        answer = channel.call(
            "invoke",
            {
                "FunctionName": params.get("FunctionName", ""),
                "InvocationType": params.get("InvocationType") or "RequestResponse",
                "Payload": payload,
            },
        )
        response = {"StatusCode": answer["StatusCode"]}
        if "Payload" in answer:
            response["Payload"] = _streaming_body(answer["Payload"])
        if answer.get("FunctionError"):
            response["FunctionError"] = answer["FunctionError"]
        return response

    def put_record(params: dict) -> dict:
        answer = channel.call(
            "kinesis",
            {
                "StreamName": params.get("StreamName") or params.get("StreamARN") or "",
                "Records": [
                    {
                        "Data": _as_bytes(params.get("Data")),
                        "PartitionKey": params.get("PartitionKey", ""),
                    }
                ],
            },
        )
        return {"ShardId": "shardId-000000000000", "SequenceNumber": answer[0]}

    def put_records(params: dict) -> dict:
        records = [
            {"Data": _as_bytes(r.get("Data")), "PartitionKey": r.get("PartitionKey", "")}
            for r in params.get("Records") or []
        ]
        answer = channel.call(
            "kinesis",
            {
                "StreamName": params.get("StreamName") or params.get("StreamARN") or "",
                "Records": records,
            },
        )
        return {
            "FailedRecordCount": 0,
            "Records": [{"ShardId": "shardId-000000000000", "SequenceNumber": s} for s in answer],
        }

    def get_secret_value(params: dict) -> dict:
        value = channel.call("secret", {"SecretId": params.get("SecretId", "")})
        return {"Name": params.get("SecretId", ""), "SecretString": value}

    def caller_identity(_params: dict) -> dict:
        return {
            "UserId": "lma-local-backend",
            "Account": LOCAL_ACCOUNT,
            "Arn": f"arn:aws:sts::{LOCAL_ACCOUNT}:assumed-role/lma-local-backend/local",
        }

    def s3(operation: str) -> Callable[[dict], dict]:
        def call(params: dict) -> dict:
            body = params.get("Body")
            if hasattr(body, "read"):
                params["Body"] = body.read()
            answer = channel.call("s3", {"operation": operation, "params": params})
            if not answer["ok"]:
                from botocore.exceptions import ClientError  # noqa: PLC0415

                raise ClientError(
                    {
                        "Error": {"Code": answer["code"], "Message": answer["message"]},
                        "ResponseMetadata": {"HTTPStatusCode": answer["status"]},
                    },
                    operation,
                )
            response = dict(answer["response"])
            if "_body" in response:
                response["Body"] = _streaming_body(response.pop("_body"))
            return response

        return call

    def virtual_participants(service: str, operation: str) -> Callable[[dict], dict]:
        # The launcher state machine, ECS and EventBridge Scheduler, as the
        # Virtual Participant Manager calls them (local_vp.LocalVpLauncher).
        def call(params: dict) -> dict:
            return channel.call("vp", {"operation": f"{service}.{operation}", "params": params})

        return call

    return {
        **{("s3", op): s3(op) for op in S3_OPERATIONS},
        **{key: virtual_participants(*key) for key in VP_OPERATIONS},
        ("lambda", "Invoke"): invoke,
        ("kinesis", "PutRecord"): put_record,
        ("kinesis", "PutRecords"): put_records,
        ("secretsmanager", "GetSecretValue"): get_secret_value,
        ("sts", "GetCallerIdentity"): caller_identity,
    }


def json_default(value: Any) -> Any:
    """How a function's result is serialised, as Lambda's runtime and the API's
    dispatcher do: DynamoDB numbers as numbers, sets as sorted lists."""
    from decimal import Decimal  # noqa: PLC0415

    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return str(value)


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8")


def _carry_api_requests(channel: Any) -> None:
    """``lma_api_client`` requests to ``INTERNAL_API_URL`` go over the pipe."""
    try:
        import lma_api_client  # noqa: PLC0415
    except ImportError:
        return
    original = lma_api_client._urllib3_send  # noqa: SLF001 - the client's sending seam
    prefix = INTERNAL_API_URL + "/iam/op/"

    def send(method: str, url: str, body: bytes, headers: dict, timeout: float) -> tuple:
        if not url.startswith(prefix):
            return original(method, url, body, headers, timeout)
        answer = channel.call(
            "api", {"field": url[len(prefix) :], "body": body or b""}, timeout=timeout + 5
        )
        return answer["status"], answer["body"]

    lma_api_client._urllib3_send = send  # noqa: SLF001

    # Nothing to sign for the pipe: the function needs no AWS credentials to
    # reach the API, as with Bedrock off it has none.
    signer = lma_api_client._Signer  # noqa: SLF001
    original_headers = signer.headers

    def headers(self, service: str, region: str, url: str, body: bytes) -> dict:
        if url.startswith(INTERNAL_API_URL + "/"):
            return {"Content-Type": "application/json"}
        return original_headers(self, service, region, url, body)

    signer.headers = headers


def verify_local_tokens(local_tokens: Mapping[str, Any] | None) -> None:
    """Check the local user's access tokens where a function checks Cognito's.

    The call event processor reads a meeting event's owner from its access
    token, verified with the user pool's published keys
    (``eventprocessor_utils.verify_cognito_token``). A local deployment has no
    user pool: its tokens are signed with the local key, so the function is
    given that key (``{"issuer", "jwks"}``) instead, and fetches nothing.
    """
    module = sys.modules.get("eventprocessor_utils.eventprocessor")
    if module is None or not local_tokens:
        return
    import jwt  # noqa: PLC0415

    keys = {key["kid"]: jwt.PyJWK.from_dict(key) for key in local_tokens["jwks"]["keys"]}
    issuer = local_tokens["issuer"]

    def verify(token: str) -> dict | None:
        try:
            key = keys.get(jwt.get_unverified_header(token).get("kid"))
            if key is None:
                return None
            return jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=issuer,
                options={"verify_exp": True, "verify_iss": True, "verify_aud": False},
            )
        except jwt.exceptions.InvalidTokenError:
            return None

    module.verify_cognito_token = verify


def import_handler(spec: Mapping[str, Any]) -> Callable:
    """``<source>/<module>.py``'s handler, with the source directory, its
    layers and any extra paths at the front of ``sys.path``."""
    source = Path(spec["source"])
    for path in reversed([str(source), *spec.get("paths", [])]):
        if path not in sys.path:
            sys.path.insert(0, path)
    module_name, _, attribute = str(spec.get("handler") or "index.handler").rpartition(".")
    path = source / (module_name.replace(".", "/") + ".py")
    module_spec = importlib.util.spec_from_file_location(module_name, path)
    if module_spec is None or module_spec.loader is None:
        raise ImportError(f"no module at {path}")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_name] = module
    module_spec.loader.exec_module(module)
    return getattr(module, attribute)


def child_main(connection: Any, spec: dict, guard: dict) -> None:
    """The entry point of a function's process."""
    import aws_guard  # noqa: PLC0415

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format=f"%(levelname)s [{spec['id']}] %(name)s %(message)s",
    )
    aws_guard.redact_logs()
    for name in spec.get("unset", []):
        os.environ.pop(name, None)
    os.environ.update({k: str(v) for k, v in spec["environment"].items()})
    channel = _ChildChannel(connection)
    region = guard.get("region", "us-east-1")
    import local_mcp  # noqa: PLC0415

    aws_guard.install(
        local_endpoints=guard["local_endpoints"],
        # The local user's Cognito record, for the functions that read it (local_mcp).
        handlers={
            **child_handlers(channel, region),
            **local_mcp.cognito_handlers(spec.get("local_user")),
        },
        real_services=frozenset(guard.get("real_services", [])),
        region=region,
    )
    handler: Callable | None = None
    import_error = ""
    try:
        handler = import_handler(spec)
        _carry_api_requests(channel)
        verify_local_tokens(spec.get("local_tokens"))
    except Exception:  # noqa: BLE001 - reported on every invocation
        import_error = traceback.format_exc()
        logging.getLogger("lma.local.workers").error(
            "%s cannot run in the local deployment:\n%s", spec["id"], import_error
        )
    timeout = int(spec.get("timeout") or DEFAULT_TIMEOUT_SECONDS)
    while True:
        message = channel.next_invocation()
        if message is None:
            return
        _, invocation_id, event = message
        if handler is None:
            channel.send(("result", invocation_id, False, ("ImportError", import_error, "")))
            continue
        try:
            result = handler(event, LocalContext(spec["id"], region, timeout))
            channel.send(
                (
                    "result",
                    invocation_id,
                    True,
                    json.loads(json.dumps(result, default=json_default)),
                )
            )
        except Exception as error:  # noqa: BLE001 - reported as Lambda reports it
            channel.send(
                (
                    "result",
                    invocation_id,
                    False,
                    (type(error).__name__, str(error), traceback.format_exc()),
                )
            )


# ── the server's side ───────────────────────────────────────────────────────


class _Worker:
    def __init__(self, spec: dict, pool: "WorkerPool") -> None:
        self.spec = spec
        self.pool = pool
        self.lock = threading.Lock()
        self.process: Any = None
        self.connection: Any = None
        self.send_lock = threading.Lock()
        self.ids = itertools.count(1)
        self.pending: dict = {}

    def _start(self) -> None:
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=True)
        self.process = context.Process(
            target=child_main,
            args=(child, self.spec, self.pool.guard),
            name=f"lma-local-{self.spec['id']}",
            daemon=True,
        )
        self.process.start()
        child.close()
        self.connection = parent
        # Each process gets its own dict of waiting invocations, and its reader
        # only settles those: a previous process's late EOF cannot fail
        # invocations sent to this one.
        self.pending = {}
        threading.Thread(target=self._read, args=(parent, self.pending), daemon=True).start()
        LOGGER.info("started %s (pid %s)", self.spec["id"], self.process.pid)

    def _read(self, connection: Any, pending: dict) -> None:
        while True:
            try:
                message = connection.recv()
            except (EOFError, OSError):
                for future in list(pending.values()):
                    if not future.done():
                        future.set_exception(
                            FunctionFailed("Runtime.ExitError", f"{self.spec['id']} exited")
                        )
                return
            kind = message[0]
            if kind == "result":
                _, invocation_id, ok, value = message
                future = pending.pop(invocation_id, None)
                if future is not None:
                    if ok:
                        future.set_result(value)
                    else:
                        future.set_exception(FunctionFailed(*value))
            elif kind == "call":
                _, call_id, call_kind, arguments = message
                self.pool.executor.submit(self._serve, connection, call_id, call_kind, arguments)

    def _serve(self, connection: Any, call_id: int, kind: str, arguments: dict) -> None:
        try:
            reply = ("reply", call_id, True, self.pool.serve(self.spec["id"], kind, arguments))
        except Exception as error:  # noqa: BLE001 - the function sees it as its call failing
            LOGGER.exception("%s: %s call failed", self.spec["id"], kind)
            reply = ("reply", call_id, False, f"{type(error).__name__}: {error}")
        with self.send_lock:
            try:
                connection.send(reply)
            except OSError:
                pass

    def invoke(self, event: Any, timeout: float) -> Any:
        with self.lock:
            if self.process is None or not self.process.is_alive():
                self._start()
            invocation_id = next(self.ids)
            future: Future = Future()
            self.pending[invocation_id] = future
            with self.send_lock:
                self.connection.send(("invoke", invocation_id, event))
            try:
                return future.result(timeout=timeout)
            except TimeoutError:
                LOGGER.error("%s timed out after %ss; restarting it", self.spec["id"], timeout)
                self.stop()
                raise FunctionFailed(
                    "Sandbox.Timedout", f"timed out after {timeout} seconds"
                ) from None

    def stop(self) -> None:
        if self.process is not None and self.process.is_alive():
            self.process.terminate()
            self.process.join(5)
        self.process = None


class _Function:
    """A function's processes (``_Worker``), each running one invocation at a time."""

    def __init__(self, spec: dict, pool: "WorkerPool", max_environments: int) -> None:
        self.spec = spec
        self.pool = pool
        self.max_environments = max(1, max_environments)
        self.environments: list = []
        self.idle: list = []
        self.changed = threading.Condition()

    def _take(self) -> _Worker:
        with self.changed:
            while True:
                if self.idle:
                    # The one used last: it is the likeliest to be started already.
                    return self.idle.pop()
                if len(self.environments) < self.max_environments:
                    worker = _Worker(self.spec, self.pool)
                    self.environments.append(worker)
                    return worker
                self.changed.wait()

    def _give_back(self, worker: _Worker) -> None:
        with self.changed:
            self.idle.append(worker)
            self.changed.notify()

    def invoke(self, event: Any, timeout: float) -> Any:
        worker = self._take()
        try:
            return worker.invoke(event, timeout)
        finally:
            self._give_back(worker)

    def stop(self) -> None:
        with self.changed:
            environments = list(self.environments)
        for worker in environments:
            worker.stop()


class WorkerPool:
    """The functions of a local deployment (see the module docstring).

    ``specs`` maps a function's name (its template logical id) to
    ``{"source", "handler", "paths", "environment", "unset", "timeout"}``;
    ``services`` maps a call kind (``api``, ``kinesis``, ``secret``, ``s3``) to the
    server's handler for it; ``guard`` is ``aws_guard.install``'s arguments
    for each process.
    """

    def __init__(
        self,
        specs: Mapping[str, dict],
        services: Mapping[str, Callable[[str, dict], Any]],
        guard: dict,
        region: str = "us-east-1",
        max_threads: int = 64,
        max_environments: int = MAX_ENVIRONMENTS,
    ) -> None:
        self.specs = {name: dict(spec, id=name) for name, spec in specs.items()}
        self.services = dict(services)
        self.guard = dict(guard)
        self.region = region
        self.max_environments = max_environments
        self.executor = ThreadPoolExecutor(max_workers=max_threads, thread_name_prefix="lma-local")
        self._functions: dict = {}
        self._lock = threading.Lock()

    def has(self, name: str) -> bool:
        return function_name_of(name) in self.specs

    def _function(self, name: str) -> _Function:
        with self._lock:
            if name not in self._functions:
                self._functions[name] = _Function(self.specs[name], self, self.max_environments)
            return self._functions[name]

    def invoke(self, name: str, event: Any, timeout: float | None = None) -> Any:
        """The function's result; raises ``FunctionFailed`` or ``KeyError``."""
        name = function_name_of(name)
        if name not in self.specs:
            raise KeyError(name)
        limit = timeout or float(self.specs[name].get("timeout") or DEFAULT_TIMEOUT_SECONDS)
        return self._function(name).invoke(event, limit)

    def invoke_async(self, name: str, event: Any) -> Future:
        """Queue an invocation (``InvocationType=Event``); failures are logged."""

        def run() -> None:
            try:
                self.invoke(name, event)
            except Exception:  # noqa: BLE001 - as Lambda's async invocation logs it
                LOGGER.exception("async invocation of %s failed", name)

        return self.executor.submit(run)

    def serve(self, caller: str, kind: str, arguments: dict) -> Any:
        """A call a function's process made (see ``child_handlers``)."""
        if kind == "invoke":
            return self._serve_invoke(caller, arguments)
        handler = self.services.get(kind)
        if handler is None:
            raise RuntimeError(f"no local service for {kind}")
        return handler(caller, arguments)

    def _serve_invoke(self, caller: str, arguments: dict) -> dict:
        name = function_name_of(arguments.get("FunctionName", ""))
        if name not in self.specs:
            LOGGER.warning("%s invoked %s, which the local deployment does not run", caller, name)
            body = {
                "errorType": "ResourceNotFoundException",
                "errorMessage": f"{name} is not available locally",
            }
            return {
                "StatusCode": 200,
                "FunctionError": "Unhandled",
                "Payload": json.dumps(body).encode(),
            }
        try:
            event = json.loads((arguments.get("Payload") or b"{}").decode("utf-8") or "{}")
        except ValueError:
            event = {}
        if arguments.get("InvocationType") == "Event":
            self.invoke_async(name, event)
            return {"StatusCode": 202}
        if arguments.get("InvocationType") == "DryRun":
            return {"StatusCode": 204}
        try:
            result = self.invoke(name, event)
        except FunctionFailed as failed:
            body = {"errorType": failed.error_type, "errorMessage": failed.message}
            return {
                "StatusCode": 200,
                "FunctionError": "Unhandled",
                "Payload": json.dumps(body).encode(),
            }
        return {"StatusCode": 200, "Payload": json.dumps(result).encode()}

    def stop(self) -> None:
        for function in list(self._functions.values()):
            function.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)


class WorkerInvoker:
    """``lma_api.dispatcher``'s invoker for a local deployment: a resolver
    function runs in its own process (``WorkerPool``)."""

    def __init__(self, pool: WorkerPool) -> None:
        self.pool = pool

    def deployed(self, function: str) -> bool:
        return self.pool.has(function)

    def invoke(self, function: str, payload: Any) -> Any:
        from lma_api import errors  # noqa: PLC0415
        from lma_api.dispatcher import _json_default  # noqa: PLC0415
        from lma_api.ops import LambdaError  # noqa: PLC0415

        if not self.pool.has(function):
            raise errors.ApiError(
                "This operation is not available on this stack", "NotFound", status=404
            )
        event = json.loads(json.dumps(payload, default=_json_default))
        try:
            return self.pool.invoke(function, event)
        except FunctionFailed as failed:
            if failed.error_type == "ImportError":
                raise errors.ApiError(
                    f"{function} cannot run in the local deployment (see the server log)",
                    "NotAvailableLocally",
                    status=501,
                ) from None
            raise LambdaError(failed.error_type, failed.message, None) from None


def decode_record_data(data: Any) -> bytes:
    """Kinesis ``Data`` as the JSON protocol carries it (base64) -> bytes."""
    if isinstance(data, bytes):
        return data
    return base64.b64decode(str(data or ""))


__all__ = [
    "INTERNAL_API_URL",
    "FunctionFailed",
    "LocalContext",
    "WorkerInvoker",
    "WorkerPool",
    "child_handlers",
    "decode_record_data",
    "json_default",
    "function_arn",
    "function_name_of",
    "import_handler",
]
