# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests of the REST dispatcher's wiring (no AWS).

The request path is tested in the configuration layer
(``lma_api/test_lma_api.py``); these cover the module: the pagination secret is
read from Secrets Manager into the process (not the function's configuration),
the field map is read from SSM, and each request writes one access line that
holds no token, header or argument.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import boto3
import pytest

HERE = Path(__file__).resolve().parent
LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
ENV = {
    "LMA_API_TOKEN_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:t",
    "FIELD_FUNCTION_MAP_PARAM": "/lma/test/api/field-functions",
    "EVENT_SOURCING_TABLE": "meetings",
    "VIRTUAL_PARTICIPANT_TABLE": "vps",
    "REALTIME_TABLE": "realtime",
    "REALTIME_MANAGEMENT_ENDPOINT": "https://ws123.execute-api.us-east-1.amazonaws.com/live",
}


class _FakeClients:
    """boto3.client stand-in for the module's import: answers the two reads it makes."""

    def __init__(self) -> None:
        self.calls: list = []
        self._real = boto3.client

    def __call__(self, service: str, *args, **kwargs):
        if service == "secretsmanager":
            outer = self

            class Secrets:
                def get_secret_value(self, SecretId):  # noqa: N803 - boto3's name
                    outer.calls.append(("secret", SecretId))
                    return {"SecretString": "signing-secret"}

            return Secrets()
        if service == "ssm":
            outer = self

            class Ssm:
                def get_parameter(self, Name):  # noqa: N803 - boto3's name
                    outer.calls.append(("ssm", Name))
                    return {"Parameter": {"Value": json.dumps({"F": "arn:aws:lambda:x"})}}

            return Ssm()
        return self._real(service, *args, **kwargs)


@pytest.fixture(scope="module")
def index():
    fake = _FakeClients()
    saved = {k: os.environ.get(k) for k in ENV}
    os.environ.update(ENV)
    original = boto3.client
    boto3.client = fake
    try:
        sys.path.insert(0, str(LAYER))
        spec = importlib.util.spec_from_file_location("api_dispatcher_index", HERE / "index.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    finally:
        boto3.client = original
    module.FAKE = fake
    yield module
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_the_pagination_secret_is_read_into_the_process(index) -> None:
    assert ("secret", ENV["LMA_API_TOKEN_SECRET_ARN"]) in index.FAKE.calls
    assert os.environ["LMA_API_TOKEN_SECRET"] == "signing-secret"


def test_the_field_map_is_read_from_its_parameter(index) -> None:
    assert ("ssm", ENV["FIELD_FUNCTION_MAP_PARAM"]) in index.FAKE.calls
    assert index.DISPATCHER.invoker.functions == {"F": "arn:aws:lambda:x"}


def test_each_request_writes_one_access_line_without_secrets(index, caplog) -> None:
    caplog.set_level("INFO")
    event = {
        "resource": "/op/{field}",
        "pathParameters": {"field": "getCall"},
        "headers": {"Authorization": "eyJ.secret-token.sig", "Origin": "https://x.example"},
        "body": json.dumps({"arguments": {"CallId": "private-argument"}}),
        "requestContext": {"requestId": "r-1", "authorizer": {}},
    }
    answer = index.handler(event, None)
    assert answer["statusCode"] == 403  # no verified caller in the event
    lines = [r.getMessage() for r in caplog.records if '"access"' in r.getMessage()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["field"] == "getCall" and record["auth"] == "cognito" and record["status"] == 403
    assert "secret-token" not in caplog.text and "private-argument" not in caplog.text


def test_the_rest_apis_function_serves_no_backend_caller(index, caplog) -> None:
    """Without a backend function's configuration, a direct invocation is refused."""
    caplog.set_level("INFO")
    assert index.BACKEND_CALLER is None

    class Context:
        aws_request_id = "r-2"

    answer = index.backend_handler(
        {"field": "getCall", "arguments": {"CallId": "private-argument"}}, Context()
    )
    assert answer["statusCode"] == 403
    lines = [r.getMessage() for r in caplog.records if '"r-2"' in r.getMessage()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["auth"] == "backend" and record["field"] == "getCall" and record["status"] == 403
    assert "private-argument" not in caplog.text


def test_a_backend_function_reads_its_caller_from_its_configuration(monkeypatch) -> None:
    from lma_api import backend  # noqa: PLC0415 - the layer is on the path once index loads

    monkeypatch.setenv(backend.CALLER_ENV, "transcriber")
    monkeypatch.setenv(
        backend.IDENTITY_ARN_ENV, "arn:aws:sts::123456789012:assumed-role/Role/transcriber"
    )
    monkeypatch.setenv(backend.FIELDS_ENV, "getCall")
    caller = backend.caller_from_environment()
    assert caller is not None and caller.allowed == frozenset({"getCall"})


def test_a_backend_server_error_is_counted_per_caller(index, monkeypatch) -> None:
    lines: list = []
    monkeypatch.setenv("METRIC_NAMESPACE", "LMA-Test")
    index._server_error_metric("transcriber", sink=lines.append)
    (record,) = [json.loads(line) for line in lines]
    assert record[index.SERVER_ERROR_METRIC] == 1 and record["Caller"] == "transcriber"
    (directive,) = record["_aws"]["CloudWatchMetrics"]
    assert directive["Namespace"] == "LMA-Test" and directive["Dimensions"] == [[], ["Caller"]]
    monkeypatch.delenv("METRIC_NAMESPACE")
    index._server_error_metric("transcriber", sink=lines.append)
    assert len(lines) == 1


def test_a_backend_request_that_fails_is_counted(index, monkeypatch, capsys) -> None:
    monkeypatch.setenv("METRIC_NAMESPACE", "LMA-Test")
    monkeypatch.setattr(
        index.DISPATCHER, "handle_backend", lambda event, caller: {"statusCode": 500, "body": "{}"}
    )
    index.backend_handler({"field": "getCall", "arguments": {}}, None)
    assert index.SERVER_ERROR_METRIC in capsys.readouterr().out
    monkeypatch.setattr(
        index.DISPATCHER, "handle_backend", lambda event, caller: {"statusCode": 403, "body": "{}"}
    )
    index.backend_handler({"field": "getCall", "arguments": {}}, None)
    assert index.SERVER_ERROR_METRIC not in capsys.readouterr().out
