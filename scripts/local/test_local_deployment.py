# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of the local deployment (docs/local-deployment.md). No AWS and no
Docker: the AWS SDK routing runs in a subprocess, the functions' processes are
started from a handler written for the test, and the compose files are read as
YAML."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_guard  # noqa: E402
import local_deployment  # noqa: E402
import local_objects  # noqa: E402
import local_signin  # noqa: E402
import local_stream  # noqa: E402
import templates  # noqa: E402
import workers  # noqa: E402

REPO = HERE.parents[1]
COMPOSE_DIR = REPO / "local-deployment"


# ── where AWS SDK calls go ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://127.0.0.1:8000", True),
        ("http://localhost:8000", True),
        ("http://dynamodb:8000", True),
        ("https://dynamodb.us-east-1.amazonaws.com", False),
        ("http://example.com", False),
        ("file:///tmp", False),
        ("", False),
    ],
)
def test_only_loopback_and_single_label_hosts_are_local_endpoints(url, local) -> None:
    assert aws_guard.is_local_endpoint(url) is local


def test_each_call_is_handled_sent_locally_sent_to_aws_or_refused() -> None:
    kwargs = {
        "local_endpoints": {"dynamodb": "http://dynamodb:8000"},
        "handlers": {("lambda", "Invoke"): lambda p: p},
        "real_services": frozenset({"bedrock-runtime"}),
    }
    assert aws_guard.decide("lambda", "Invoke", **kwargs) == "handler"
    assert aws_guard.decide("dynamodb", "GetItem", **kwargs) == "local"
    assert aws_guard.decide("bedrock-runtime", "Converse", **kwargs) == "aws"
    assert aws_guard.decide("lambda", "GetFunction", **kwargs) == "refuse"
    assert aws_guard.decide("s3", "PutObject", **kwargs) == "refuse"


def test_only_the_credential_provider_operations_of_the_credential_services_reach_aws() -> None:
    kwargs = {
        "local_endpoints": {"dynamodb": "http://dynamodb:8000"},
        "handlers": {},
        "real_services": frozenset({"bedrock-runtime"}),
        "real_operations": aws_guard.CREDENTIAL_OPERATIONS,
    }
    for service, operation in (
        ("sts", "AssumeRole"),
        ("sts", "AssumeRoleWithWebIdentity"),
        ("sso", "GetRoleCredentials"),
        ("sso-oidc", "CreateToken"),
    ):
        assert aws_guard.decide(service, operation, **kwargs) == "aws"
    for service, operation in (
        ("sts", "GetCallerIdentity"),
        ("sts", "GetFederationToken"),
        ("sso", "ListAccounts"),
        ("sso", "ListAccountRoles"),
        ("sso-oidc", "RegisterClient"),
        ("iam", "ListRoles"),
    ):
        assert aws_guard.decide(service, operation, **kwargs) == "refuse"
    # Without an AI service there is nothing to resolve credentials for.
    assert (
        aws_guard.decide("sts", "AssumeRole", **{**kwargs, "real_operations": frozenset()})
        == "refuse"
    )


def test_install_refuses_a_data_endpoint_that_is_not_local() -> None:
    with pytest.raises(ValueError, match="not a local endpoint"):
        aws_guard.install(
            local_endpoints={"dynamodb": "https://dynamodb.us-east-1.amazonaws.com"}, handlers={}
        )


def test_install_refuses_services_other_than_the_ai_services() -> None:
    with pytest.raises(ValueError, match="not AI services"):
        aws_guard.install(local_endpoints={}, handlers={}, real_services=frozenset({"s3"}))


GUARD_SCRIPT = textwrap.dedent(
    """
    import json, sys
    sys.path.insert(0, sys.argv[1])
    import aws_guard, boto3
    from botocore.exceptions import ClientError
    aws_guard.install(
        local_endpoints={"dynamodb": "http://127.0.0.1:9"},
        handlers={("sts", "GetCallerIdentity"): lambda p: {"Account": "000000000000", "Arn": "arn", "UserId": "u"}},
        real_services=frozenset(),
    )
    out = {}
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    out["endpoint"] = ddb.meta.endpoint_url
    out["key"] = ddb._request_signer._credentials.access_key
    out["identity"] = boto3.client("sts", region_name="us-east-1").get_caller_identity()["Account"]
    for service, call in (("ssm", lambda c: c.get_parameter(Name="x")),
                          ("bedrock-runtime", lambda c: c.converse(modelId="m", messages=[]))):
        try:
            call(boto3.client(service, region_name="us-east-1"))
            out[service] = "sent"
        except ClientError as error:
            out[service] = error.response["Error"]["Code"]
    print(json.dumps(out))
    """
)


