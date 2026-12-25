# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Each backend role may call exactly the fields pinned for it on the REST API's IAM route.

A backend's API client posts to the REST API's IAM route
(``POST /iam/op/<field>``), so a role's ``execute-api:Invoke`` statements are
the list of fields it may call. ``fixtures/api_iam_grants.json`` pins that list
(and any explicit denies) for every role that has one, so widening a role is a
reviewed change to the fixture, not a side effect of a template edit. A grant
of ``/iam/op/*`` is read as every field the API admits IAM callers to
(``api_rbac_manifest.json``); fields the API does not admit IAM callers to are
left out, since the dispatcher refuses them either way.

The AI stack's and its resolvers stack's roles are granted in the API stack
(``<Name>ApiCallerPolicy``), whose IAM route they could not name without a
dependency cycle; the meeting assistant's roles in their own template, on the
API whose id ``lma-main.yaml`` passes it. The transcriber and the Virtual
Participant, which run inside the VPC, call no IAM route: each invokes a
backend function of its own, whose field list ``test_backend_api_functions.py``
pins (and finds no execute-api grant on their roles: ``ROLES`` lists every
role that has one). No AWS: the templates are read as data.

Regenerate the fixture after an intended change with
``python3 lma-ai-stack/test/test_api_iam_grants.py --write``.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
DEPLOYMENT = REPO / "lma-ai-stack" / "deployment"
MANIFEST = (
    REPO
    / "lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_rbac_manifest.json"
)
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "api_iam_grants.json"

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

#: The resource holding each role's execute-api:Invoke grant, by template, and,
#: for a policy in the API stack, the role it is attached to.
ROLES = {
    ("lma-ai-api.yaml", "AsyncAgentAssistOrchestratorApiCallerPolicy"): (
        "lma-ai-stack.yaml",
        "AsyncAgentAssistOrchestratorExecutionRole",
    ),
    ("lma-ai-api.yaml", "CallEventProcessorApiCallerPolicy"): (
        "lma-ai-stack.yaml",
        "CallEventProcessorFunctionRole",
    ),
    ("lma-ai-api.yaml", "MeetingControlsResolverApiCallerPolicy"): (
        "lma-ai-stack.yaml",
        "MeetingControlsResolverFunctionExecutionRole",
    ),
    ("lma-ai-api.yaml", "SummaryRegeneratorApiCallerPolicy"): (
        "lma-ai-stack.yaml",
        "SummaryRegeneratorFunctionExecutionRole",
    ),
    ("lma-ai-api.yaml", "MCPServerAnalyticsApiCallerPolicy"): (
        "lma-ai-stack.yaml",
        "MCPServerAnalyticsFunctionRole",
    ),
    ("lma-ai-api.yaml", "SpeakerNameResolverApiCallerPolicy"): (
        "lma-ai-lambda-resolvers.yaml",
        "SpeakerNameResolverFunctionExecutionRole",
    ),
    ("lma-ai-api.yaml", "AgendaDeriverApiCallerPolicy"): (
        "lma-ai-lambda-resolvers.yaml",
        "AgendaDeriverFunctionExecutionRole",
    ),
    ("lma-ai-api.yaml", "LiveGuidanceAnalyzerApiCallerPolicy"): (
        "lma-ai-lambda-resolvers.yaml",
        "LiveGuidanceAnalyzerFunctionExecutionRole",
    ),
    ("lma-ai-api.yaml", "MeetingWhiteboardsApiCallerPolicy"): (
        "lma-ai-lambda-resolvers.yaml",
        "MeetingWhiteboardsFunctionExecutionRole",
    ),
    ("lma-ai-api.yaml", "AdvanceConsentResolverApiCallerPolicy"): (
        "lma-ai-lambda-resolvers.yaml",
        "AdvanceConsentResolverFunctionExecutionRole",
    ),
    ("meetingassist", "StrandsMeetingAssistFunctionRole"): None,
    ("meetingassist", "TroubleshootingAgentFunctionRole"): None,
}

TEMPLATES = {
    "lma-ai-stack.yaml": DEPLOYMENT / "lma-ai-stack.yaml",
    "lma-ai-lambda-resolvers.yaml": DEPLOYMENT / "lma-ai-lambda-resolvers.yaml",
    "lma-ai-api.yaml": DEPLOYMENT / "lma-ai-api.yaml",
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


def _all_grants(templates: dict) -> dict:
    out = {}
    for template, logical_id in sorted(ROLES):
        allowed, denied = _grants(
            templates[template], logical_id, "execute-api:Invoke", _route_fields
        )
        out[f"{template}:{logical_id}"] = {
            "allowed": sorted(allowed & IAM_FIELDS),
            "denied": sorted(denied),
        }
    return out


@pytest.fixture(scope="module")
def templates() -> dict:
    return {name: _load(path) for name, path in TEMPLATES.items()}


@pytest.mark.parametrize("key", sorted(ROLES), ids=lambda key: key[1])
def test_each_role_may_call_exactly_its_pinned_fields(templates, key):
    pinned = json.loads(FIXTURE.read_text(encoding="utf-8"))[f"{key[0]}:{key[1]}"]
    allowed, denied = _grants(templates[key[0]], key[1], "execute-api:Invoke", _route_fields)
    assert allowed, f"{key} grants no execute-api:Invoke"
    assert sorted(allowed & IAM_FIELDS) == pinned["allowed"]
    assert sorted(denied) == pinned["denied"]


def test_every_iam_route_grant_is_pinned(templates):
    """A role newly given execute-api:Invoke must be listed above and in the fixture."""
    found = set()
    for name, template in templates.items():
        for logical_id, resource in template["Resources"].items():
            if any(True for _ in _statements(resource, "execute-api:Invoke")):
                found.add((name, logical_id))
    # The dispatcher's own permission to call the management API is not a field grant.
    found = {key for key in found if key in ROLES or not _is_field_grant(templates, key)}
    assert found == set(ROLES)
    assert set(json.loads(FIXTURE.read_text(encoding="utf-8"))) == {f"{t}:{r}" for t, r in ROLES}


def _is_field_grant(templates: dict, key: tuple) -> bool:
    resource = templates[key[0]]["Resources"][key[1]]
    return any(
        "/iam/op/" in r
        for statement in _statements(resource, "execute-api:Invoke")
        for r in _resource_strings(statement)
    )


def test_each_api_stack_policy_is_attached_to_the_role_it_is_named_for(templates):
    api = templates["lma-ai-api.yaml"]
    ai = templates["lma-ai-stack.yaml"]["Resources"]["ApiStack"]["Properties"]["Parameters"]
    for (target_template, policy_id), source in ROLES.items():
        if target_template != "lma-ai-api.yaml":
            continue
        source_template, source_id = source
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


def test_the_main_stack_passes_the_rest_api_to_the_meeting_assistant():
    main = _load(REPO / "lma-main.yaml")["Resources"]
    parameters = main["MEETINGASSISTSETUP"]["Properties"]["Parameters"]
    assert parameters["LMARestApiId"] == {"Fn::GetAtt": "AISTACK.Outputs.RestApiId"}
    for stack in ("WEBSOCKETTRANSCRIBERSTACK", "VIRTUALPARTICIPANTSTACK"):
        assert "LMARestApiId" not in main[stack]["Properties"]["Parameters"], stack


if __name__ == "__main__" and sys.argv[1:] == ["--write"]:
    FIXTURE.write_text(
        json.dumps(_all_grants({n: _load(p) for n, p in TEMPLATES.items()}), indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {FIXTURE}")
