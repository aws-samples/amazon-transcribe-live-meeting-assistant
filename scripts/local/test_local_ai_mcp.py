# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of the local deployment's AWS check, its AI features and its MCP
server (docs/local-deployment.md). No AWS and no Docker: AWS sessions are
fakes, botocore resolves credentials from files written for the test with the
instance metadata service off, and ``docker`` is a script that records what
the launcher asks of it."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, UnauthorizedSSOTokenError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import aws_check  # noqa: E402
import local_deployment  # noqa: E402
import local_mcp  # noqa: E402

REPO = HERE.parents[1]


# ── the AWS check ───────────────────────────────────────────────────────────


class _Client:
    def __init__(self, calls: list, error: Exception | None = None) -> None:
        self.calls = calls
        self.error = error

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {"output": {"message": {"content": [{"text": "OK"}]}}}


class _Session:
    def __init__(self, *, credentials=True, resolve_error=None, call_error=None) -> None:
        self.credentials = credentials
        self.resolve_error = resolve_error
        self.call_error = call_error
        self.clients: list = []
        self.calls: list = []

    def __call__(self, **_kwargs):
        return self

    def get_credentials(self):
        if self.resolve_error is not None:
            raise self.resolve_error
        if not self.credentials:
            return None
        frozen = SimpleNamespace(access_key="AKIDEXAMPLE")
        return SimpleNamespace(method="env", get_frozen_credentials=lambda: frozen)

    def client(self, service, **_kwargs):
        self.clients.append(service)
        return _Client(self.calls, self.call_error)


def _client_error(code: str, message: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Converse")


def test_the_check_uses_the_shipped_summary_and_assistant_models() -> None:
    defaults = json.loads(aws_check.SETTING_DEFAULTS.read_text())["language_models"]
    expected = {defaults["summaryModelId"]["default"], defaults["meetingAssistModelId"]["default"]}
    assert set(aws_check.default_models()) == expected


def test_the_check_passes_when_credentials_resolve_and_each_model_answers() -> None:
    session = _Session()
    checked = aws_check.check("us-east-1", ["model-a", "model-b"], session_factory=session, out=str)
    assert checked == ["model-a", "model-b"]
    # One small Amazon Bedrock call per model, and no other client.
    assert session.clients == ["bedrock-runtime"]
    assert [c["modelId"] for c in session.calls] == ["model-a", "model-b"]
    assert all(c["inferenceConfig"]["maxTokens"] <= 8 for c in session.calls)


def test_no_credentials_are_refused_with_how_to_provide_them() -> None:
    with pytest.raises(aws_check.CheckFailed, match="No AWS credentials were found") as caught:
        aws_check.check("us-east-1", ["m"], session_factory=_Session(credentials=False), out=str)
    assert "export-credentials" in str(caught.value)


def test_an_expired_sso_sign_in_asks_for_aws_sso_login() -> None:
    session = _Session(resolve_error=UnauthorizedSSOTokenError())
    with pytest.raises(aws_check.CheckFailed, match=r"aws sso login --profile work"):
        aws_check.check(
            "us-east-1", ["m"], session_factory=session, environ={"AWS_PROFILE": "work"}, out=str
        )


def test_an_sso_sign_in_that_expires_at_the_first_call_asks_for_aws_sso_login() -> None:
    session = _Session(call_error=UnauthorizedSSOTokenError())
    with pytest.raises(aws_check.CheckFailed, match="aws sso login"):
        aws_check.check("us-east-1", ["m"], session_factory=session, environ={}, out=str)


@pytest.mark.parametrize("code", ["ExpiredTokenException", "UnrecognizedClientException"])
def test_credentials_aws_refuses_are_reported_as_expired_or_invalid(code) -> None:
    session = _Session(call_error=_client_error(code))
    with pytest.raises(aws_check.CheckFailed, match="expired or are not valid"):
        aws_check.check("us-east-1", ["m"], session_factory=session, environ={}, out=str)


def test_a_model_the_account_may_not_use_is_named_with_its_region() -> None:
    session = _Session(call_error=_client_error("AccessDeniedException", "not authorized"))
    with pytest.raises(aws_check.CheckFailed, match=r"may not invoke model-x in eu-west-1"):
        aws_check.check("eu-west-1", ["model-x"], session_factory=session, out=str)


def test_a_model_a_region_does_not_offer_suggests_another_region() -> None:
    session = _Session(call_error=_client_error("ValidationException", "invalid model"))
    with pytest.raises(aws_check.CheckFailed, match="LMA_LOCAL_AWS_REGION"):
        aws_check.check("eu-west-1", ["model-x"], session_factory=session, out=str)


def _no_credentials_environment(tmp_path: Path) -> dict:
    """A shell whose only AWS file is a config with no credentials in it."""
    config = tmp_path / "config"
    config.write_text("[default]\nregion = us-east-1\noutput = json\n")
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "LMA_LOCAL_"))}
    environment.update(
        AWS_CONFIG_FILE=str(config),
        AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "no-credentials"),
        AWS_EC2_METADATA_DISABLED="true",
        HOME=str(tmp_path),
    )
    return environment


