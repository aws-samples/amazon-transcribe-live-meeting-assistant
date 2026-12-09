# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The two MCP front doors describe the tools they share alike (no AWS).

The API key endpoint lists every tool from ``MCP_TOOLS`` (index.py) and
``MEETING_TOOLS`` (tool_definitions.py). The OAuth endpoint, an AgentCore
Gateway target, offers the seven original tools with their original arguments, and declares its
own copy of each in the stack template. A client learns a tool's arguments only
from that description, so each copy has the API key endpoint's description and
input schema, without the arguments the gateway does not take
(``GATEWAY_WITHOUT``). The handler refuses every call on the gateway path, since
the gateway passes it no caller identity; the target still declares the tools.

The gateway's schema format has Type, Description, Properties, Items and
Required only, so ``enum`` and ``additionalProperties`` are left out of the
comparison; the descriptions name the accepted values instead. Annotations are
the API key endpoint's alone.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

AI_STACK = Path(__file__).resolve().parents[1]
TEMPLATE = AI_STACK / "deployment" / "lma-ai-stack.yaml"
MCP_LAMBDA = AI_STACK / "source" / "lambda_functions" / "mcp_analytics"
ON_UPDATE_CALL = AI_STACK / "source" / "ui" / "src" / "graphql" / "queries" / "onUpdateCall.js"
GATEWAY_KEYS = {"Type", "Description", "Properties", "Items", "Required"}
# Every meeting preparation argument (index.PREPARATION_ARGUMENTS), left out of
# every gateway tool's schema: schedule_meeting's and start_meeting_now's, and the
# gateway's list_meetings has no labels or audience filter either.
GATEWAY_WITHOUT = (
    "labels",
    "audience",
    "context",
    "checklist",
    "shareWith",
    "summaryProfile",
    "guidance",
    "participants",
    "playbook",
)


class _CfnLoader(yaml.SafeLoader):
    """YAML loader that tolerates CloudFormation short-form intrinsics."""


def _intrinsic(loader: yaml.Loader, tag_suffix: str, node: yaml.Node):  # noqa: ANN202
    name = f"Fn::{tag_suffix}" if tag_suffix != "Ref" else "Ref"
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _intrinsic)


def _text(value: str) -> str:
    return " ".join(value.split())


def _index_tree() -> ast.Module:
    return ast.parse((MCP_LAMBDA / "index.py").read_text(encoding="utf-8"))


def _original_tools() -> list:
    return next(
        ast.literal_eval(node.value)
        for node in _index_tree().body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "MCP_TOOLS" for t in node.targets)
    )


def _as_gateway_tool(tool: dict) -> dict:
    """An original tool as the gateway offers it: without GATEWAY_WITHOUT."""
    schema = dict(tool["inputSchema"])
    schema["properties"] = {
        key: value for key, value in schema["properties"].items() if key not in GATEWAY_WITHOUT
    }
    return {**tool, "inputSchema": schema}


def _api_key_tools() -> list:
    original = _original_tools()
    spec = importlib.util.spec_from_file_location(
        "mcp_tool_definitions", MCP_LAMBDA / "tool_definitions.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [*original, *module.MEETING_TOOLS]


def _gateway_tools() -> list:
    resources = yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)["Resources"]
    for resource in resources.values():
        config = (resource.get("Properties") or {}).get("TargetConfiguration") or {}
        payload = ((config.get("Mcp") or {}).get("Lambda") or {}).get("ToolSchema", {})
        if "InlinePayload" in payload:
            return payload["InlinePayload"]
    raise AssertionError("the gateway target has no tool schema")


def _as_gateway(schema: dict) -> dict:
    """An MCP input schema as the gateway's format writes it."""
    out = {"Type": schema["type"]}
    if "description" in schema:
        out["Description"] = _text(schema["description"])
    if "properties" in schema:
        out["Properties"] = {key: _as_gateway(value) for key, value in schema["properties"].items()}
    if "items" in schema:
        out["Items"] = _as_gateway(schema["items"])
    if schema.get("required"):
        out["Required"] = list(schema["required"])
    return out


def _normalized(schema: dict) -> dict:
    out = dict(schema)
    if "Description" in out:
        out["Description"] = _text(out["Description"])
    if "Properties" in out:
        out["Properties"] = {key: _normalized(value) for key, value in out["Properties"].items()}
    if "Items" in out:
        out["Items"] = _normalized(out["Items"])
    return out


def test_the_gateway_offers_the_seven_original_tools_in_order() -> None:
    assert [tool["Name"] for tool in _gateway_tools()] == [
        tool["name"] for tool in _original_tools()
    ]
    api_key = [tool["name"] for tool in _api_key_tools()]
    assert api_key[:7] == [tool["Name"] for tool in _gateway_tools()]


def _resources() -> dict:
    return yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_CfnLoader)["Resources"]


def test_the_handler_reads_no_caller_from_a_gateway_event() -> None:
    """On the gateway path the caller comes from the propagated token, never from the event.

    The unit tests in mcp_analytics/test_gateway_identity.py call the handler; this
    holds the source to it as well, so a later change that reads claims from the
    event again has to change it.
    """
    index_source = (MCP_LAMBDA / "index.py").read_text(encoding="utf-8")
    identity_source = (MCP_LAMBDA / "gateway_identity.py").read_text(encoding="utf-8")
    for source in (index_source, identity_source):
        assert '"claims"' not in source
        assert "cognito:groups" not in source
    assert "gateway_identity.resolve_caller(gateway)" in index_source
    assert "verify_access_token(propagated_token(custom))" in identity_source