def test_installed_routing_keeps_tables_local_and_refuses_other_services() -> None:
    environment = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    environment.update({"AWS_ACCESS_KEY_ID": "user-key", "AWS_SECRET_ACCESS_KEY": "user-secret"})
    result = subprocess.run(
        [sys.executable, "-c", GUARD_SCRIPT, str(HERE)],
        capture_output=True,
        text=True,
        env=environment,
        timeout=60,
        check=True,
    )
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["endpoint"] == "http://127.0.0.1:9"
    # The tables never see the user's credentials.
    assert out["key"] == aws_guard.LOCAL_ACCESS_KEY
    assert out["identity"] == "000000000000"
    # Refused before anything is sent: no network, no credentials used.
    assert out["ssm"] == aws_guard.NOT_AVAILABLE
    assert out["bedrock-runtime"] == aws_guard.NOT_AVAILABLE


# ── the call data stream ────────────────────────────────────────────────────


def test_stream_hands_batches_over_in_order_in_the_kinesis_event_shape() -> None:
    seen = []
    queue = local_stream.StreamQueue(
        seen.append, stream_name="s", region="us-east-1", batch_window=0
    )
    numbers = queue.put(
        [{"Data": b'{"a": 1}', "PartitionKey": "c1"}, {"Data": b'{"a": 2}', "PartitionKey": "c1"}]
    )
    assert int(numbers[1]) > int(numbers[0])
    queue.process(queue._take())  # noqa: SLF001
    (event,) = seen
    records = event["Records"]
    assert [json.loads(base64.b64decode(r["kinesis"]["data"])) for r in records] == [
        {"a": 1},
        {"a": 2},
    ]
    assert records[0]["eventID"] == f"shardId-000000000000:{numbers[0]}"
    assert records[0]["eventSourceARN"] == "arn:aws:kinesis:us-east-1:000000000000:stream/s"
    assert queue.delivered == 2


def test_stream_retries_from_the_first_failed_record_then_drops_it() -> None:
    calls = []

    def consume(event):
        sequences = [r["kinesis"]["sequenceNumber"] for r in event["Records"]]
        calls.append(sequences)
        return {"batchItemFailures": [{"itemIdentifier": sequences[-1]}]}

    queue = local_stream.StreamQueue(consume, stream_name="s", region="us-east-1", max_attempts=2)
    first, second = queue.put([{"Data": b"1"}, {"Data": b"2"}])
    queue.process(queue._take())  # noqa: SLF001
    assert calls == [[first, second], [second], [second]][: len(calls)]
    assert calls[0] == [first, second] and calls[1] == [second]
    assert queue.delivered == 1 and queue.dropped == 1


def test_kinesis_json_protocol_put_record_and_put_records() -> None:
    queue = local_stream.StreamQueue(lambda e: None, stream_name="s", region="us-east-1")
    data = base64.b64encode(b"hello").decode()
    status, answer = local_stream.kinesis_response(
        queue,
        "Kinesis_20131202.PutRecord",
        json.dumps({"Data": data, "PartitionKey": "k"}).encode(),
    )
    assert status == 200 and answer["ShardId"] == local_stream.SHARD_ID
    status, answer = local_stream.kinesis_response(
        queue,
        "Kinesis_20131202.PutRecords",
        json.dumps({"Records": [{"Data": data, "PartitionKey": "k"}] * 2}).encode(),
    )
    assert status == 200 and answer["FailedRecordCount"] == 0 and len(answer["Records"]) == 2
    assert queue.pending() == 3
    status, answer = local_stream.kinesis_response(queue, "Kinesis_20131202.DeleteStream", b"{}")
    assert status == 400 and answer["__type"] == "UnknownOperationException"
    status, _ = local_stream.kinesis_response(queue, "Kinesis_20131202.PutRecord", b"not json")
    assert status == 400


# ── the local user's sign-in ────────────────────────────────────────────────


def test_a_generated_password_is_kept_readable_by_its_owner_only(tmp_path) -> None:
    password = local_signin.load_or_create_password(tmp_path, environ={})
    assert len(password) >= 20
    assert (tmp_path / "sign-in-password").stat().st_mode & 0o077 == 0
    assert local_signin.load_or_create_password(tmp_path, environ={}) == password


def test_a_chosen_password_must_be_long_enough(tmp_path) -> None:
    assert (
        local_signin.load_or_create_password(
            tmp_path, environ={"LMA_LOCAL_PASSWORD": "long-enough"}
        )
        == "long-enough"
    )
    with pytest.raises(ValueError):
        local_signin.load_or_create_password(tmp_path, environ={"LMA_LOCAL_PASSWORD": "short"})


def _signin(tmp_path, clock=time.time) -> local_signin.LocalSignIn:
    return local_signin.LocalSignIn(
        tmp_path, environ={"LMA_LOCAL_PASSWORD": "correct horse"}, clock=clock
    )


