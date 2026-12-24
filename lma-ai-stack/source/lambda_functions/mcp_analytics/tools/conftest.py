# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Fixtures for the meeting tool tests: the tables, the LMA API and Lambda, faked.

Nothing here reaches AWS. A tool's reads of the EventSourcing and Virtual
Participant tables are answered from lists of rows; its LMA API requests and
Lambda invocations are recorded and answered with what a test sets. The fakes
themselves are in _meeting_fakes.py.
"""

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("LOG_LEVEL", "WARNING")

# The configuration layer the deployed function carries (lma_speakers,
# lma_chat_links), and the function's own directory for `tools.*`.
HERE = Path(__file__).resolve().parent
LAYER = HERE.parents[2] / "lambda_layers" / "configuration_layer"
for _path in (str(LAYER), str(HERE.parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from tools._meeting_fakes import FakeTable, Recorder  # noqa: E402


@pytest.fixture(autouse=True)
def api_requests_through_requests_post(monkeypatch):
    """Send the API client's HTTP requests through ``requests.post``.

    The tools reach the LMA API through ``lma_api_client`` (tools/appsync_client.py),
    which posts one field to the REST API's IAM route. Several tests here stand
    in for the HTTP request by replacing ``requests.post`` (looked up on each
    request, so a test's replacement applies) and speak GraphQL's envelope:
    they read the request's ``variables`` and answer ``{"data": {field: ...}}``
    or ``{"errors": [...]}``. This bridge gives them the field's arguments as
    ``variables`` and turns their answer into the REST API's (the field's value,
    or the errors with a 400). Without a replacement no request leaves the
    process: the AWS guard in lma-ai-stack/conftest.py refuses it.
    """
    import json

    import lma_api_client  # noqa: PLC0415

    def send(method, url, body, headers, timeout):  # noqa: ARG001
        import requests  # noqa: PLC0415

        field = url.rsplit("/", 1)[-1]
        arguments = json.loads(body or b"{}").get("arguments") or {}
        envelope = json.dumps({"field": field, "variables": arguments}).encode()
        response = requests.post(url, data=envelope, headers=headers, timeout=timeout)
        status = getattr(response, "status_code", 200)
        status = status if isinstance(status, int) else 200
        answer = response.json()
        if isinstance(answer, dict) and answer.get("errors"):
            return (status if status >= 400 else 400), json.dumps(
                {"errors": answer["errors"]}
            ).encode()
        if isinstance(answer, dict) and isinstance(answer.get("data"), dict):
            return status, json.dumps(answer["data"].get(field)).encode()
        return status, json.dumps(answer).encode()

    monkeypatch.setattr(lma_api_client, "_urllib3_send", send)


class RequestCounter:
    """The daily request count's conditional update (lma_request_limits), as DynamoDB applies it."""

    def __init__(self):
        self.counts = {}

    def update_item(self, **kwargs):
        from botocore.exceptions import ClientError

        key = (kwargs["Key"]["PK"]["S"], kwargs["Key"]["SK"]["S"])
        values = kwargs["ExpressionAttributeValues"]
        count = self.counts.get(key, 0)
        if ":limit" in values:
            if count >= int(values[":limit"]["N"]):
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "Update")
            self.counts[key] = count + 1
        else:
            self.counts[key] = count - 1
        return {}


@pytest.fixture
def calls_table(monkeypatch):
    """The EventSourcing table every tool reads; its daily request counts are `table.requests`."""
    from tools import access, ask_assistant, transcript_rows

    table = FakeTable()
    for module in (access, ask_assistant, transcript_rows):
        monkeypatch.setattr(module, "calls_table", lambda: table)
    table.requests = RequestCounter()
    monkeypatch.setattr(ask_assistant, "counter_client", lambda: table.requests)
    monkeypatch.setenv("CALLS_TABLE", "calls")
    return table


@pytest.fixture
def vp_table(monkeypatch):
    """The Virtual Participant table."""
    from tools import virtual_participants

    table = FakeTable()
    monkeypatch.setattr(virtual_participants, "vp_table", lambda: table)
    return table


@pytest.fixture
def appsync(monkeypatch):
    """The LMA API, for every module that sends a request."""
    from tools import (
        consent,
        guidance,
        meeting_actions,
        meeting_agenda,
        meeting_record,
        notifications,
        preparation,
        virtual_participants,
        whiteboards,
    )

    recorder = Recorder()
    for module in (
        consent,
        guidance,
        meeting_actions,
        meeting_agenda,
        meeting_record,
        notifications,
        preparation,
        virtual_participants,
        whiteboards,
    ):
        monkeypatch.setattr(module, "graphql", recorder.graphql)
    return recorder


@pytest.fixture
def lambdas(monkeypatch):
    """Direct Lambda invocations."""
    from tools import ask_assistant, meeting_actions, meeting_export

    recorder = Recorder()
    for module in (meeting_actions, meeting_export):
        monkeypatch.setattr(module, "invoke_function", recorder.invoke)
    monkeypatch.setattr(ask_assistant, "invoke_function_async", recorder.invoke)
    monkeypatch.setenv("MEETING_ARCHIVE_FUNCTION", "archive-fn")
    monkeypatch.setenv("MEETING_CONTROLS_FUNCTION", "controls-fn")
    monkeypatch.setenv("SUMMARY_REGENERATOR_FUNCTION", "summary-fn")
    monkeypatch.setenv("ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN", "assistant-fn")
    return recorder
