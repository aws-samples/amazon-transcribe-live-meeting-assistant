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


# ── an Amazon Bedrock API key instead of credentials ───────────────────────

KEY = "bedrock-api-key-dGVzdC1rZXktbm90LXJlYWw="
KEY_ENV = {"AWS_BEARER_TOKEN_BEDROCK": KEY}


def test_a_key_passes_the_check_without_credentials() -> None:
    session = _Session(credentials=False)
    lines: list = []
    checked = aws_check.check(
        "us-east-1",
        ["model-a", "model-b"],
        session_factory=session,
        environ=KEY_ENV,
        out=lines.append,
    )
    assert checked == ["model-a", "model-b"]
    assert session.clients == ["bedrock-runtime"]
    assert [c["modelId"] for c in session.calls] == ["model-a", "model-b"]
    assert any("API key found" in line for line in lines)
    assert not any(KEY in line for line in lines)


def test_a_key_alone_is_refused_for_amazon_transcribe_before_any_model_call() -> None:
    session = _Session(credentials=False)
    with pytest.raises(aws_check.CheckFailed, match="LMA_LOCAL_SPEECH=transcribe needs AWS"):
        aws_check.check(
            "us-east-1",
            ["m"],
            session_factory=session,
            environ={**KEY_ENV, "LMA_LOCAL_SPEECH": "transcribe"},
            out=str,
        )
    assert session.calls == []


def test_a_key_with_credentials_passes_for_amazon_transcribe() -> None:
    session = _Session()
    lines: list = []
    aws_check.check(
        "us-east-1",
        ["m"],
        session_factory=session,
        environ={**KEY_ENV, "LMA_LOCAL_SPEECH": "transcribe"},
        out=lines.append,
    )
    assert any("for Amazon Transcribe" in line for line in lines)


@pytest.mark.parametrize(
    "message",
    [
        "Bearer Token has expired",
        "Authentication failed: Please make sure your API Key is valid.",
        "Invalid API Key format: Base64 decoding failed",
    ],
)
def test_a_key_amazon_bedrock_refuses_asks_for_a_new_key_for_the_region(message) -> None:
    session = _Session(
        credentials=False, call_error=_client_error("AccessDeniedException", message)
    )
    with pytest.raises(aws_check.CheckFailed, match="refused your API key") as caught:
        aws_check.check("eu-west-1", ["m"], session_factory=session, environ=KEY_ENV, out=str)
    assert "LMA_LOCAL_AWS_REGION is eu-west-1" in str(caught.value)


def test_a_key_whose_identity_may_not_invoke_a_model_names_the_permissions() -> None:
    error = _client_error("AccessDeniedException", "not authorized to perform bedrock:InvokeModel")
    session = _Session(credentials=False, call_error=error)
    with pytest.raises(aws_check.CheckFailed, match="bedrock:CallWithBearerToken"):
        aws_check.check("us-east-1", ["m"], session_factory=session, environ=KEY_ENV, out=str)


@pytest.mark.parametrize(
    "version, supported",
    [("1.38.46", False), ("1.39.0", True), ("1.45.8", True), ("2.0.0rc1", True)],
)
def test_keys_need_botocore_1_39_or_later(version, supported) -> None:
    assert aws_check.botocore_supports_keys(version) is supported


def test_the_server_image_pins_a_boto3_whose_botocore_supports_keys() -> None:
    # boto3 1.N.x requires botocore 1.N.x, so the pin's minor version is botocore's.
    requirements = (REPO / "local-deployment/lma/requirements.txt").read_text().splitlines()
    pin = next(line for line in requirements if line.startswith("boto3=="))
    assert aws_check.botocore_supports_keys(pin.split("==", 1)[1])