def test_signin_tokens_are_accepted_by_the_api_authorizer(tmp_path) -> None:
    signin = _signin(tmp_path)
    answer = signin.sign_in("admin", "correct horse")
    authorizer = templates.AI_STACK / "source" / "lambda_functions" / "api_authorizer"
    sys.path.insert(0, str(authorizer))
    import id_tokens  # noqa: PLC0415  # pylint: disable=import-error

    jwks = id_tokens.Jwks(local_signin.ISSUER, fetch=lambda _url: signin.jwks)
    claims = id_tokens.verify_id_token(
        answer["idToken"],
        issuer=local_signin.ISSUER,
        client_ids=[local_signin.CLIENT_ID],
        jwks=jwks,
    )
    assert claims["cognito:groups"] == ["Admin"]
    assert claims["cognito:username"] == "admin"
    import jwt  # noqa: PLC0415

    access = jwt.decode(answer["accessToken"], options={"verify_signature": False})
    assert access["token_use"] == "access" and access["client_id"] == local_signin.CLIENT_ID
    assert access["username"] == "admin"


def test_signin_refuses_a_wrong_password_and_locks_out_after_repeated_failures(tmp_path) -> None:
    now = [1000.0]
    signin = _signin(tmp_path, clock=lambda: now[0])
    for _ in range(local_signin.MAX_FAILURES):
        with pytest.raises(local_signin.SignInRefused) as refused:
            signin.sign_in("admin", "wrong")
        assert refused.value.status == 401
    with pytest.raises(local_signin.SignInRefused) as refused:
        signin.sign_in("admin", "correct horse")
    assert refused.value.status == 429
    now[0] += local_signin.LOCKOUT_SECONDS + 1
    assert signin.sign_in("admin", "correct horse")["idToken"]


def test_signin_refuses_another_username(tmp_path) -> None:
    with pytest.raises(local_signin.SignInRefused):
        _signin(tmp_path).sign_in("someone", "correct horse")


def test_refresh_tokens_last_until_sign_out(tmp_path) -> None:
    signin = _signin(tmp_path)
    refresh = signin.sign_in("admin", "correct horse")["refreshToken"]
    assert signin.refresh(refresh)["accessToken"]
    signin.sign_out(refresh)
    with pytest.raises(local_signin.SignInRefused):
        signin.refresh(refresh)
    with pytest.raises(local_signin.SignInRefused):
        signin.refresh("never-issued")


def test_expired_refresh_tokens_are_forgotten_at_the_next_sign_in(tmp_path) -> None:
    now = [1000.0]
    signin = _signin(tmp_path, clock=lambda: now[0])
    old = signin.sign_in("admin", "correct horse")["refreshToken"]
    now[0] += local_signin.REFRESH_SECONDS + 1
    signin.sign_in("admin", "correct horse")
    assert old not in signin._refresh  # noqa: SLF001
    assert len(signin._refresh) == 1  # noqa: SLF001


def test_the_published_jwks_holds_the_public_key_only(tmp_path) -> None:
    signin = _signin(tmp_path)
    path = signin.publish_jwks(tmp_path / "public")
    document = json.loads(path.read_text())
    assert [k["kid"] for k in document["keys"]] == [local_signin.KEY_ID]
    assert "d" not in document["keys"][0]  # no private exponent


# ── objects ─────────────────────────────────────────────────────────────────


def test_objects_put_get_head_list_delete(tmp_path) -> None:
    store = local_objects.LocalObjectStore(tmp_path)
    store.put({"Bucket": "b", "Key": "dir/a.txt", "Body": b"hello"})
    assert store.get({"Bucket": "b", "Key": "dir/a.txt"})["Body"].read() == b"hello"
    assert store.head({"Bucket": "b", "Key": "dir/a.txt"})["ContentLength"] == 5
    assert [c["Key"] for c in store.list({"Bucket": "b", "Prefix": "dir/"})["Contents"]] == [
        "dir/a.txt"
    ]
    store.delete({"Bucket": "b", "Key": "dir/a.txt"})
    from botocore.exceptions import ClientError  # noqa: PLC0415

    with pytest.raises(ClientError) as missing:
        store.get({"Bucket": "b", "Key": "dir/a.txt"})
    assert missing.value.response["Error"]["Code"] == "NoSuchKey"


def test_objects_honour_if_none_match(tmp_path) -> None:
    store = local_objects.LocalObjectStore(tmp_path)
    store.put({"Bucket": "b", "Key": "k", "Body": b"1", "IfNoneMatch": "*"})
    from botocore.exceptions import ClientError  # noqa: PLC0415

    with pytest.raises(ClientError) as taken:
        store.put({"Bucket": "b", "Key": "k", "Body": b"2", "IfNoneMatch": "*"})
    assert taken.value.response["Error"]["Code"] == "PreconditionFailed"


def test_object_keys_cannot_name_a_path_outside_their_bucket(tmp_path) -> None:
    store = local_objects.LocalObjectStore(tmp_path / "objects")
    store.put({"Bucket": "b", "Key": "../../escape", "Body": b"x"})
    assert not (tmp_path / "escape").exists()
    assert all(p.is_relative_to(tmp_path / "objects") for p in tmp_path.rglob("*") if p.is_file())
    with pytest.raises(ValueError):
        store.put({"Bucket": "..", "Key": "k", "Body": b"x"})


