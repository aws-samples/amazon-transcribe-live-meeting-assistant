# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed backend API functions of the transcriber and the Virtual Participant.

The WebSocket transcriber and the Virtual Participant run inside the VPC and
reach the LMA API by invoking a function of their own (the AI stack's
``TranscriberBackendApiFunction`` and ``VirtualParticipantBackendApiFunction``)
rather than the REST API. Read-only, seconds, runs against any stack:

``test_each_task_role_invokes_its_own_api_function_and_calls_no_iam_route``
    The task role's inline policies grant ``lambda:InvokeFunction`` on the ARN
    the main stack passed as ``LMAApiFunctionArn``, and no ``execute-api:Invoke``.

``test_the_transcribers_api_function_serves_its_fields_and_refuses_others``
    A meeting read (``getCall`` of a meeting that does not exist) is answered
    with 200 and null; a field not on the transcriber's list, and an event that
    names an identity, are refused with 403 as the IAM route refuses them.

``test_the_virtual_participants_api_function_refuses_the_operator_mutations``
    ``reopenMeeting`` is refused (its field list leaves it out).

That the transcriber streams through its function end to end is covered by
``test_ws_stream_transcribes_to_meeting``; this file needs no meeting. The
invocations here are made with the test runner's credentials, which may invoke
the functions; the function's answer does not depend on who invoked it.
"""

from __future__ import annotations

import json
import uuid
from urllib.parse import unquote

import boto3
import pytest

TASK_ROLES = {
    "WEBSOCKETTRANSCRIBERSTACK": "TranscriberWebsocketTaskDefTaskRole",
    "VIRTUALPARTICIPANTSTACK": "TaskRole",
}


def _resource_id(cfn, stack: str, logical_id: str) -> str | None:
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        for resource in page["StackResourceSummaries"]:
            if resource["LogicalResourceId"] == logical_id:
                return resource["PhysicalResourceId"]
    return None


def _parameters(cfn, stack: str) -> dict:
    found = cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Parameters", [])
    return {p["ParameterKey"]: p.get("ParameterValue") or "" for p in found}


def _statements(document) -> list[dict]:
    if isinstance(document, str):
        document = json.loads(unquote(document))
    statements = document.get("Statement", [])
    return [statements] if isinstance(statements, dict) else list(statements)


def _listed(value) -> list:
    return [value] if isinstance(value, str) else list(value or [])


@pytest.fixture(scope="module")
def session(region: str | None):
    return boto3.Session(region_name=region)


@pytest.fixture(scope="module")
def api_functions(session, stack_name: str) -> dict:
    """Nested stack logical id -> (its physical name, the function ARN it was given)."""
    cfn = session.client("cloudformation")
    found = {}
    for logical_id in TASK_ROLES:
        nested = _resource_id(cfn, stack_name, logical_id)
        if nested:
            found[logical_id] = (nested, _parameters(cfn, nested).get("LMAApiFunctionArn", ""))
    if "WEBSOCKETTRANSCRIBERSTACK" not in found:
        pytest.fail(f"{stack_name} has no WEBSOCKETTRANSCRIBERSTACK")
    return found


def _invoke(session, function_arn: str, event: dict) -> tuple[int, object]:
    lam = session.client("lambda", region_name=function_arn.split(":")[3])
    answer = lam.invoke(FunctionName=function_arn, Payload=json.dumps(event).encode())
    assert "FunctionError" not in answer, answer["Payload"].read()
    payload = json.loads(answer["Payload"].read())
    return payload["statusCode"], json.loads(payload["body"])


def test_each_task_role_invokes_its_own_api_function_and_calls_no_iam_route(
    session, api_functions: dict
):
    cfn = session.client("cloudformation")
    iam = session.client("iam")
    for logical_id, (nested, function_arn) in api_functions.items():
        assert function_arn.startswith("arn:") and ":function:" in function_arn, (
            f"{logical_id} was given LMAApiFunctionArn={function_arn!r}"
        )
        role = _resource_id(cfn, nested, TASK_ROLES[logical_id])
        assert role, f"{TASK_ROLES[logical_id]} not found in {nested}"
        invoke, execute_api = [], []
        for page in iam.get_paginator("list_role_policies").paginate(RoleName=role):
            for name in page["PolicyNames"]:
                document = iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
                for statement in _statements(document):
                    actions = _listed(statement.get("Action"))
                    resources = _listed(statement.get("Resource"))
                    if "lambda:InvokeFunction" in actions:
                        invoke.extend(resources)
                    if any(a.startswith("execute-api:") for a in actions):
                        execute_api.extend(resources)
        assert function_arn in invoke, f"{role} may not invoke {function_arn}: {invoke}"
        assert not execute_api, f"{role} still holds execute-api grants: {execute_api}"
    transcriber = api_functions["WEBSOCKETTRANSCRIBERSTACK"][1]
    vp = api_functions.get("VIRTUALPARTICIPANTSTACK", (None, None))[1]
    assert transcriber != vp, "the transcriber and the VP must have separate functions"


def test_the_transcribers_api_function_serves_its_fields_and_refuses_others(
    session, api_functions: dict
):
    function_arn = api_functions["WEBSOCKETTRANSCRIBERSTACK"][1]
    missing = f"integ-backend-api-{uuid.uuid4().hex[:12]}"

    status, body = _invoke(session, function_arn, {"field": "getCall", "arguments": {"CallId": missing}})
    assert (status, body) == (200, None)

    status, body = _invoke(
        session, function_arn, {"field": "listMeetingWhiteboards", "arguments": {"CallId": missing}}
    )
    assert status == 403, body
    assert body["errors"][0]["errorType"] == "Unauthorized"
    assert body["errors"][0]["authzControl"] == "backend-field-list"

    status, body = _invoke(
        session,
        function_arn,
        {
            "field": "getCall",
            "arguments": {"CallId": missing},
            "identity": {"userArn": "arn:aws:sts::123456789012:assumed-role/Other/session"},
        },
    )
    assert status == 403, body
    assert body["errors"][0]["authzControl"] == "identity"


def test_the_virtual_participants_api_function_refuses_the_operator_mutations(
    session, api_functions: dict
):
    if "VIRTUALPARTICIPANTSTACK" not in api_functions:
        pytest.skip("this stack has no Virtual Participant")
    function_arn = api_functions["VIRTUALPARTICIPANTSTACK"][1]
    missing = f"integ-backend-api-{uuid.uuid4().hex[:12]}"
    status, body = _invoke(
        session, function_arn, {"field": "reopenMeeting", "arguments": {"CallId": missing}}
    )
    assert status == 403, body
    assert body["errors"][0]["authzControl"] == "backend-field-list"
    status, body = _invoke(session, function_arn, {"field": "getCall", "arguments": {"CallId": missing}})
    assert (status, body) == (200, None)
