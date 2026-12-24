# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Each role that may call AppSync may call the same fields on the REST API's IAM route.

A backend's API client sends to AppSync or to the REST API's IAM route
(``POST /iam/op/<field>``) as ``LMA_API_TRANSPORT`` says, so each role that is
given ``appsync:GraphQL`` on some fields is given ``execute-api:Invoke`` on the
same fields of the IAM route, with the same refusals, and nothing more. The REST
path has no type, so AppSync's ``types/Query/*`` with ``types/Mutation/*`` (or
the whole API) is ``/iam/op/*``, and ``types/Query/*`` alone is each Query field
the API admits IAM callers to (``api_rbac_manifest.json``). Fields the API does
not admit IAM callers to are compared out: the dispatcher refuses them either
way.

The AI stack's and its resolvers stack's roles are granted in the API stack
(``<Name>ApiCallerPolicy``), whose IAM route they could not name without a
dependency cycle; the transcriber's, the Virtual Participant's and the meeting
assistant's roles in their own templates, on the API whose id ``lma-main.yaml``
passes them. No AWS: the templates are read as data.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
DEPLOYMENT = REPO / "lma-ai-stack" / "deployment"
MANIFEST = (
    REPO
    / "lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_rbac_manifest.json"
)

ALL = "*"


class _Loader(yaml.SafeLoader):
    """Parses CloudFormation short-form intrinsics into plain data."""


def _intrinsic(loader: _Loader, suffix: str, node: yaml.Node):
    name = "Fn::" + suffix if suffix not in ("Ref", "Condition") else suffix
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _intrinsic)


def _load(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["fields"]


IAM_FIELDS = {name for name, entry in _manifest().items() if entry["iam"]}
IAM_QUERIES = {name for name in IAM_FIELDS if _manifest()[name]["type"] == "Query"}
IAM_MUTATIONS = IAM_FIELDS - IAM_QUERIES

#: (template, the resource holding the appsync:GraphQL grant) ->
#: (template, the resource holding the execute-api:Invoke grant).
ROLES = {
    ("lma-ai-stack.yaml", "AsyncAgentAssistOrchestratorExecutionRole"): (
        "lma-ai-api.yaml",
        "AsyncAgentAssistOrchestratorApiCallerPolicy",
    ),
    ("lma-ai-stack.yaml", "CallEventProcessorFunction"): (
        "lma-ai-api.yaml",
        "CallEventProcessorApiCallerPolicy",
    ),
    ("lma-ai-stack.yaml", "MeetingControlsResolverFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "MeetingControlsResolverApiCallerPolicy",
    ),
    ("lma-ai-stack.yaml", "SummaryRegeneratorFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "SummaryRegeneratorApiCallerPolicy",
    ),
    ("lma-ai-stack.yaml", "MCPServerAnalyticsFunction"): (
        "lma-ai-api.yaml",
        "MCPServerAnalyticsApiCallerPolicy",
    ),
    ("lma-ai-lambda-resolvers.yaml", "SpeakerNameResolverFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "SpeakerNameResolverApiCallerPolicy",
    ),
    ("lma-ai-lambda-resolvers.yaml", "AgendaDeriverFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "AgendaDeriverApiCallerPolicy",
    ),
    ("lma-ai-lambda-resolvers.yaml", "LiveGuidanceAnalyzerFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "LiveGuidanceAnalyzerApiCallerPolicy",
    ),
    ("lma-ai-lambda-resolvers.yaml", "MeetingWhiteboardsFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "MeetingWhiteboardsApiCallerPolicy",
    ),
    ("lma-ai-lambda-resolvers.yaml", "AdvanceConsentResolverFunctionExecutionRole"): (
        "lma-ai-api.yaml",
        "AdvanceConsentResolverApiCallerPolicy",
    ),
    ("meetingassist", "StrandsMeetingAssistFunctionRole"): (
        "meetingassist",
        "StrandsMeetingAssistFunctionRole",
    ),
    ("meetingassist", "TroubleshootingAgentFunctionRole"): (
        "meetingassist",
        "TroubleshootingAgentFunctionRole",
    ),
    ("vp", "TaskRole"): ("vp", "TaskRole"),
    ("vp-enhancements", "VirtualParticipantManagerRole"): (
        "vp-enhancements",
        "VirtualParticipantManagerRole",
    ),
    ("transcriber", "TranscriberWebsocketTaskDefTaskRoleDefaultPolicy"): (
        "transcriber",
        "TranscriberWebsocketTaskDefTaskRoleDefaultPolicy",
    ),
}

TEMPLATES = {
    "lma-ai-stack.yaml": DEPLOYMENT / "lma-ai-stack.yaml",
    "lma-ai-lambda-resolvers.yaml": DEPLOYMENT / "lma-ai-lambda-resolvers.yaml",
    "lma-ai-api.yaml": DEPLOYMENT / "lma-ai-api.yaml",
    "vp-enhancements": DEPLOYMENT / "virtual-participant-enhancements.yaml",
    "meetingassist": REPO / "lma-meetingassist-setup-stack" / "template.yaml",
    "vp": REPO / "lma-virtual-participant-stack" / "template.yaml",
    "transcriber": REPO
    / "lma-websocket-transcriber-stack"
    / "deployment"
    / "lma-websocket-transcriber.yaml",
}

#: The IAM route of this deployment's own API, prod stage (the API stack names its
#: API RestApiId, created by the realtime stack; the other stacks are given it as LMARestApiId).
IAM_ROUTE = re.compile(
    r"^arn:\$\{AWS::Partition\}:execute-api:\$\{AWS::Region\}:\$\{AWS::AccountId\}:"
    r"\$\{(?:RestApiId|LMARestApiId)\}/prod/POST/iam/op/(?P<field>\*|[A-Za-z_]+)$"
)
APPSYNC_FIELD = re.compile(r"/types/(?P<type>Query|Mutation)/(?:fields/(?P<field>[A-Za-z_]+)|\*)$")


def _statements(node, action: str):
    """Every policy statement under ``node`` naming ``action``, with its Fn::If unwrapped."""
    if isinstance(node, dict):
        if "Fn::If" in node and isinstance(node["Fn::If"], list) and len(node["Fn::If"]) == 3:
            yield from _statements(node["Fn::If"][1], action)
            return
        actions = node.get("Action")
        if actions is not None and action in json.dumps(actions):
            yield node
            return
        for value in node.values():
            yield from _statements(value, action)
    elif isinstance(node, list):
        for value in node:
            yield from _statements(value, action)


def _resource_strings(statement) -> list[str]:
    resources = statement.get("Resource")
    out = []
    for resource in resources if isinstance(resources, list) else [resources]:
        if isinstance(resource, str):
            out.append(resource)
        elif isinstance(resource, dict) and "Fn::Sub" in resource:
            sub = resource["Fn::Sub"]
            out.append(sub if isinstance(sub, str) else sub[0])
        else:
            out.append(json.dumps(resource))
    return out


def _appsync_fields(resource: str) -> set[str]:
    if resource == "*" or resource.endswith("}/*") or resource.endswith(":apis/*/*"):
        return set(IAM_FIELDS)
    match = APPSYNC_FIELD.search(resource)
    assert match, f"an appsync:GraphQL resource this test cannot read: {resource}"
    if match.group("field") is None:
        return set(IAM_QUERIES if match.group("type") == "Query" else IAM_MUTATIONS)
    return {match.group("field")}