# ── the functions' processes ────────────────────────────────────────────────

HANDLER = textwrap.dedent(
    """
    import json, os, boto3

    def handler(event, context):
        if event.get("call") == "kinesis":
            boto3.client("kinesis", region_name="us-east-1").put_record(
                StreamName="s", Data=json.dumps(event).encode(), PartitionKey="p")
        if event.get("call") == "invoke":
            answer = boto3.client("lambda", region_name="us-east-1").invoke(
                FunctionName="arn:aws:lambda:us-east-1:000000000000:function:Other",
                Payload=json.dumps({"from": context.function_name}).encode())
            return json.loads(answer["Payload"].read())
        if event.get("call") == "fail":
            raise ValueError("as asked")
        return {"env": os.environ.get("ONLY_HERE")}

    def other(event, context):
        return {"other": True, "event": event}
    """
)


def test_functions_run_in_their_own_processes_and_reach_the_server_through_the_pipe(
    tmp_path,
) -> None:
    (tmp_path / "handler.py").write_text(HANDLER)
    spec = {
        "source": str(tmp_path),
        "handler": "handler.handler",
        "environment": {"ONLY_HERE": "yes"},
    }
    queued = []
    pool = workers.WorkerPool(
        {"Fn": spec, "Other": {**spec, "handler": "handler.other"}},
        services={"kinesis": lambda caller, arguments: queued.append((caller, arguments)) or ["1"]},
        guard={"local_endpoints": {}, "real_services": [], "region": "us-east-1"},
    )
    try:
        assert pool.invoke("Fn", {}) == {"env": "yes"}
        # Another function's environment is not this process's.
        assert "ONLY_HERE" not in os.environ
        assert pool.invoke(
            "arn:aws:lambda:us-east-1:000000000000:function:Fn", {"call": "invoke"}
        ) == {
            "other": True,
            "event": {"from": "Fn"},
        }
        pool.invoke("Fn", {"call": "kinesis"})
        ((caller, arguments),) = queued
        assert caller == "Fn" and json.loads(arguments["Records"][0]["Data"]) == {"call": "kinesis"}
        with pytest.raises(workers.FunctionFailed) as failed:
            pool.invoke("Fn", {"call": "fail"})
        assert failed.value.error_type == "ValueError"
        with pytest.raises(KeyError):
            pool.invoke("Missing", {})
    finally:
        pool.stop()


SELF_CALLING_HANDLER = textwrap.dedent(
    """
    import json, os, time, boto3

    def handler(event, context):
        if event.get("call") == "self":
            # As a whiteboard run calls the API for a field this function serves.
            answer = boto3.client("lambda", region_name="us-east-1").invoke(
                FunctionName=context.function_name, Payload=json.dumps({}).encode())
            return {"outer": os.getpid(), "inner": json.loads(answer["Payload"].read())["pid"]}
        if event.get("call") == "sleep":
            time.sleep(event["seconds"])
        return {"pid": os.getpid()}
    """
)


def _self_calling_pool(tmp_path, max_environments: int = workers.MAX_ENVIRONMENTS):
    (tmp_path / "selfcall.py").write_text(SELF_CALLING_HANDLER)
    spec = {
        "source": str(tmp_path),
        "handler": "selfcall.handler",
        "environment": {},
        "timeout": 30,
    }
    return workers.WorkerPool(
        {"Fn": spec},
        services={},
        guard={"local_endpoints": {}, "real_services": [], "region": "us-east-1"},
        max_environments=max_environments,
    )


def test_a_function_calling_itself_is_answered_by_another_process(tmp_path) -> None:
    pool = _self_calling_pool(tmp_path)
    try:
        started = time.monotonic()
        answer = pool.invoke("Fn", {"call": "self"}, timeout=20)
        assert answer["outer"] != answer["inner"]
        assert time.monotonic() - started < 15
        # The processes are kept: the next invocation reuses one of them.
        assert pool.invoke("Fn", {})["pid"] in (answer["outer"], answer["inner"])
    finally:
        pool.stop()


def test_concurrent_invocations_of_one_function_run_at_once_up_to_the_limit(tmp_path) -> None:
    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    pool = _self_calling_pool(tmp_path, max_environments=2)
    try:
        pool.invoke("Fn", {})  # one process started, so start-up is not timed below
        with ThreadPoolExecutor(3) as threads:
            started = time.monotonic()
            futures = [
                threads.submit(pool.invoke, "Fn", {"call": "sleep", "seconds": 3}) for _ in range(3)
            ]
            pids = {future.result(60)["pid"] for future in futures}
            elapsed = time.monotonic() - started
        # Two at once, the third after one of them: two processes, about 6 s.
        assert len(pids) == 2
        assert 5.5 < elapsed < 20
    finally:
        pool.stop()


