# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every backend that may call the LMA API calls it on the REST API.

Each function whose role is granted fields of the API (``test_api_iam_grants.py``
lists them) sets ``LMA_API_TRANSPORT``: ``inprocess`` for the call event
processor, the meeting pipeline's hot path, which runs the DynamoDB-served
fields in the function and publishes them to realtime subscribers itself, and
``rest`` for every other one; both name the REST API's URL (``LMA_API_URL``) as
the realtime stack outputs it, which is known before these functions are
created (the API stack, which adds the routes, takes some of their ARNs).

In process a field is not reached through an IAM grant naming it, so
``LMA_API_INPROCESS_FIELDS`` stands in for the grant and must name exactly the
fields the role may call on the IAM route. The in-process writer also needs the
tables, the realtime publisher's policy and the pagination token secret.

The transcriber's task invokes its own API function (``lambda``) when the main
stack gives it one (``test_backend_api_functions.py``). No AWS: the templates
are read as data.
"""

from __future__ import annotations

import json

import pytest
import test_api_iam_grants as grants

API_URL = {"Fn::GetAtt": "RealtimeStack.Outputs.ApiBaseUrl"}

#: (template, role resource) -> the functions that run with it.
FUNCTIONS = {
    ("lma-ai-stack.yaml", "AsyncAgentAssistOrchestratorExecutionRole"): [
        "AsyncAgentAssistOrchestrator"
    ],
    ("lma-ai-stack.yaml", "CallEventProcessorFunction"): ["CallEventProcessorFunction"],
    ("lma-ai-stack.yaml", "MeetingControlsResolverFunctionExecutionRole"): [
        "MeetingControlsResolverFunction"
    ],
    ("lma-ai-stack.yaml", "SummaryRegeneratorFunctionExecutionRole"): [
        "SummaryRegeneratorFunction"
    ],
    ("lma-ai-stack.yaml", "MCPServerAnalyticsFunction"): ["MCPServerAnalyticsFunction"],
    ("lma-ai-lambda-resolvers.yaml", "SpeakerNameResolverFunctionExecutionRole"): [
        "SpeakerNameResolverFunction"
    ],
    ("lma-ai-lambda-resolvers.yaml", "AgendaDeriverFunctionExecutionRole"): [
        "AgendaDeriverFunction"
    ],
    ("lma-ai-lambda-resolvers.yaml", "LiveGuidanceAnalyzerFunctionExecutionRole"): [
        "LiveGuidanceAnalyzerFunction"
    ],
    ("lma-ai-lambda-resolvers.yaml", "MeetingWhiteboardsFunctionExecutionRole"): [
        "MeetingWhiteboardsFunction"
    ],
    ("lma-ai-lambda-resolvers.yaml", "AdvanceConsentResolverFunctionExecutionRole"): [
        "AdvanceConsentResolverFunction"
    ],
}
INPROCESS = {("lma-ai-stack.yaml", "CallEventProcessorFunction")}


@pytest.fixture(scope="module")
def templates() -> dict:
    return {name: grants._load(path) for name, path in grants.TEMPLATES.items()}


def _environment(resource: dict) -> dict:
    return resource["Properties"]["Environment"]["Variables"]


def _role_of(resource: dict) -> str | None:
    role = resource["Properties"].get("Role")
    if isinstance(role, dict) and "Fn::GetAtt" in role:
        target = role["Fn::GetAtt"]
        return (target.split(".") if isinstance(target, str) else target)[0]
    return None


def _function_key(role: tuple) -> tuple:
    """A role SAM names for its function (``<Function>Role``) is keyed by the function."""
    template, name = role
    return (template, name[: -len("Role")] if name.endswith("FunctionRole") else name)


def test_every_ai_stack_role_with_an_api_grant_is_listed() -> None:
    listed = {_function_key(role) for role in grants.ROLES.values() if role}
    assert set(FUNCTIONS) == listed


@pytest.mark.parametrize("role", sorted(FUNCTIONS), ids=lambda key: key[1])
def test_the_functions_of_each_role_call_the_rest_api(templates, role) -> None:
    template = templates[role[0]]
    resources = template["Resources"]
    users = [
        logical_id
        for logical_id, resource in resources.items()
        if resource.get("Type") == "AWS::Serverless::Function"
        and (_role_of(resource) == role[1] or logical_id == role[1])
    ]
    assert sorted(users) == sorted(FUNCTIONS[role]), "a function shares this role: list it"
    for logical_id in users:
        environment = _environment(resources[logical_id])
        expected = "inprocess" if role in INPROCESS else "rest"
        assert environment.get("LMA_API_TRANSPORT") == expected, logical_id
        url = environment.get("LMA_API_URL")
        if role[0] == "lma-ai-stack.yaml":
            assert url == API_URL, logical_id
        else:
            assert url == {"Ref": "LMAApiUrl"}, logical_id


def test_the_resolvers_stack_is_given_the_realtime_stacks_api_url(templates) -> None:
    parameters = templates["lma-ai-stack.yaml"]["Resources"]["LambdaResolversStack"]["Properties"][
        "Parameters"
    ]
    assert parameters["LMAApiUrl"] == API_URL


def _inprocess_fields(value: str) -> set:
    entries = [e.strip() for e in value.split(",") if e.strip()]
    excluded = {e[1:] for e in entries if e.startswith("-")}
    named = {e for e in entries if not e.startswith("-")}
    every = grants.IAM_FIELDS if "*" in named else named - {"*"}
    return set(every) - excluded


def test_the_in_process_fields_are_the_fields_the_role_may_call(templates) -> None:
    environment = _environment(
        templates["lma-ai-stack.yaml"]["Resources"]["CallEventProcessorFunction"]
    )
    allowed, denied = grants._grants(
        templates["lma-ai-api.yaml"],
        "CallEventProcessorApiCallerPolicy",
        "execute-api:Invoke",
        grants._route_fields,
    )
    granted = (allowed - denied) & grants.IAM_FIELDS
    assert _inprocess_fields(environment["LMA_API_INPROCESS_FIELDS"]) == granted


def test_the_in_process_writer_has_what_the_dispatcher_has(templates) -> None:
    resource = templates["lma-ai-stack.yaml"]["Resources"]["CallEventProcessorFunction"]
    environment = _environment(resource)
    # The meeting table under the name the function already gives it, which
    # lma_api_client reads when EVENT_SOURCING_TABLE is unset.
    assert "EVENT_SOURCING_TABLE" not in environment
    assert environment["STATE_DYNAMODB_TABLE_NAME"] == {"Ref": "EventSourcingTable"}
    assert environment["VIRTUAL_PARTICIPANT_TABLE"] == {"Ref": "VirtualParticipantTable"}
    assert environment["REALTIME_TABLE"] == {
        "Fn::GetAtt": "RealtimeStack.Outputs.RealtimeTableName"
    }
    assert environment["REALTIME_MANAGEMENT_ENDPOINT"] == {
        "Fn::GetAtt": "RealtimeStack.Outputs.RealtimeManagementEndpoint"
    }
    assert environment["LMA_API_TOKEN_SECRET_ARN"] == {
        "Fn::GetAtt": "ApiStack.Outputs.PageTokenSecretArn"
    }
    policies = resource["Properties"]["Policies"]
    assert {"Fn::GetAtt": "RealtimeStack.Outputs.RealtimePublisherPolicyArn"} in policies
    secret = list(
        grants._statements(
            templates["lma-ai-api.yaml"]["Resources"]["CallEventProcessorApiCallerPolicy"],
            "secretsmanager:GetSecretValue",
        )
    )
    assert secret and secret[0]["Resource"] == {"Ref": "ApiPageTokenSecret"}
    vp_table = [
        s
        for s in grants._statements(resource, "dynamodb:UpdateItem")
        if s.get("Resource") == {"Fn::GetAtt": "VirtualParticipantTable.Arn"}
    ]
    assert vp_table, "the in-process Virtual Participant updates need the table"


def test_the_transcriber_invokes_its_api_function_when_given_one(templates) -> None:
    transcriber = templates["transcriber"]
    found = json.dumps(transcriber["Resources"], default=str)
    assert (
        '"Name": "LMA_API_TRANSPORT", "Value": {"Fn::If": ["HasLMAApiFunction", "lambda", ""]}'
        in found
    )
    assert '"Name": "LMA_API_FUNCTION", "Value": {"Ref": "LMAApiFunctionArn"}' in found
    assert '"Name": "LMA_API_URL", "Value": {"Ref": "LMAApiUrl"}' in found
    main = grants._load(grants.REPO / "lma-main.yaml")["Resources"]
    parameters = main["WEBSOCKETTRANSCRIBERSTACK"]["Properties"]["Parameters"]
    assert parameters["LMAApiUrl"] == {"Fn::GetAtt": "AISTACK.Outputs.ApiBaseUrl"}


def test_user_management_ends_sessions_on_the_realtime_table(templates) -> None:
    resources = templates["lma-ai-stack.yaml"]["Resources"]
    environment = _environment(resources["UserManagementFunction"])
    assert environment["REALTIME_TABLE"] == {
        "Fn::GetAtt": "RealtimeStack.Outputs.RealtimeTableName"
    }
    assert environment["REALTIME_MANAGEMENT_ENDPOINT"] == {
        "Fn::GetAtt": "RealtimeStack.Outputs.RealtimeManagementEndpoint"
    }
    managed = resources["UserManagementFunctionExecutionRole"]["Properties"]["ManagedPolicyArns"]
    assert {"Fn::GetAtt": "RealtimeStack.Outputs.RealtimePublisherPolicyArn"} in managed


def test_the_web_ui_is_given_the_lma_api(templates) -> None:
    resources = templates["lma-ai-stack.yaml"]["Resources"]
    deployment = resources["WebUIDeployment"]
    config = deployment["Properties"]["RuntimeConfig"]
    assert config["VITE_LMA_API_URL"] == {"Fn::GetAtt": "ApiStack.Outputs.ApiBaseUrl"}
    assert config["VITE_LMA_REALTIME_URL"] == {"Fn::GetAtt": "RealtimeStack.Outputs.RealtimeUrl"}
    assert config["VITE_LMA_REALTIME_MODE"] == {"Fn::If": ["IsPrivateApi", "poll", "websocket"]}
    assert {"ApiStack", "RealtimeStack"} <= set(deployment["DependsOn"])
