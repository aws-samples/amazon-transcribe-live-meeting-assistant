# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of local mode (scripts/local): the bind and endpoint checks, the
dev tokens, the IAM route's signature check, the template reader, the local
invoker and the server's Host and Origin checks. No AWS and no emulator; the
round trip through a running server is test_local_smoke.py."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import api_server  # noqa: E402
import bootstrap_tables  # noqa: E402
import local_auth  # noqa: E402
import templates  # noqa: E402
from local_invoker import LocalInvoker  # noqa: E402

sys.path.insert(0, str(templates.CONFIGURATION_LAYER))
sys.path.insert(0, str(templates.AI_STACK / "source" / "lambda_functions" / "api_authorizer"))


# ── binding and endpoints ───────────────────────────────────────────────────


def test_binds_loopback_only():
    assert api_server.check_bind("127.0.0.1") == "127.0.0.1"


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "::1", "192.168.1.10", "10.0.0.1", "localhost", "", "127.0.0.2"]
)
def test_refuses_every_other_bind_address(host):
    with pytest.raises(api_server.StartupRefused):
        api_server.check_bind(host)


def test_cli_refuses_a_non_loopback_host(monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://127.0.0.1:9297")
    with pytest.raises(api_server.StartupRefused):
        api_server.main(["serve", "--host", "0.0.0.0", "--auth", "dev"])


def test_requires_local_endpoints_for_every_service():
    local = {"AWS_ENDPOINT_URL": "https://127.0.0.1:9297"}
    bootstrap_tables.require_local_endpoints(environ=local)
    bootstrap_tables.require_local_endpoints(
        environ={**local, "AWS_ENDPOINT_URL_DYNAMODB": "http://localhost:8000"}
    )
    with pytest.raises(SystemExit):
        bootstrap_tables.require_local_endpoints(environ={})
    with pytest.raises(SystemExit):
        bootstrap_tables.require_local_endpoints(
            environ={
                **local,
                "AWS_ENDPOINT_URL_DYNAMODB": "https://dynamodb.us-east-1.amazonaws.com",
            }
        )
    with pytest.raises(SystemExit):
        bootstrap_tables.require_local_endpoints(
            environ={
                **local,
                "AWS_ENDPOINT_URL_COGNITO_IDENTITY_PROVIDER": "https://cognito-idp.us-east-1.amazonaws.com",
            }
        )
    with pytest.raises(SystemExit):
        # Service-specific local endpoints alone leave every other service on AWS.
        bootstrap_tables.require_local_endpoints(
            environ={
                "AWS_ENDPOINT_URL_DYNAMODB": "http://localhost:8000",
                "AWS_ENDPOINT_URL_S3": "https://127.0.0.1:9297",
                "AWS_ENDPOINT_URL_SECRETSMANAGER": "https://127.0.0.1:9297",
            }
        )


def test_cognito_mode_needs_a_pool_and_client(monkeypatch):
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://127.0.0.1:9297")
    monkeypatch.delenv("LMA_LOCAL_USER_POOL_ID", raising=False)
    monkeypatch.delenv("LMA_LOCAL_CLIENT_ID", raising=False)
    monkeypatch.delenv("LMA_LOCAL_AUTH", raising=False)
    with pytest.raises(api_server.StartupRefused):
        api_server.main(["serve"])


def test_cognito_issuer():
    assert (
        api_server.cognito_issuer("us-west-2_AbC123")
        == "https://cognito-idp.us-west-2.amazonaws.com/us-west-2_AbC123"
    )
    with pytest.raises(api_server.StartupRefused):
        api_server.cognito_issuer("not-a-pool")


# ── dev tokens ──────────────────────────────────────────────────────────────


def test_dev_key_is_created_owner_only_and_reused(tmp_path):
    path = tmp_path / "home" / "dev-signing-key.pem"
    first = local_auth.load_or_create_dev_key(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    second = local_auth.load_or_create_dev_key(path)
    assert first.private_numbers() == second.private_numbers()


def test_dev_key_readable_by_others_is_refused(tmp_path):
    path = tmp_path / "dev-signing-key.pem"
    local_auth.load_or_create_dev_key(path)
    os.chmod(path, 0o644)
    with pytest.raises(PermissionError):
        local_auth.load_or_create_dev_key(path)


def _verify(token, jwks_document):
    import id_tokens  # noqa: PLC0415

    jwks = id_tokens.Jwks(local_auth.DEV_ISSUER, fetch=lambda _url: jwks_document)
    return id_tokens.verify_id_token(
        token, issuer=local_auth.DEV_ISSUER, client_ids=[local_auth.DEV_CLIENT_ID], jwks=jwks
    )


def test_dev_token_passes_the_api_authorizer_check(tmp_path):
    key = local_auth.load_or_create_dev_key(tmp_path / "k.pem")
    token = local_auth.mint_dev_token(key, "alice@example.com", "User")
    claims = _verify(token, local_auth.dev_jwks_document(key))
    assert claims["cognito:username"] == "alice@example.com"
    assert claims["cognito:groups"] == ["User"]
    assert claims["token_use"] == "id"


def test_dev_token_signed_with_another_key_is_rejected(tmp_path):
    import id_tokens  # noqa: PLC0415

    key = local_auth.load_or_create_dev_key(tmp_path / "a.pem")
    other = local_auth.load_or_create_dev_key(tmp_path / "b.pem")
    token = local_auth.mint_dev_token(other, "mallory@example.com", "Admin")
    with pytest.raises(id_tokens.TokenRejected):
        _verify(token, local_auth.dev_jwks_document(key))


def test_expired_dev_token_is_rejected(tmp_path):
    import id_tokens  # noqa: PLC0415

    key = local_auth.load_or_create_dev_key(tmp_path / "k.pem")
    token = local_auth.mint_dev_token(key, "alice@example.com", "User", now=time.time() - 7200)
    with pytest.raises(id_tokens.TokenRejected):
        _verify(token, local_auth.dev_jwks_document(key))


def test_dev_token_role_must_be_an_lma_role(tmp_path):
    key = local_auth.load_or_create_dev_key(tmp_path / "k.pem")
    with pytest.raises(ValueError):
        local_auth.mint_dev_token(key, "alice@example.com", "Owner")


# ── SigV4 on the IAM route ──────────────────────────────────────────────────


class _Credentials:
    def __init__(self, access_key="AKIDLOCAL", secret_key="secret-local", token=None):
        self.access_key, self.secret_key, self.token = access_key, secret_key, token


URL = "https://127.0.0.1:8787/iam/op/getCall"
BODY = b'{"arguments": {"CallId": "c1"}}'


def _sign(credentials, url=URL, body=BODY, region="us-east-1"):
    from botocore.auth import SigV4Auth  # noqa: PLC0415
    from botocore.awsrequest import AWSRequest  # noqa: PLC0415

    request = AWSRequest(
        method="POST", url=url, data=body, headers={"Content-Type": "application/json"}
    )
    SigV4Auth(credentials, "execute-api", region).add_auth(request)
    headers = {k.lower(): v for k, v in request.headers.items()}
    headers["host"] = "127.0.0.1:8787"
    return headers


def test_accepts_a_request_signed_with_the_server_credentials():
    creds = _Credentials()
    assert local_auth.verify_sigv4("POST", URL, _sign(creds), BODY, creds) == "AKIDLOCAL"


def test_accepts_a_session_signature_with_its_token():
    creds = _Credentials(token="session-token")
    assert local_auth.verify_sigv4("POST", URL, _sign(creds), BODY, creds) == "AKIDLOCAL"


@pytest.mark.parametrize(
    "change",
    ["body", "field", "other key", "other secret", "unsigned", "no token", "stale", "garbled"],
)
def test_rejects_requests_not_signed_by_the_server_credentials(change):
    creds = _Credentials()
    headers = _sign(creds)
    body, url, server = BODY, URL, creds
    if change == "body":
        body = b'{"arguments": {"CallId": "c2"}}'
    elif change == "field":
        url = "https://127.0.0.1:8787/iam/op/deleteCall"
    elif change == "other key":
        headers = _sign(_Credentials(access_key="AKIDOTHER"))
    elif change == "other secret":
        headers = _sign(_Credentials(secret_key="another-secret"))
    elif change == "unsigned":
        headers.pop("authorization")
    elif change == "no token":
        server = _Credentials(token="session-token")
    elif change == "stale":
        old = datetime.fromtimestamp(time.time() - 3600, tz=timezone.utc)
        headers = _sign(creds)
        headers["x-amz-date"] = old.strftime("%Y%m%dT%H%M%SZ")
    elif change == "garbled":
        headers["authorization"] = headers["authorization"].replace("Signature=", "Signature=0")
    with pytest.raises(local_auth.SignatureRejected):
        local_auth.verify_sigv4("POST", url, headers, body, server)


def test_rejects_without_server_credentials():
    creds = _Credentials()
    with pytest.raises(local_auth.SignatureRejected):
        local_auth.verify_sigv4("POST", URL, _sign(creds), BODY, None)


# ── templates ───────────────────────────────────────────────────────────────


def test_tables_come_from_the_templates():
    tables = templates.tables()
    assert {"EventSourcingTable", "VirtualParticipantTable", "RealtimeTable"} <= set(tables)
    assert [i["IndexName"] for i in tables["EventSourcingTable"]["GlobalSecondaryIndexes"]] == [
        "TypeDateIndex"
    ]
    realtime = tables["RealtimeTable"]
    assert realtime["_ttl"] == "ExpiresAt"
    assert realtime["GlobalSecondaryIndexes"][0]["IndexName"] == "ByUser"
    for arguments in tables.values():
        assert arguments["BillingMode"] == "PAY_PER_REQUEST"
        assert "SSESpecification" not in arguments


def test_every_routed_function_has_local_source():
    functions = templates.functions()
    assert set(functions) == set(templates.routes()["functions"])
    for spec in functions.values():
        module = spec["handler"].rpartition(".")[0].replace(".", "/") + ".py"
        assert (Path(spec["source"]) / module).is_file(), spec


def test_resolve_template_values():
    names = {"EventSourcingTable": "lma-local-EventSourcingTable", "AWS::Region": "us-east-1"}
    defaults = {"LogLevel": "INFO"}
    assert (
        templates.resolve({"Ref": "EventSourcingTable"}, names, defaults)
        == names["EventSourcingTable"]
    )
    assert templates.resolve({"Ref": "LogLevel"}, names, defaults) == "INFO"
    assert templates.resolve({"Ref": "Unknown"}, names, defaults) is None
    assert templates.resolve({"Fn::Sub": "x-${AWS::Region}"}, names, defaults) == "x-us-east-1"
    assert templates.resolve({"Fn::Sub": "x-${Missing}"}, names, defaults) is None
    assert (
        templates.resolve(
            {"Fn::Sub": ["${A}/${LogLevel}", {"A": {"Ref": "AWS::Region"}}]}, names, defaults
        )
        == "us-east-1/INFO"
    )
    assert templates.resolve({"Fn::GetAtt": ["Thing", "Arn"]}, names, defaults) is None
    assert templates.resolve({"Fn::GetAtt": ["T", "Out"]}, {"T.Out": "v"}, defaults) == "v"
    assert templates.resolve({"Fn::If": ["Cond", "yes", "no"]}, names, defaults) == "yes"
    assert templates.resolve(True, names, defaults) == "true"


# ── the local invoker ───────────────────────────────────────────────────────

SPEC = {
    "Fn": {
        "source": "/nowhere",
        "handler": "index.handler",
        "layers": [],
        "environment": {"TABLE": {"Ref": "EventSourcingTable"}, "UNRESOLVED": {"Ref": "Nope"}},
    }
}


def test_invoker_runs_the_handler_with_its_environment_and_restores_it(monkeypatch):
    monkeypatch.delenv("TABLE", raising=False)
    seen = {}

    def handler(event, context):
        seen["table"] = os.environ.get("TABLE")
        seen["unresolved"] = os.environ.get("UNRESOLVED")
        seen["function"] = context.function_name
        return {"echo": event}

    invoker = LocalInvoker(
        {"EventSourcingTable": "local-table"}, functions=SPEC, loader=lambda _n, _s: handler
    )
    assert invoker.deployed("Fn") and not invoker.deployed("Other")
    assert invoker.invoke("Fn", {"a": 1}) == {"echo": {"a": 1}}
    assert seen == {"table": "local-table", "unresolved": None, "function": "Fn"}
    assert "TABLE" not in os.environ


def test_invoker_reports_a_raising_handler_as_lambda_does():
    from lma_api.ops import LambdaError  # noqa: PLC0415

    def handler(event, context):
        raise ValueError("bad input")

    invoker = LocalInvoker({}, functions=SPEC, loader=lambda _n, _s: handler)
    with pytest.raises(LambdaError) as raised:
        invoker.invoke("Fn", {})
    assert raised.value.error_type == "ValueError"


def test_invoker_answers_a_function_it_cannot_import():
    from lma_api.errors import ApiError  # noqa: PLC0415

    def loader(_name, _spec):
        raise ImportError("needs a package local mode does not install")

    invoker = LocalInvoker({}, functions=SPEC, loader=loader)
    with pytest.raises(ApiError) as raised:
        invoker.invoke("Fn", {})
    assert raised.value.status == 501 and raised.value.error_type == "NotAvailableLocally"
    with pytest.raises(ApiError) as missing:
        invoker.invoke("Other", {})
    assert missing.value.status == 404


def test_invoker_allows_a_function_to_call_another():
    invoker = LocalInvoker({}, functions={**SPEC, "Inner": dict(SPEC["Fn"])}, loader=None)
    invoker._loader = lambda name, _s: (  # noqa: SLF001
        (lambda e, c: invoker.invoke("Inner", {"from": "outer"}))
        if name == "Fn"
        else (lambda e, c: {"inner": e})
    )
    assert invoker.invoke("Fn", {}) == {"inner": {"from": "outer"}}


def test_invoker_imports_a_real_resolver():
    """The loader imports a real function module from its source directory."""
    spec = templates.functions()["MeetingReopenResolverFunction"]
    from local_invoker import _import_handler  # noqa: PLC0415

    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    handler = _import_handler("MeetingReopenResolverFunction", spec)
    assert callable(handler)
    assert str(spec["source"]) not in sys.path


# ── the server's Host and Origin checks ─────────────────────────────────────


class _FakeApi:
    allowed_origins = ["http://localhost:5173"]

    def serve_rest(self, field, headers, body):
        return 200, {"Content-Type": "application/json"}, json.dumps({"field": field}).encode()


def _client_requests(calls):
    from aiohttp.test_utils import TestClient, TestServer  # noqa: PLC0415

    async def go():
        server = TestServer(api_server.make_app(_FakeApi(), lambda: hosts))
        async with TestClient(server) as client:
            hosts.add(f"127.0.0.1:{server.port}")
            out = []
            for headers in calls:
                answer = await client.post("/op/getCall", data=b"{}", headers=headers)
                out.append((answer.status, answer.headers.get("Access-Control-Allow-Origin")))
            preflight = await client.options(
                "/op/getCall", headers={"Origin": "http://localhost:5173"}
            )
            out.append((preflight.status, preflight.headers.get("Access-Control-Allow-Origin")))
            return out

    hosts: set = set()
    return asyncio.run(go())


def test_server_takes_its_own_host_and_allowed_origins_only():
    results = _client_requests(
        [
            {},
            {"Origin": "http://localhost:5173"},
            {"Origin": "https://example.com"},
            {"Host": "other-name.example:8787"},
        ]
    )
    assert results[0] == (200, None)
    assert results[1] == (200, "http://localhost:5173")
    assert results[2][0] == 403
    assert results[3][0] == 421
    assert results[4] == (204, "http://localhost:5173")