def test_each_function_has_its_template_timeout() -> None:
    specs = _specs()
    found = templates.functions(extra=local_deployment.BACKEND_FUNCTIONS)
    assert specs["MeetingWhiteboardsFunction"]["timeout"] == 120
    for name, spec in specs.items():
        timeout = found[name]["timeout"]
        expected = (
            timeout if isinstance(timeout, int) else local_deployment.function_timeout(timeout, {})
        )
        assert spec["timeout"] == expected, name


def test_a_function_timeout_is_read_as_lambda_reads_it() -> None:
    names = {"Seconds": "45"}
    assert local_deployment.function_timeout(60, names) == 60
    assert local_deployment.function_timeout({"Ref": "Seconds"}, names) == 45
    # No Timeout in the template: Lambda's own default.
    assert local_deployment.function_timeout(None, names) == 3
    assert local_deployment.function_timeout({"Ref": "Unknown"}, {}) == 3


class _ClosingConnection:
    """A pipe end whose ``recv`` waits until ``close`` and then reports EOF."""

    def __init__(self) -> None:
        import threading  # noqa: PLC0415

        self.closed = threading.Event()

    def recv(self):
        self.closed.wait(10)
        raise EOFError

    def close(self) -> None:
        self.closed.set()


def test_a_reader_fails_only_the_invocations_of_its_own_process() -> None:
    import threading  # noqa: PLC0415
    from concurrent.futures import Future  # noqa: PLC0415

    worker = workers._Worker({"id": "Fn"}, pool=None)  # noqa: SLF001
    old_connection, old_pending = _ClosingConnection(), {}
    old_future: Future = Future()
    old_pending[1] = old_future
    old_reader = threading.Thread(target=worker._read, args=(old_connection, old_pending))  # noqa: SLF001
    old_reader.start()
    # The process is restarted: the worker now waits on a new dict.
    new_future: Future = Future()
    worker.pending = {2: new_future}
    old_connection.close()
    old_reader.join(10)
    assert not old_reader.is_alive()
    with pytest.raises(workers.FunctionFailed) as failed:
        old_future.result(0)
    assert failed.value.error_type == "Runtime.ExitError"
    assert not new_future.done()


def test_function_names_are_read_from_arns_and_names() -> None:
    assert (
        workers.function_name_of("arn:aws:lambda:us-east-1:000000000000:function:Fn:live") == "Fn"
    )
    assert workers.function_name_of("000000000000:function:Fn") == "Fn"
    assert workers.function_name_of("Fn") == "Fn"


def test_results_keep_dynamodb_numbers_as_numbers() -> None:
    from decimal import Decimal  # noqa: PLC0415

    value = {"whole": Decimal("2"), "part": Decimal("38399.875"), "set": {"b", "a"}}
    assert json.loads(json.dumps(value, default=workers.json_default)) == {
        "whole": 2,
        "part": 38399.875,
        "set": ["a", "b"],
    }


# ── the server's settings ───────────────────────────────────────────────────


def test_the_server_binds_loopback_or_all_addresses_only_inside_its_container(tmp_path) -> None:
    marker = tmp_path / ".dockerenv"
    assert (
        local_deployment.check_bind("127.0.0.1", environ={}, markers=(str(marker),)) == "127.0.0.1"
    )
    with pytest.raises(local_deployment.StartupRefused):
        local_deployment.check_bind("0.0.0.0", environ={}, markers=(str(marker),))
    with pytest.raises(local_deployment.StartupRefused):
        # The variable alone is not enough outside a container.
        local_deployment.check_bind(
            "0.0.0.0", environ={"LMA_LOCAL_CONTAINER": "1"}, markers=(str(marker),)
        )
    marker.touch()
    assert (
        local_deployment.check_bind(
            "0.0.0.0", environ={"LMA_LOCAL_CONTAINER": "1"}, markers=(str(marker),)
        )
        == "0.0.0.0"
    )
    for host in ("192.168.1.10", "::", "localhost"):
        with pytest.raises(local_deployment.StartupRefused):
            local_deployment.check_bind(
                host, environ={"LMA_LOCAL_CONTAINER": "1"}, markers=(str(marker),)
            )


def test_the_tables_must_be_local() -> None:
    with pytest.raises(local_deployment.StartupRefused):
        local_deployment.local_endpoints({})
    with pytest.raises(local_deployment.StartupRefused):
        local_deployment.local_endpoints(
            {"AWS_ENDPOINT_URL_DYNAMODB": "https://dynamodb.us-east-1.amazonaws.com"}
        )
    assert local_deployment.local_endpoints(
        {"AWS_ENDPOINT_URL_DYNAMODB": "http://dynamodb:8000"}
    ) == {"dynamodb": "http://dynamodb:8000"}