def test_the_gateway_hands_its_target_the_callers_token_through_its_interceptor() -> None:
    """The MCP server function is the gateway's REQUEST interceptor, with the request headers.

    The gateway forwards an Authorization header that its interceptor returns to the
    target's client context. The target allowlists no request header, so no header a
    client sends reaches that context.
    """
    resources = _resources()
    gateway = resources["MCPServerGateway"]["Properties"]
    (interceptor,) = gateway["InterceptorConfigurations"]
    assert interceptor["InterceptionPoints"] == ["REQUEST"]
    assert interceptor["InputConfiguration"]["PassRequestHeaders"] is True
    arn = interceptor["Interceptor"]["Lambda"]["Arn"]["Fn::Sub"]
    assert arn.endswith(":function:${MCPServerAnalyticsFunction}")
    target = resources["MCPServerGatewayTarget"]["Properties"]
    assert target["TargetConfiguration"]["Mcp"]["Lambda"]["LambdaArn"]["Fn::Sub"] == arn
    assert not (target.get("MetadataConfiguration") or {}).get("AllowedRequestHeaders")
    invoke = resources["MCPServerGatewayExecutionRole"]["Properties"]["Policies"][0]
    assert invoke["PolicyDocument"]["Statement"][0]["Resource"] == {
        "Fn::GetAtt": "MCPServerAnalyticsFunction.Arn"
    }


def test_the_mcp_server_function_can_verify_the_gateway_caller() -> None:
    """It knows the app client the gateway admits, and may read the caller's account and groups."""
    function = _resources()["MCPServerAnalyticsFunction"]["Properties"]
    variables = function["Environment"]["Variables"]
    assert variables["MCP_SERVER_CLIENT_ID"] == {"Ref": "MCPServerExternalAppClient"}
    assert variables["USER_POOL_ID"] == {"Ref": "UserPoolId"}
    actions = {
        action
        for policy in function["Policies"]
        if isinstance(policy, dict) and "Statement" in policy
        for statement in policy["Statement"]
        for action in statement.get("Action", [])
    }
    assert {"cognito-idp:AdminGetUser", "cognito-idp:AdminListGroupsForUser"} <= actions
    requirements = (MCP_LAMBDA / "requirements.txt").read_text(encoding="utf-8")
    assert "pyjwt[crypto]" in requirements


@pytest.mark.parametrize("tool", _original_tools(), ids=lambda tool: tool["name"])
def test_each_gateway_tool_is_described_as_on_the_api_key_endpoint(tool: dict) -> None:
    gateway = next(entry for entry in _gateway_tools() if entry["Name"] == tool["name"])
    expected = _as_gateway_tool(tool)
    assert _text(gateway["Description"]) == _text(expected["description"])
    assert _normalized(gateway["InputSchema"]) == _as_gateway(expected["inputSchema"])


def test_the_gateway_schema_uses_only_the_keys_its_format_has() -> None:
    def keys(schema: dict) -> set:
        found = set(schema)
        for value in (schema.get("Properties") or {}).values():
            found |= keys(value)
        if "Items" in schema:
            found |= keys(schema["Items"])
        return found

    for tool in _gateway_tools():
        assert keys(tool["InputSchema"]) <= GATEWAY_KEYS, tool["Name"]


@pytest.mark.parametrize("tool", _api_key_tools(), ids=lambda tool: tool["name"])
def test_each_tool_declares_all_three_hints(tool: dict) -> None:
    annotations = tool["annotations"]
    for hint in ("readOnlyHint", "destructiveHint", "idempotentHint"):
        assert isinstance(annotations.get(hint), bool), (tool["name"], hint)
    if annotations["readOnlyHint"]:
        assert annotations["destructiveHint"] is False, tool["name"]


def test_the_server_selects_what_the_meeting_page_subscribes_to() -> None:
    """Every Call mutation the MCP server makes publishes a whole onUpdateCall message."""
    ui = ON_UPDATE_CALL.read_text(encoding="utf-8")
    ui_selection = ui[ui.index("onUpdateCall {") + len("onUpdateCall {") : ui.rindex("}\n  }\n`")]
    source = (MCP_LAMBDA / "tools" / "call_fields.py").read_text(encoding="utf-8")
    server = re.search(r'SUBSCRIBED_CALL_FIELDS = """(.*?)"""', source, re.S).group(1)
    assert _text(server) == _text(ui_selection)


def _accepts(schema: dict, value) -> bool:
    """The subset of JSON Schema the participants argument uses: anyOf, object, string."""
    if "anyOf" in schema:
        return any(_accepts(option, value) for option in schema["anyOf"])
    if schema.get("type") == "string":
        return isinstance(value, str)
    if schema.get("type") == "object":
        return isinstance(value, dict) and all(key in value for key in schema.get("required", []))
    if schema.get("type") == "array":
        return isinstance(value, list) and all(_accepts(schema["items"], item) for item in value)
    raise AssertionError(f"unexpected schema {schema}")


@pytest.mark.parametrize(
    "name", ["schedule_meeting", "start_meeting_now", "update_scheduled_meeting"]
)
def test_the_participants_argument_accepts_the_documented_forms(name: str) -> None:
    """An entry is {name, email} or an email address on its own, as the docs show and
    tools/preparation.participants_input takes; an entry without an email is refused."""
    tool = next(t for t in _api_key_tools() if t["name"] == name)
    schema = tool["inputSchema"]["properties"]["participants"]
    docs = (AI_STACK.parent / "docs" / "mcp-tools-reference.md").read_text(encoding="utf-8")
    example = re.search(r'"participants": (\[.*?\])\n', docs).group(1)
    assert _accepts(schema, json.loads(example))
    assert _accepts(schema, [{"email": "ana@example.com"}, "bo@example.org"])
    assert not _accepts(schema, [{"name": "No address"}])
