# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Each function that counts the daily request limit can read the limit and write the count.

Four functions count a request against the caller's day (lma_request_limits in
the configuration layer): the meeting page's chat, the summary regenerator, the
agenda deriver and the MCP server. Each needs the configuration layer, the
configuration table to read the Meeting Assistant section from, and
``dynamodb:UpdateItem`` on the meeting table held to the ``usr#`` partitions.
A function missing any of them would let every request through (a count that
cannot be written is not a refusal), so the template is checked here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from ai_stack_templates import flattened, function_layers

AI_STACK = Path(__file__).resolve().parents[1]
FUNCTIONS = AI_STACK / "source" / "lambda_functions"

#: Function logical id -> (its execution role's logical id, or None for an
#: inline SAM policy, and the source file that calls reserve()).
COUNTERS = {
    "StrandsChatInterfaceFunction": (
        "StrandsChatInterfaceFunctionExecutionRole",
        FUNCTIONS / "strands_chat_interface" / "lambda_function.py",
    ),
    "SummaryRegeneratorFunction": (
        "SummaryRegeneratorFunctionExecutionRole",
        FUNCTIONS / "summary_regenerator" / "index.py",
    ),
    "AgendaDeriverFunction": (
        "AgendaDeriverFunctionExecutionRole",
        FUNCTIONS / "agenda_deriver" / "index.py",
    ),
    "MCPServerAnalyticsFunction": (None, FUNCTIONS / "mcp_analytics" / "tools" / "ask_assistant.py"),
}


@pytest.fixture(scope="module")
def resources() -> dict:
    return flattened()["Resources"]


def _statements(resources: dict, function: str, role: str | None) -> list:
    if role is None:
        policies = resources[function]["Properties"].get("Policies") or []
        return [s for p in policies if isinstance(p, dict) for s in p.get("Statement", [])]
    return [
        s
        for p in resources[role]["Properties"].get("Policies") or []
        for s in p["PolicyDocument"]["Statement"]
        if isinstance(s, dict)
    ]


def _actions(statement: dict) -> list:
    action = statement.get("Action", [])
    return action if isinstance(action, list) else [action]


@pytest.mark.parametrize("function", sorted(COUNTERS))
def test_each_counting_function_reads_the_limit_from_the_configuration(resources, function):
    props = resources[function]["Properties"]
    assert "CONFIGURATION_TABLE_NAME" in props["Environment"]["Variables"]
    assert "configuration_layer" in function_layers(resources[function])
    statements = _statements(resources, function, COUNTERS[function][0])
    reads = [
        s
        for s in statements
        if "dynamodb:GetItem" in _actions(s) and "Configuration" in str(s.get("Resource"))
    ]
    assert reads, f"{function} may not read the configuration table"


@pytest.mark.parametrize("function", sorted(COUNTERS))
def test_each_counting_function_may_update_only_usr_partitions_for_its_count(resources, function):
    statements = _statements(resources, function, COUNTERS[function][0])
    counts = [
        s
        for s in statements
        if "dynamodb:UpdateItem" in _actions(s)
        and "usr#*"
        in (s.get("Condition") or {}).get("ForAllValues:StringLike", {}).get("dynamodb:LeadingKeys", [])
    ]
    assert counts, f"{function} may not update its callers' daily request counts"


@pytest.mark.parametrize("function", sorted(COUNTERS))
def test_each_counting_function_calls_reserve(function):
    tree = ast.parse(COUNTERS[function][1].read_text(encoding="utf-8"))
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "lma_request_limits"
    }
    assert {"reserve", "release"} <= called, f"{function} calls {sorted(called)}"