def _specs() -> dict:
    tables = {k: templates.table_name("lma-local", k) for k in templates.tables()}
    names = local_deployment.function_names(
        "lma-local", "us-east-1", tables, local_deployment.worker_specs({}, "us-east-1")
    )
    return local_deployment.worker_specs(names, "us-east-1")


def test_every_function_reaches_the_api_through_the_server() -> None:
    specs = _specs()
    for name in (*local_deployment.BACKEND_FUNCTIONS, "StrandsChatInterfaceFunction"):
        environment = specs[name]["environment"]
        assert environment["LMA_API_TRANSPORT"] == "rest", name
        assert environment["LMA_API_URL"] == workers.INTERNAL_API_URL, name
        assert "REALTIME_MANAGEMENT_ENDPOINT" in specs[name]["unset"], name


def test_the_meeting_assistant_is_wired_from_chat_and_from_meetings() -> None:
    specs = _specs()
    arn = workers.function_arn("AsyncAgentAssistOrchestrator", "us-east-1")
    assert (
        specs["StrandsChatInterfaceFunction"]["environment"]["ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN"]
        == arn
    )
    orchestrator = specs["AsyncAgentAssistOrchestrator"]["environment"]
    assert (
        workers.function_name_of(orchestrator["LAMBDA_AGENT_ASSIST_FUNCTION_ARN"])
        == "StrandsMeetingAssistFunction"
    )
    assert orchestrator["CALL_DATA_STREAM_NAME"] == local_deployment.STREAM_NAME
    processor = specs["CallEventProcessorFunction"]["environment"]
    assert processor["IS_LAMBDA_AGENT_ASSIST_ENABLED"] == "true"
    assert processor["IS_SENTIMENT_ANALYSIS_ENABLED"] == "false"
    assert (
        specs["StrandsMeetingAssistFunction"]["handler"]
        == "strands_meeting_assist_function.handler"
    )


def test_templates_resolve_select_and_split() -> None:
    value = {"Fn::Select": [6, {"Fn::Split": [":", {"Fn::GetAtt": ["Stack", "Outputs.Arn"]}]}]}
    names = {"Stack.Outputs.Arn": "arn:aws:lambda:us-east-1:000000000000:function:Fn"}
    assert templates.resolve(value, names, {}) == "Fn"
    assert templates.resolve(value, {}, {}) is None


# ── the launcher ────────────────────────────────────────────────────────────


def test_settings_in_config_env_reach_docker_compose(tmp_path) -> None:
    config = tmp_path / "config.env"
    config.write_text(
        "LMA_LOCAL_ASR_BUNDLE=parakeet-tdt-v3-titanet-small\nLMA_LOCAL_AWS_REGION=eu-west-1\n"
    )
    environment = {k: v for k, v in os.environ.items() if not k.startswith("LMA_LOCAL_")}
    environment["LMA_LOCAL_CONFIG"] = str(config)
    result = subprocess.run(
        ["sh", str(REPO / "lma-local"), "settings"],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=True,
    )
    # Printed from the environment of the launcher's own process: exported.
    assert "LMA_LOCAL_ASR_BUNDLE=parakeet-tdt-v3-titanet-small" in result.stdout.splitlines()
    assert "LMA_LOCAL_AWS_REGION=eu-west-1" in result.stdout.splitlines()


def test_the_launcher_does_not_print_the_password(tmp_path) -> None:
    config = tmp_path / "config.env"
    config.write_text("LMA_LOCAL_PASSWORD=not-for-printing\n")
    environment = {k: v for k, v in os.environ.items() if not k.startswith("LMA_LOCAL_")}
    environment["LMA_LOCAL_CONFIG"] = str(config)
    result = subprocess.run(
        ["sh", str(REPO / "lma-local"), "settings"],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=True,
    )
    assert "not-for-printing" not in result.stdout


def test_a_setting_in_the_shell_wins_over_the_same_line_in_config_env(tmp_path) -> None:
    config = tmp_path / "config.env"
    config.write_text(
        "LMA_LOCAL_PORT=8000\nexport LMA_LOCAL_SPEECH=transcribe\nLMA_LOCAL_AWS_REGION=eu-west-1\n"
    )
    environment = {k: v for k, v in os.environ.items() if not k.startswith("LMA_LOCAL_")}
    environment.update(LMA_LOCAL_CONFIG=str(config), LMA_LOCAL_PORT="9000", LMA_LOCAL_SPEECH="asr")
    result = subprocess.run(
        ["sh", str(REPO / "lma-local"), "settings"],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=True,
    )
    lines = result.stdout.splitlines()
    assert "LMA_LOCAL_PORT=9000" in lines
    assert "LMA_LOCAL_SPEECH=asr" in lines
    # A line the shell leaves unset still comes from the file.
    assert "LMA_LOCAL_AWS_REGION=eu-west-1" in lines


def _launcher_function(name: str) -> str:
    text = (REPO / "lma-local").read_text()
    start = text.index(f"\n{name}() {{\n") + 1
    return text[start : text.index("\n}\n", start) + 3]


