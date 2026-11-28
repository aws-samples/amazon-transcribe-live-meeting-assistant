# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's AppSync GraphQL grant, asserted from the template (no AWS).

Every ``appsync:GraphQL`` resource the meeting assistant's role names is a field
on this deployment's own API: the API id comes from the ``AppSyncApiId``
parameter, which ``lma-main.yaml`` fills from the AI stack's output. The fields
are listed one by one, and none of them deletes anything.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "lma-meetingassist-setup-stack" / "template.yaml"
MAIN = REPO / "lma-main.yaml"

ROLE = "StrandsMeetingAssistFunctionRole"
API_ID_VALUE = {"Fn::If": ["HasAppSyncApiId", {"Ref": "AppSyncApiId"}, "*"]}
ARN_PREFIX = "arn:${AWS::Partition}:appsync:${AWS::Region}:${AWS::AccountId}:apis/${ApiId}/types/"


class _Loader(yaml.SafeLoader):
    """Parses CloudFormation short-form intrinsics into plain data."""


def _intrinsic(loader: _Loader, suffix: str, node: yaml.Node) -> Any:
    name = "Fn::" + suffix if suffix not in ("Ref", "Condition") else suffix
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _intrinsic)


def _load(path: Path) -> Dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)


@pytest.fixture(name="template", scope="module")
def _template() -> Dict[str, Any]:
    return _load(TEMPLATE)


def _statements(role: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for policy in role.get("Policies", []):
        candidates = [policy]
        if isinstance(policy, dict) and "Fn::If" in policy:
            candidates = [b for b in policy["Fn::If"][1:] if isinstance(b, dict)]
        for candidate in candidates:
            for statement in candidate.get("PolicyDocument", {}).get("Statement", []):
                yield statement


def _actions(statement: Dict[str, Any]) -> List[str]:
    action = statement.get("Action", [])
    return [action] if isinstance(action, str) else list(action)


def _graphql_resources(template: Dict[str, Any]) -> List[Any]:
    role = template["Resources"][ROLE]["Properties"]
    resources: List[Any] = []
    for statement in _statements(role):
        if "appsync:GraphQL" in _actions(statement):
            resource = statement["Resource"]
            resources.extend(resource if isinstance(resource, list) else [resource])
    return resources


def _field_of(resource: Any) -> Tuple[str, str]:
    """The (type, field) a scoped resource names; fails on any other shape."""
    assert isinstance(resource, dict) and "Fn::Sub" in resource, resource
    sub = resource["Fn::Sub"]
    assert isinstance(sub, list) and len(sub) == 2, f"expected the list form of !Sub: {resource}"
    arn, variables = sub
    assert variables == {"ApiId": API_ID_VALUE}, variables
    assert arn.startswith(ARN_PREFIX), arn
    type_name, _, field = arn[len(ARN_PREFIX) :].partition("/fields/")
    assert type_name in ("Query", "Mutation") and field and "*" not in field, arn
    return type_name, field


def test_every_graphql_resource_is_a_field_of_the_stacks_own_api(template):
    resources = _graphql_resources(template)
    assert resources, "the meeting assistant needs GraphQL access to stream its answers"
    fields = [_field_of(resource) for resource in resources]
    assert ("Mutation", "addChatToken") in fields
    assert len(fields) == len(set(fields))


def test_no_graphql_resource_is_the_unparameterised_form(template):
    for resource in _graphql_resources(template):
        assert "apis/*" not in yaml.safe_dump(resource), resource


def test_the_whiteboard_fields_granted_never_delete(template):
    fields = {field for _, field in map(_field_of, _graphql_resources(template))}
    assert {
        "listMeetingWhiteboards",
        "getMeetingWhiteboard",
        "createMeetingWhiteboard",
        "updateMeetingWhiteboard",
    } <= fields
    assert not [field for field in fields if field.lower().startswith("delete")]


def test_the_main_stack_supplies_the_api_id():
    stack = _load(MAIN)["Resources"]["MEETINGASSISTSETUP"]["Properties"]["Parameters"]
    assert stack["AppSyncApiId"] == {"Fn::GetAtt": "AISTACK.Outputs.AppSyncApiId"}