def test_a_config_file_without_credentials_does_not_pass_the_check(tmp_path) -> None:
    result = subprocess.run(
        [sys.executable, str(HERE / "aws_check.py"), "--region", "us-east-1"],
        capture_output=True,
        text=True,
        env=_no_credentials_environment(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "No AWS credentials were found" in result.stderr


def test_the_check_sends_nothing_to_aws_but_bedrock_and_credential_lookups() -> None:
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import aws_check, aws_guard, boto3;"
        "aws_guard.install(local_endpoints={}, handlers={},"
        " real_services=aws_guard.AI_SERVICES, region='us-east-1');"
        "c = boto3.client('sts', region_name='us-east-1', aws_access_key_id='a',"
        " aws_secret_access_key='b');"
        "\ntry:\n c.get_caller_identity()\nexcept Exception as e:\n print(type(e).__name__,"
        " e.response['Error']['Code'])"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(HERE)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert result.stdout.split() == ["ClientError", "NotAvailableLocally"]


# ── the launcher ────────────────────────────────────────────────────────────


FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case "$*" in
  "compose version --short") echo 2.30.0 ;;
  *aws_check.py*) exit "${AWS_CHECK_STATUS:-0}" ;;
  *local_deployment.py\\ password*) echo the-password ;;
  *"exec -T lma python3 -c"*) echo '{"status": "ok"}' ;;