def _run_with_retry(tmp_path, command_body: str) -> subprocess.CompletedProcess:
    script = tmp_path / "retry.sh"
    script.write_text(
        "set -eu\n"
        'say() { printf "%s\\n" "$*"; }\n'
        f'sleep() {{ echo "$1" >>"{tmp_path}/waits"; }}\n'
        f'STATE_DIR="{tmp_path}"\n'
        f"{_launcher_function('retry_rate_limited')}"
        f"fake() {{\n{command_body}\n}}\n"
        'rc=0; retry_rate_limited fake || rc=$?; echo "exit=$rc"\n'
    )
    return subprocess.run(
        ["sh", str(script)], capture_output=True, text=True, timeout=30, check=True, cwd=tmp_path
    )


def test_the_launcher_pulls_again_when_the_registry_rate_limits_it(tmp_path) -> None:
    result = _run_with_retry(
        tmp_path,
        'n=$(( $(cat calls 2>/dev/null || echo 0) + 1 )); echo "$n" >calls\n'
        '[ "$n" -ge 3 ] && return 0\n'
        'echo "Error response from daemon: toomanyrequests: Rate exceeded"; return 1',
    )
    assert "exit=0" in result.stdout
    assert (tmp_path / "calls").read_text().strip() == "3"
    assert (tmp_path / "waits").read_text().split() == ["20", "40"]


def test_the_launcher_stops_at_once_on_any_other_failure(tmp_path) -> None:
    result = _run_with_retry(tmp_path, 'echo "no such service"; return 7')
    assert "exit=7" in result.stdout
    assert not (tmp_path / "waits").exists()


def test_the_launcher_gives_up_after_five_rate_limited_attempts(tmp_path) -> None:
    result = _run_with_retry(tmp_path, 'echo "toomanyrequests: Rate exceeded"; return 1')
    assert "exit=1" in result.stdout
    assert (tmp_path / "waits").read_text().split() == ["20", "40", "80", "160"]


def test_a_command_run_for_a_terminal_is_retried_when_its_output_is_not_one(tmp_path) -> None:
    # --tty runs the command straight to a terminal; here stdout is a pipe, so the
    # command's output is read and a rate-limited attempt is run again.
    script = tmp_path / "retry.sh"
    script.write_text(
        "set -eu\n"
        'say() { printf "%s\\n" "$*"; }\n'
        "sleep() { :; }\n"
        f'STATE_DIR="{tmp_path}"\n'
        f"{_launcher_function('retry_rate_limited')}"
        'fake() { n=$(( $(cat calls 2>/dev/null || echo 0) + 1 )); echo "$n" >calls; '
        '[ "$n" -ge 2 ] && return 0; echo "toomanyrequests"; return 1; }\n'
        "retry_rate_limited --tty fake\n"
    )
    subprocess.run(["sh", str(script)], capture_output=True, timeout=30, check=True, cwd=tmp_path)
    assert (tmp_path / "calls").read_text().strip() == "2"
    assert not list(tmp_path.glob("registry-retry.log*"))


def test_up_pulls_the_images_it_does_not_build_with_the_retry() -> None:
    text = (REPO / "lma-local").read_text()
    up = text[text.index("\n    up)\n") : text.index("\n        ;;\n", text.index("\n    up)\n"))]
    assert "retry_rate_limited compose pull --ignore-buildable --policy missing" in up
    assert "retry_rate_limited --tty compose build" in up
    assert up.index("compose pull") < up.index("compose up")


