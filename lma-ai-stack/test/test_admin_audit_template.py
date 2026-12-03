# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The functions that record who made an Admin change can write its audit entry (no AWS).

User management, the MCP server manager, the OAuth manager (an MCP server's OAuth
sign-in) and the skills manager each record their changes with lma_admin_audit
(the configuration layer), which writes an entry to the meetings table under
``admaudit#``, expiring with the meeting records. Each
function has the layer, the table and the retention, and may put items under
``admaudit#`` with a statement that grants nothing else.
"""

from __future__ import annotations

import pytest
from ai_stack_templates import flattened

FUNCTIONS = (
    "UserManagementFunction",
    "MCPServerManagerFunction",
    "OAuthManagerFunction",
    "SkillsManagerFunction",
)


def _statements(resources: dict, function: dict) -> list:
    properties = function.get("Properties") or {}
    found: list = []
    for policy in properties.get("Policies") or []:
        found.extend((policy or {}).get("Statement") or [])
    role = (properties.get("Role") or {}).get("Fn::GetAtt")
    if role:
        name = role[0] if isinstance(role, list) else role.split(".")[0]
        for policy in (resources[name].get("Properties") or {}).get("Policies") or []:
            found.extend((policy.get("PolicyDocument") or {}).get("Statement") or [])
    return [s for s in found if isinstance(s, dict)]


def _audit_statements(statements: list) -> list:
    return [
        s
        for s in statements
        if "admaudit#*"
        in ((s.get("Condition") or {}).get("ForAllValues:StringLike") or {}).get(
            "dynamodb:LeadingKeys", []
        )
    ]


@pytest.mark.parametrize("name", FUNCTIONS)
def test_the_function_has_the_layer_the_table_and_the_retention(name: str) -> None:
    function = flattened()["Resources"][name]
    properties = function["Properties"]
    assert {"Ref": "ConfigurationPythonLayer"} in properties.get("Layers", [])
    variables = properties["Environment"]["Variables"]
    assert variables["EVENT_SOURCING_TABLE"] == {"Ref": "EventSourcingTable"}
    assert variables["MEETING_RECORD_EXPIRATION_IN_DAYS"] == {
        "Ref": "MeetingRecordExpirationInDays"
    }


@pytest.mark.parametrize("name", FUNCTIONS)
def test_the_function_may_only_put_audit_entries_under_their_prefix(name: str) -> None:
    resources = flattened()["Resources"]
    (statement,) = _audit_statements(_statements(resources, resources[name]))
    actions = statement["Action"]
    actions = [actions] if isinstance(actions, str) else actions
    assert actions == ["dynamodb:PutItem"]
    assert statement["Resource"] == {"Fn::GetAtt": ["EventSourcingTable", "Arn"]} or statement[
        "Resource"
    ] == {"Fn::GetAtt": "EventSourcingTable.Arn"}
    keys = statement["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    assert keys == ["admaudit#*"]