def _route_fields(resource: str) -> set[str]:
    match = IAM_ROUTE.match(resource)
    assert match, f"not this deployment's IAM route: {resource}"
    field = match.group("field")
    return set(IAM_FIELDS) if field == ALL else {field}


def _grants(template: dict, logical_id: str, action: str, read) -> tuple[set, set]:
    resource = template["Resources"][logical_id]
    allowed, denied = set(), set()
    for statement in _statements(resource, action):
        fields = set().union(*(read(r) for r in _resource_strings(statement)))
        (allowed if statement.get("Effect") == "Allow" else denied).update(fields)
    return allowed, denied


@pytest.fixture(scope="module")
def templates() -> dict:
    return {name: _load(path) for name, path in TEMPLATES.items()}


@pytest.mark.parametrize("source", sorted(ROLES), ids=lambda key: key[1])
def test_the_iam_route_grant_matches_the_appsync_grant(templates, source):
    target = ROLES[source]
    appsync_allowed, appsync_denied = _grants(
        templates[source[0]], source[1], "appsync:GraphQL", _appsync_fields
    )
    rest_allowed, rest_denied = _grants(
        templates[target[0]], target[1], "execute-api:Invoke", _route_fields
    )
    assert appsync_allowed, f"{source} grants no appsync:GraphQL"
    assert rest_allowed & IAM_FIELDS == appsync_allowed & IAM_FIELDS
    assert rest_denied == appsync_denied


def test_every_appsync_grant_has_a_counterpart(templates):
    """A role newly given appsync:GraphQL must be listed above (and granted)."""
    found = set()
    for name in (
        "lma-ai-stack.yaml",
        "lma-ai-lambda-resolvers.yaml",
        "meetingassist",
        "vp",
        "transcriber",
        "vp-enhancements",
    ):
        for logical_id, resource in templates[name]["Resources"].items():
            if any(True for _ in _statements(resource, "appsync:GraphQL")):
                found.add((name, logical_id))
    assert found == set(ROLES)


def test_each_api_stack_policy_is_attached_to_the_role_it_is_named_for(templates):
    api = templates["lma-ai-api.yaml"]
    ai = templates["lma-ai-stack.yaml"]["Resources"]["ApiStack"]["Properties"]["Parameters"]
    for (source_template, source_id), (target_template, policy_id) in ROLES.items():
        if target_template != "lma-ai-api.yaml":
            continue
        policy = api["Resources"][policy_id]
        assert policy["Type"] == "AWS::IAM::ManagedPolicy"
        (role_ref,) = policy["Properties"]["Roles"]
        parameter = role_ref["Ref"]
        given = json.dumps(ai[parameter])
        role = source_id if source_id.endswith("Role") else f"{source_id}Role"
        if source_template == "lma-ai-stack.yaml":
            assert f'"Ref": "{role}"' in given, (parameter, given)
        else:
            assert f"LambdaResolversStack.Outputs.{parameter}" in given, (parameter, given)
            outputs = templates["lma-ai-lambda-resolvers.yaml"]["Outputs"]
            assert outputs[parameter]["Value"] == {"Ref": role}


def test_the_main_stack_passes_the_rest_api_to_the_other_stacks():
    main = _load(REPO / "lma-main.yaml")["Resources"]
    for stack in ("MEETINGASSISTSETUP", "WEBSOCKETTRANSCRIBERSTACK", "VIRTUALPARTICIPANTSTACK"):
        parameters = main[stack]["Properties"]["Parameters"]
        assert parameters["LMARestApiId"] == {"Fn::GetAtt": "AISTACK.Outputs.RestApiId"}, stack