def test_an_unknown_command_lists_every_command() -> None:
    result = subprocess.run(
        ["sh", str(REPO / "lma-local"), "no-such-command"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode != 0
    for command in (
        "up",
        "down",
        "reset",
        "password",
        "status",
        "logs",
        "settings",
        "smoke",
        "vp-smoke",
        "vp-consent-check",
        "help",
    ):
        assert command in result.stderr


# ── the compose files ───────────────────────────────────────────────────────


def _compose(name: str) -> dict:
    return yaml.safe_load((COMPOSE_DIR / name).read_text())


def test_only_the_ui_and_the_transcriber_are_published_and_only_on_loopback() -> None:
    services = _compose("docker-compose.yml")["services"]
    published = {name: s.get("ports") or [] for name, s in services.items()}
    assert {name for name, ports in published.items() if ports} == {"lma", "transcriber"}
    for name, ports in published.items():
        for port in ports:
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} beyond loopback"
    for overlay in ("docker-compose.aws.yml", "docker-compose.transcribe.yml"):
        for name, service in _compose(overlay)["services"].items():
            assert not service.get("ports"), f"{overlay} publishes a port for {name}"


def test_dynamodb_local_runs_from_the_aws_image_and_is_not_built() -> None:
    services = _compose("docker-compose.yml")["services"]
    official = "public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local:"
    for name in ("dynamodb", "dynamodb-volume"):
        assert services[name]["image"].startswith(official), name
        assert "build" not in services[name], name
    assert not (COMPOSE_DIR / "dynamodb").exists()
    # Only the one-time ownership step runs as root, and it has no network.
    assert "user" not in services["dynamodb"]
    assert services["dynamodb-volume"]["network_mode"] == "none"
    assert services["dynamodb"]["depends_on"] == {
        "dynamodb-volume": {"condition": "service_completed_successfully"}
    }
    # Every other image the deployment builds is built from this repository.
    for name, service in services.items():
        if name not in ("dynamodb", "dynamodb-volume"):
            assert "build" in service, name


def test_the_server_binds_all_addresses_only_in_its_container_behind_a_loopback_publish() -> None:
    lma = _compose("docker-compose.yml")["services"]["lma"]
    assert lma["environment"]["LMA_LOCAL_BIND"] == "0.0.0.0"
    assert all(str(p).startswith("127.0.0.1:") for p in lma["ports"])
    assert lma["environment"]["AWS_ENDPOINT_URL_DYNAMODB"] == "http://dynamodb:8000"


def test_credentials_are_mounted_read_only() -> None:
    for overlay in ("docker-compose.aws.yml", "docker-compose.transcribe.yml"):
        for service in _compose(overlay)["services"].values():
            for volume in service.get("volumes") or []:
                if ".aws" in str(volume):
                    assert str(volume).endswith(":ro"), volume


def test_credential_variables_are_passed_from_the_shell_and_written_to_no_file() -> None:
    lma = _compose("docker-compose.aws.yml")["services"]["lma"]
    assert "env_file" not in lma
    names = ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    # No value: Compose takes each from the shell, and leaves it unset when the shell does.
    assert {name: lma["environment"][name] for name in names} == dict.fromkeys(names)


def test_the_bedrock_api_key_is_passed_from_the_shell_to_the_server_only() -> None:
    lma = _compose("docker-compose.aws.yml")["services"]["lma"]
    assert "AWS_BEARER_TOKEN_BEDROCK" in lma["environment"]
    assert lma["environment"]["AWS_BEARER_TOKEN_BEDROCK"] is None
    # Nothing else is given the key: not the transcriber, in any mode, nor the VP.
    for name in ("docker-compose.yml", "docker-compose.aws.yml", "docker-compose.transcribe.yml"):
        for service_name, service in _compose(name)["services"].items():
            if service_name == "lma" and name == "docker-compose.aws.yml":
                continue
            assert "AWS_BEARER_TOKEN_BEDROCK" not in json.dumps(service), (name, service_name)


def test_the_transcriber_reads_only_the_published_key_and_its_own_api_key() -> None:
    services = _compose("docker-compose.yml")["services"]
    assert services["transcriber"]["volumes"] == [
        "public:/run/lma-local:ro",
        "transcriber-api:/run/lma-local-api:ro",
    ]
    assert "state:/data/state" in services["lma"]["volumes"]
    assert services["transcriber"]["environment"]["LMA_LOCAL_ISSUER"] == local_signin.ISSUER
    assert services["transcriber"]["environment"]["USERPOOL_CLIENT_IDS"] == local_signin.CLIENT_ID


def test_compose_names_the_stream_and_tables_the_server_creates() -> None:
    environment = _compose("docker-compose.yml")["services"]["transcriber"]["environment"]
    assert environment["KINESIS_STREAM_NAME"] == local_deployment.STREAM_NAME
    assert environment["CONFIGURATION_TABLE_NAME"] == templates.table_name(
        "lma-local", "ConfigurationTable"
    )
    assert environment["METERING_TABLE_NAME"] == templates.table_name(
        "lma-local", "EventSourcingTable"
    )


#: Packages a function or layer requires that the local server image need not
#: install itself: crhelper serves a custom resource that only CloudFormation
#: runs, and botocore and cryptography come with boto3 and pyjwt[crypto].
NOT_INSTALLED_LOCALLY = {"crhelper", "botocore", "cryptography"}


def _package_names(path: Path) -> set[str]:
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            name = line.split(";", 1)[0]
            for mark in "[<>=~!":
                name = name.split(mark, 1)[0]
            names.add(name.strip().lower().replace("_", "-"))
    return names


def test_the_server_image_installs_every_package_the_functions_and_layers_require() -> None:
    installed = _package_names(REPO / "local-deployment" / "lma" / "requirements.txt")
    source = REPO / "lma-ai-stack" / "source"
    missing = {}
    for path in sorted(
        [
            *source.glob("lambda_functions/*/requirements.txt"),
            *source.glob("lambda_layers/*/requirements.txt"),
        ]
    ):
        for name in _package_names(path) - installed - NOT_INSTALLED_LOCALLY:
            missing.setdefault(name, []).append(path.parent.name)
    assert not missing, f"add these to local-deployment/lma/requirements.txt: {missing}"