def test_a_failed_check_never_prints_the_key(tmp_path, capsys, monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise aws_check.CheckFailed(f"something about {KEY}")

    monkeypatch.setattr(aws_check, "check", fail)
    monkeypatch.setattr(aws_check.aws_guard, "install", lambda **_kwargs: None)
    assert aws_check.main(["--region", "us-east-1"], environ=KEY_ENV) == 1
    captured = capsys.readouterr()
    assert KEY not in captured.err + captured.out
    assert aws_check.aws_guard.REDACTED in captured.err


def test_redaction_covers_the_key_in_the_environment_and_any_short_term_key() -> None:
    long_term = "ABSKexamplelongtermkeyvalue0123456789"
    text = f"a {long_term} b bedrock-api-key-YWJj+/= c"
    redacted = aws_check.aws_guard.redact(text, {"AWS_BEARER_TOKEN_BEDROCK": long_term})
    assert long_term not in redacted
    assert "bedrock-api-key-" not in redacted
    assert redacted.count(aws_check.aws_guard.REDACTED) == 2


def test_the_log_filter_redacts_the_key_from_messages_and_tracebacks(monkeypatch) -> None:
    import logging  # noqa: PLC0415

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", KEY)
    try:
        raise RuntimeError(f"header Bearer {KEY}")
    except RuntimeError:
        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "token %s", (KEY,), sys.exc_info()
        )
    assert aws_check.aws_guard.RedactingFilter().filter(record)
    formatted = logging.Formatter().format(record)
    assert KEY not in formatted
    assert aws_check.aws_guard.REDACTED in formatted


def test_the_log_filter_redacts_the_stack_and_extra_fields(monkeypatch) -> None:
    import logging  # noqa: PLC0415

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", KEY)
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "plain", (), None, sinfo=KEY)
    record.header = f"Bearer {KEY}"
    record.request = {"headers": {"Authorization": f"Bearer {KEY}"}, "ids": [KEY, 1]}
    aws_check.aws_guard.RedactingFilter().filter(record)
    assert KEY not in record.stack_info
    assert KEY not in record.header
    assert KEY not in json.dumps(record.request)
    assert record.request["ids"][1] == 1


def test_the_log_filter_redacts_a_malformed_record_the_handler_reports(tmp_path) -> None:
    # More arguments than the format takes, the key among them: logging reports
    # the record on stderr instead of raising, and the report holds no key.
    script = (
        "import sys, os, logging; sys.path.insert(0, sys.argv[1]);"
        "import aws_guard;"
        "logging.basicConfig(stream=sys.stdout, format='%(message)s');"
        "aws_guard.redact_logs();"
        "logging.getLogger('t').warning('one %s', 'a', os.environ['AWS_BEARER_TOKEN_BEDROCK']);"
        "print('carried on')"
    )
    result = _run_with_key_only(script, tmp_path)
    assert "carried on" in result.stdout
    assert "Logging error" in result.stderr
    assert KEY not in result.stdout + result.stderr


def test_a_function_logger_with_its_own_handler_is_redacted_too(tmp_path) -> None:
    # As AWS Lambda Powertools' Logger: a handler of its own, made after the
    # server set up its logging, and no propagation to the root logger.
    script = (
        "import sys, logging; sys.path.insert(0, sys.argv[1]);"
        "import aws_guard;"
        "logging.basicConfig(stream=sys.stdout, format='%(message)s');"
        "early = logging.getLogger('early'); early.propagate = False;"
        "early.addHandler(logging.StreamHandler(sys.stdout));"
        "aws_guard.redact_logs();"
        "late = logging.getLogger('service'); late.propagate = False;"
        "late.addHandler(logging.StreamHandler(sys.stdout));"
        "import os; key = os.environ['AWS_BEARER_TOKEN_BEDROCK'];"
        "early.warning('early %s', key); late.warning('late %s', key);"
        "logging.getLogger().warning('root %s', key)"
    )
    result = _run_with_key_only(script, tmp_path)
    assert KEY not in result.stdout + result.stderr
    assert result.stdout.count(aws_check.aws_guard.REDACTED) == 3


def test_a_key_refused_with_a_credential_error_code_is_named_as_the_key() -> None:
    session = _Session(credentials=False, call_error=_client_error("UnrecognizedClientException"))
    with pytest.raises(aws_check.CheckFailed, match="refused your API key"):
        aws_check.check("us-east-1", ["m"], session_factory=session, environ=KEY_ENV, out=str)


def _run_with_key_only(script: str, tmp_path: Path) -> subprocess.CompletedProcess:
    environment = _no_credentials_environment(tmp_path)
    environment.update(KEY_ENV, AWS_DEFAULT_REGION="us-east-1")
    return subprocess.run(
        [sys.executable, "-c", script, str(HERE)],
        capture_output=True,
        text=True,
        env=environment,
        timeout=60,
        check=True,
    )


