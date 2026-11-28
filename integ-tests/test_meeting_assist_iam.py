# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed meeting assistant's AppSync access names the stack's own API.

Read-only, seconds, runs against any stack:

``test_meeting_assistant_graphql_grant_names_the_stacks_api``
    Every ``appsync:GraphQL`` resource in the meeting assistant role's inline
    policies is a single field on the GraphQL API the main stack passes to the
    meeting assistant stack as ``AppSyncApiId``.

That the assistant still streams answers and uses its whiteboard tools under
this grant is covered by ``test_assistant_whiteboards.py`` and the meeting
assistant tests in ``test_lma_integration.py``.
"""

from __future__ import annotations

import json
import re
from urllib.parse import unquote

import boto3
import pytest

ROLE = "StrandsMeetingAssistFunctionRole"


def _resource_id(cfn, stack: str, logical_id: str) -> str:
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        for resource in page["StackResourceSummaries"]:
            if resource["LogicalResourceId"] == logical_id:
                return resource["PhysicalResourceId"]
    pytest.fail(f"{logical_id} not found in {stack}")


def _statements(document) -> list[dict]:
    if isinstance(document, str):
        document = json.loads(unquote(document))
    statements = document.get("Statement", [])
    return [statements] if isinstance(statements, dict) else list(statements)


def test_meeting_assistant_graphql_grant_names_the_stacks_api(
    stack_name: str, region: str | None
):
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    iam = session.client("iam")
    setup_stack = _resource_id(cfn, stack_name, "MEETINGASSISTSETUP")
    parameters = {
        p["ParameterKey"]: p.get("ParameterValue")
        for p in cfn.describe_stacks(StackName=setup_stack)["Stacks"][0].get(
            "Parameters", []
        )
    }
    api_id = parameters.get("AppSyncApiId") or ""
    assert re.fullmatch(r"[a-z0-9]+", api_id), (
        f"AppSyncApiId passed to the meeting assistant stack: {api_id!r}"
    )

    role = _resource_id(cfn, setup_stack, ROLE)
    resources: list[str] = []
    for page in iam.get_paginator("list_role_policies").paginate(RoleName=role):
        for name in page["PolicyNames"]:
            document = iam.get_role_policy(RoleName=role, PolicyName=name)[
                "PolicyDocument"
            ]
            for statement in _statements(document):
                actions = statement.get("Action", [])
                actions = [actions] if isinstance(actions, str) else actions
                if "appsync:GraphQL" in actions:
                    granted = statement.get("Resource", [])
                    resources.extend([granted] if isinstance(granted, str) else granted)

    assert resources, f"{role} has no appsync:GraphQL grant"
    field = re.compile(
        rf"^arn:[a-z-]+:appsync:[a-z0-9-]+:\d{{12}}:apis/{api_id}/types/(Query|Mutation)/fields/\w+$"
    )
    outside = [resource for resource in resources if not field.match(resource)]
    assert not outside, f"GraphQL resources outside fields of API {api_id}: {outside}"