esac
exit 0
"""


def _launcher(tmp_path: Path, *args: str, **settings: str) -> tuple:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "docker.log"
    log.write_text("")
    environment = _no_credentials_environment(tmp_path)
    environment.update(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        DOCKER_LOG=str(log),
        LMA_LOCAL_CONFIG=str(tmp_path / "none.env"),
        **settings,
    )
    result = subprocess.run(
        ["sh", str(REPO / "lma-local"), *args],
        capture_output=True,
        text=True,
        env=environment,
        timeout=60,
        check=False,
    )
    return result, log.read_text().splitlines()


def test_up_refuses_to_start_when_the_aws_check_fails(tmp_path) -> None:
    result, calls = _launcher(tmp_path, "up", AWS_CHECK_STATUS="1")
    assert result.returncode != 0
    assert "not starting" in result.stderr
    assert any("aws_check.py" in c for c in calls)
    assert not any(" up -d" in c for c in calls)


def test_up_checks_aws_after_building_and_before_starting(tmp_path) -> None:
    result, calls = _launcher(tmp_path, "up")
    assert result.returncode == 0, result.stderr
    build = next(i for i, c in enumerate(calls) if c.endswith(" build"))
    checked = next(i for i, c in enumerate(calls) if "aws_check.py" in c)
    started = next(i for i, c in enumerate(calls) if " up -d" in c)
    assert build < checked < started
    assert "http://127.0.0.1:8787/mcp" in result.stdout


def test_aws_off_starts_without_the_check_and_says_it_is_for_tests(tmp_path) -> None:
    result, calls = _launcher(tmp_path, "up", LMA_LOCAL_AWS="off")
    assert result.returncode == 0, result.stderr
    assert not any("aws_check.py" in c for c in calls)
    assert "for tests only" in result.stdout


@pytest.mark.parametrize("value", ["auto", "yes", ""])
def test_aws_takes_only_on_or_off(tmp_path, value) -> None:
    result, _calls = _launcher(tmp_path, "settings", LMA_LOCAL_AWS=value)
    if value == "":
        # Unset or empty is the default, on.
        assert result.returncode == 0
        assert "LMA_LOCAL_AWS=on" in result.stdout.splitlines()
    else:
        assert result.returncode != 0
        assert "on (the default) or off (for tests only)" in result.stderr


# ── the AI features ─────────────────────────────────────────────────────────


def test_the_seeded_configuration_turns_on_live_guidance_and_whiteboards() -> None:
    assistant = local_deployment.AI_FEATURES["meeting_assist"]
    assert assistant["guidance"]["defaultEnabled"] is True
    assert assistant["whiteboards"]["defaultEnabled"] is True


def test_the_ai_features_seeded_on_are_settings_of_the_shipped_schema() -> None:
    sys.path.insert(0, str(REPO / "lma-ai-stack/source/lambda_layers/configuration_layer"))
    from lma_config.store import full_section  # noqa: PLC0415

    shipped = json.loads(aws_check.SETTING_DEFAULTS.read_text())["meeting_assist"]
    baseline = {
        "guidance": {k: v["default"] for k, v in shipped["guidance"]["properties"].items()}
        if "properties" in shipped["guidance"]
        else shipped["guidance"]["default"],
        "whiteboards": {k: v["default"] for k, v in shipped["whiteboards"]["properties"].items()}
        if "properties" in shipped["whiteboards"]
        else shipped["whiteboards"]["default"],
    }
    merged = full_section(
        "meeting_assist", local_deployment.AI_FEATURES["meeting_assist"], baseline
    )
    # Turned on, and every other shipped setting of the two kept.
    assert merged["guidance"]["defaultEnabled"] is True
    assert merged["guidance"]["prompt"] == baseline["guidance"]["prompt"]
    assert merged["whiteboards"]["intervalSeconds"] == baseline["whiteboards"]["intervalSeconds"]


def test_the_assistant_features_that_need_other_aws_resources_stay_off() -> None:
    overrides = local_deployment.OVERRIDES
    for name in ("KB_ID", "TRANSCRIPT_KB_ID", "TAVILY_API_KEY_SECRET_ARN", "MCP_SERVERS_TABLE"):
        assert overrides[name] == ""
    assert overrides["IS_SENTIMENT_ANALYSIS_ENABLED"] == "false"


# ── the MCP server ──────────────────────────────────────────────────────────


def test_the_mcp_functions_run_in_the_local_deployment() -> None:
    found = local_deployment.templates.functions(extra=local_deployment.BACKEND_FUNCTIONS)
    assert found[local_mcp.AUTHORIZER]["source"].name == "mcp_api_key_authorizer"
    assert found[local_mcp.SERVER]["source"].name == "mcp_analytics"
    assert found[local_mcp.SERVER]["handler"] == "index.lambda_handler"
    # The key page's resolver is one of the API's.
    assert "MCPApiKeyManagerFunction" in local_deployment.templates.routes()["functions"]


def _policy(*effects: str) -> dict:
    return {
        "principalId": "admin",
        "policyDocument": {
            "Statement": [{"Action": "execute-api:Invoke", "Effect": e} for e in effects]
        },
        "context": {"userId": "admin", "username": "admin", "isAdmin": "true", "scope": "read"},
    }


@pytest.mark.parametrize(
    ("answer", "allowed"),
    [
        (_policy("Allow"), True),
        (_policy("Deny"), False),
        (_policy("Allow", "Deny"), False),
        ({}, False),
        (None, False),
        ({"policyDocument": {"Statement": [{"Action": "s3:GetObject", "Effect": "Allow"}]}}, False),
    ],
)
def test_a_request_passes_only_on_an_allow_of_invoke_without_a_deny(answer, allowed) -> None:
    assert local_mcp.allowed(answer) is allowed


def _invoker(answers: dict):
    calls: list = []

    def invoke(name, event):
        calls.append((name, event))
        return answers[name]

    return invoke, calls


def test_a_denied_request_is_refused_before_the_server_runs() -> None:
    invoke, calls = _invoker({local_mcp.AUTHORIZER: _policy("Deny")})
    status, _headers, body = local_mcp.answer(
        invoke, "POST", "/", {"x-api-key": "lma_x"}, {}, b"{}", "us-east-1"
    )
    assert status == 403
    assert json.loads(body)["Message"] == local_mcp.DENIED_MESSAGE
    assert [name for name, _ in calls] == [local_mcp.AUTHORIZER]
    assert calls[0][1]["type"] == "REQUEST"
    assert calls[0][1]["headers"] == {"x-api-key": "lma_x"}


def test_an_allowed_request_reaches_the_server_with_the_authorizer_context() -> None:
    reply = {"statusCode": 200, "headers": {"Content-Type": "application/json"}, "body": "{}"}
    invoke, calls = _invoker({local_mcp.AUTHORIZER: _policy("Allow"), local_mcp.SERVER: reply})
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    status, headers, payload = local_mcp.answer(
        invoke, "POST", "/", {"x-api-key": "lma_x"}, {}, body.encode(), "us-east-1"
    )
    assert (status, payload) == (200, b"{}")
    assert headers["Content-Type"] == "application/json"
    event = calls[1][1]
    assert event["httpMethod"] == "POST" and event["body"] == body
    assert event["requestContext"]["authorizer"] == {
        "userId": "admin",
        "username": "admin",
        "isAdmin": "true",
        "scope": "read",
        "principalId": "admin",
    }
    assert "methodArn" not in event


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT"])
def test_only_post_is_passed_on(method) -> None:
    invoke, calls = _invoker({})
    status, headers, _body = local_mcp.answer(invoke, method, "/", {}, {}, b"", "us-east-1")
    assert status == 405 and headers["Allow"] == "POST"
    assert calls == []


def test_a_failed_server_is_answered_without_its_error() -> None:
    def invoke(name, _event):
        if name == local_mcp.AUTHORIZER:
            return _policy("Allow")
        raise RuntimeError("secret detail")

    status, _headers, body = local_mcp.answer(invoke, "POST", "/", {}, {}, b"{}", "us-east-1")
    assert status == 502
    assert b"secret detail" not in body


def test_cognito_answers_for_the_local_user_of_the_local_pool_only() -> None:
    user = {"username": "admin", "sub": "s-1", "email": "a@b", "groups": ["Admin"]}
    specs = {local_mcp.SERVER: {"environment": {}}, local_mcp.AUTHORIZER: {"environment": {}}}
    local_mcp.configure(specs, web_url="http://127.0.0.1:8787", user=user)
    handlers = local_mcp.cognito_handlers(specs[local_mcp.AUTHORIZER]["local_user"])
    groups = handlers[("cognito-idp", "AdminListGroupsForUser")]
    get_user = handlers[("cognito-idp", "AdminGetUser")]
    pool = specs[local_mcp.AUTHORIZER]["environment"]["USER_POOL_ID"]
    assert groups({"UserPoolId": pool, "Username": "admin"}) == {"Groups": [{"GroupName": "Admin"}]}
    attributes = get_user({"UserPoolId": pool, "Username": "admin"})["UserAttributes"]
    assert {"Name": "sub", "Value": "s-1"} in attributes
    for params in (
        {"UserPoolId": pool, "Username": "another-user"},
        {"UserPoolId": "x", "Username": "admin"},
    ):
        with pytest.raises(ClientError) as caught:
            groups(params)
        assert caught.value.response["Error"]["Code"] == "UserNotFoundException"
    assert local_mcp.cognito_handlers(None) == {}


def test_the_web_ui_names_the_local_mcp_url() -> None:
    deployment = SimpleNamespace(
        transcriber_url="ws://127.0.0.1:8081/api/v1/ws", asr_local=True, region="us-east-1"
    )
    config = local_deployment.Deployment.runtime_config(deployment, "127.0.0.1:8787")
    assert config["VITE_ENABLE_MCP_SERVER"] == "true"
    assert config["VITE_MCP_SERVER_API_KEY_ENDPOINT"] == "http://127.0.0.1:8787/mcp"
    # No OAuth endpoint: a local deployment has no user pool.
    assert not config.get("VITE_MCP_SERVER_ENDPOINT")


def _mcp_app(answer_status: int = 200):
    from aiohttp import web  # noqa: PLC0415

    hosts = {"127.0.0.1:8787", "localhost:8787"}
    origins = {"http://127.0.0.1:8787", "http://localhost:8787"}

    def refused(request):
        # The server's own check (local_deployment.make_public_app's refused).
        if request.headers.get("Host", "") not in hosts:
            return web.Response(status=421)
        origin = request.headers.get("Origin")
        if origin is not None and origin not in origins:
            return web.Response(status=403)
        return None

    reply = {"statusCode": answer_status, "headers": {}, "body": '{"ok": true}'}

    def invoke(name, _event):
        return _policy("Allow") if name == local_mcp.AUTHORIZER else reply

    deployment = SimpleNamespace(pool=SimpleNamespace(invoke=invoke), region="us-east-1")
    app = web.Application()
    local_mcp.add_routes(app, deployment, refused, local_deployment.SECURITY_HEADERS)
    return app


def test_mcp_clients_without_an_origin_reach_mcp_and_its_subpaths() -> None:
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer  # noqa: PLC0415

    async def run():
        async with TestClient(TestServer(_mcp_app())) as client:
            statuses = []
            for path in ("/mcp", "/mcp/", "/mcp/anything"):
                response = await client.post(path, data=b"{}", headers={"Host": "127.0.0.1:8787"})
                statuses.append(response.status)
                assert response.headers["Cache-Control"] == "no-store"
                for name, value in local_deployment.SECURITY_HEADERS.items():
                    assert response.headers[name] == value
            response = await client.get("/mcp", headers={"Host": "127.0.0.1:8787"})
            statuses.append(response.status)
            return statuses

    assert asyncio.run(run()) == [200, 200, 200, 405]


def test_mcp_keeps_the_host_and_origin_checks() -> None:
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer  # noqa: PLC0415

    async def run():
        async with TestClient(TestServer(_mcp_app())) as client:
            other_host = await client.post("/mcp", data=b"{}", headers={"Host": "evil.example"})
            other_origin = await client.post(
                "/mcp",
                data=b"{}",
                headers={"Host": "127.0.0.1:8787", "Origin": "http://evil.example"},
            )
            return other_host.status, other_origin.status

    assert asyncio.run(run()) == (421, 403)


def test_the_compose_files_publish_no_port_for_mcp() -> None:
    import yaml  # noqa: PLC0415

    services = yaml.safe_load((REPO / "local-deployment/docker-compose.yml").read_text())[
        "services"
    ]
    # The MCP server shares the web UI's loopback port; nothing new is published.
    assert services["lma"]["ports"] == ["127.0.0.1:${LMA_LOCAL_PORT:-8787}:8787"]


# ── the AI features' scripted meeting ───────────────────────────────────────


def _scripted_records() -> list:
    import ai_smoke  # noqa: PLC0415

    tokens = {"accessToken": "a", "idToken": "i"}
    return ai_smoke.meeting_records("c-1", tokens, lambda: "2026-01-01T00:00:00.000Z")


def test_the_scripted_meeting_is_a_start_finished_segments_and_an_end() -> None:
    records = _scripted_records()
    assert records[0]["EventType"] == "START" and records[-1]["EventType"] == "END"
    segments = records[1:-1]
    assert {r["EventType"] for r in segments} == {"ADD_TRANSCRIPT_SEGMENT"}
    assert all(r["IsPartial"] is False and r["AccessToken"] == "a" for r in segments)
    assert len({r["SegmentId"] for r in segments}) == len(segments)


def test_the_scripted_meeting_is_long_enough_for_every_feature() -> None:
    shipped = json.loads(aws_check.SETTING_DEFAULTS.read_text())
    agenda_after = shipped["meeting_agenda"]["autoDeriveAfterSeconds"]["default"]
    guidance = shipped["meeting_assist"]["guidance"]["default"]
    whiteboards = shipped["meeting_assist"]["whiteboards"]["default"]
    segments = _scripted_records()[1:-1]
    # Past the agenda's derivation threshold, and more finished segments than
    # live guidance and whiteboards wait for.
    assert segments[-1]["EndTime"] > agenda_after
    assert len(segments) > max(guidance["minNewSegments"], whiteboards["minNewSegments"])


def test_the_scripted_meeting_says_the_shipped_wake_phrase() -> None:
    import re  # noqa: PLC0415

    shipped = json.loads(aws_check.SETTING_DEFAULTS.read_text())
    pattern = re.compile(shipped["meeting_assist"]["wakePhraseRegex"]["default"])
    assert any(pattern.search(r["Transcript"]) for r in _scripted_records()[1:-1])


def test_the_scripted_meeting_speakers_are_voice_labels_not_names() -> None:
    import importlib.util  # noqa: PLC0415

    path = REPO / "lma-ai-stack/source/lambda_functions/speaker_name_resolver/pure.py"
    spec = importlib.util.spec_from_file_location("speaker_naming_pure", path)
    pure = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pure)

    segments = _scripted_records()[1:-1]
    turns = pure.build_turns(segments)
    # Both voices are left for speaker naming to name.
    assert len(pure.unresolved_voices(turns, {}, turns, None)) == 2