def test_bedrock_calls_with_a_key_are_sent_as_a_bearer_token_through_the_guard(tmp_path) -> None:
    # botocore authenticates with the key, not credentials (there are none), and
    # the guard lets the call through: the request is caught before it is sent.
    script = (
        "import sys, json; sys.path.insert(0, sys.argv[1]);"
        "import aws_guard, boto3;"
        "aws_guard.install(local_endpoints={}, handlers={},"
        " real_services=aws_guard.AI_SERVICES, region='us-east-1');"
        "c = boto3.client('bedrock-runtime');"
        "seen = {};"
        "\ndef stop(request, **_):\n"
        " seen['auth'] = request.headers.get('Authorization').decode()\n"
        " raise SystemExit(print(json.dumps(seen)))\n"
        "c.meta.events.register('before-send', stop);"
        "c.converse(modelId='m', messages=[{'role': 'user', 'content': [{'text': 'x'}]}])"
    )
    result = _run_with_key_only(script, tmp_path)
    assert json.loads(result.stdout) == {"auth": f"Bearer {KEY}"}


def test_the_guard_refuses_other_aws_calls_when_only_a_key_is_set(tmp_path) -> None:
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import aws_guard, boto3;"
        "aws_guard.install(local_endpoints={}, handlers={},"
        " real_services=aws_guard.AI_SERVICES, region='us-east-1');"
        "calls = [('sts', 'get_caller_identity', {}), ('transcribe', 'list_vocabularies', {}),"
        " ('bedrock', 'list_foundation_models', {}),"
        " ('bedrock-agent-runtime', 'retrieve', {'knowledgeBaseId': 'ABCDEFGHIJ',"
        " 'retrievalQuery': {'text': 'x'}}), ('s3', 'list_buckets', {})]"
        "\nfor service, op, params in calls:\n"
        " try:\n  getattr(boto3.client(service), op)(**params)\n"
        " except Exception as e:\n  print(service, e.response['Error']['Code'])"
    )
    result = _run_with_key_only(script, tmp_path)
    assert result.stdout.split("\n")[:-1] == [
        f"{s} NotAvailableLocally"
        for s in ("sts", "transcribe", "bedrock", "bedrock-agent-runtime", "s3")
    ]


def test_up_with_a_key_names_it_and_never_puts_it_on_a_command_line(tmp_path) -> None:
    result, calls = _launcher(tmp_path, "up", **KEY_ENV)
    assert result.returncode == 0, result.stderr
    assert "Amazon Bedrock: on (Amazon Bedrock API key)" in result.stdout
    assert "Checking that your Amazon Bedrock API key can use Amazon Bedrock" in result.stdout
    assert any("docker-compose.aws.yml" in c for c in calls)
    assert all(KEY not in c for c in calls)
    assert KEY not in result.stdout + result.stderr


def test_up_with_credentials_still_names_credentials(tmp_path) -> None:
    result, _calls = _launcher(tmp_path, "up")
    assert result.returncode == 0, result.stderr
    assert "Amazon Bedrock: on (AWS credentials)" in result.stdout


def test_an_empty_key_is_not_a_key(tmp_path) -> None:
    result, _calls = _launcher(tmp_path, "up", AWS_BEARER_TOKEN_BEDROCK="")
    assert result.returncode == 0, result.stderr
    assert "on (AWS credentials)" in result.stdout


def test_a_key_in_the_settings_file_is_refused(tmp_path) -> None:
    # _launcher reads its settings from tmp_path / "none.env".
    (tmp_path / "none.env").write_text(f"LMA_LOCAL_PORT=9000\nAWS_BEARER_TOKEN_BEDROCK={KEY}\n")
    result, calls = _launcher(tmp_path, "up")
    assert result.returncode != 0
    assert "export the key in your shell" in result.stderr
    assert KEY not in result.stdout + result.stderr
    assert not any(" up -d" in c for c in calls)


def test_the_settings_never_print_the_key(tmp_path) -> None:
    result, _calls = _launcher(tmp_path, "settings", **KEY_ENV)
    assert result.returncode == 0, result.stderr
    assert KEY not in result.stdout + result.stderr


def test_the_banner_says_which_way_bedrock_is_reached() -> None:
    assert local_deployment.bedrock_description(True, KEY_ENV) == (
        "on, with your Amazon Bedrock API key"
    )
    assert local_deployment.bedrock_description(True, {}) == "on, with your AWS credentials"
    assert local_deployment.bedrock_description(False, KEY_ENV).startswith("off")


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
