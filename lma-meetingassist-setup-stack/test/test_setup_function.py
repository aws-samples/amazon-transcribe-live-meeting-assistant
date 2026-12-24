#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The setup custom resource: the transcript knowledge base query function, and
the meeting assistant's layers.

The query function lives in the AI stack's Lambda resolvers nested stack, so the
AI stack has no resource of that logical ID; the main template passes the
function's name in instead. The resource also sets the meeting assistant's
layers to the list its template gives the function (ensureMeetingAssistLayers).
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
sys.modules.setdefault("cfnresponse", types.SimpleNamespace(SUCCESS="SUCCESS", FAILED="FAILED"))

import setup_function as setup_fn  # pytest reads a module-level setup_function as a hook

ROOT = Path(__file__).resolve().parents[2]


def test_uses_the_function_name_passed_in(monkeypatch):
    def no_lookup(*_args):
        raise AssertionError("looked up in the AI stack")

    monkeypatch.setattr(setup_fn, "getStackResource", no_lookup)
    props = {"AISTACK": "arn:stack/LMA-AISTACK", "QueryKnowledgeBaseResolverFunction": "LMA-qkb-fn"}
    assert setup_fn.queryKnowledgeBaseResolverFunctionName(props) == "LMA-qkb-fn"


@pytest.mark.parametrize("props", [{"AISTACK": "arn:stack/LMA-AISTACK"},
                                   {"AISTACK": "arn:stack/LMA-AISTACK",
                                    "QueryKnowledgeBaseResolverFunction": ""}])
def test_without_a_name_looks_the_function_up_in_the_ai_stack(monkeypatch, props):
    calls = []
    monkeypatch.setattr(setup_fn, "getStackResource",
                        lambda stack, logical: calls.append((stack, logical)) or "found-fn")
    assert setup_fn.queryKnowledgeBaseResolverFunctionName(props) == "found-fn"
    assert calls == [("arn:stack/LMA-AISTACK", "QueryKnowledgeBaseResolverFunction")]


def test_the_templates_pass_the_name_from_the_resolvers_stack():
    resolvers = (ROOT / "lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml").read_text()
    ai_stack = (ROOT / "lma-ai-stack/deployment/lma-ai-stack.yaml").read_text()
    main = (ROOT / "lma-main.yaml").read_text()
    setup = (ROOT / "lma-meetingassist-setup-stack/template.yaml").read_text()
    assert "QueryKnowledgeBaseResolverFunctionName:\n    Value: !Ref QueryKnowledgeBaseResolverFunction" in resolvers
    assert "!GetAtt LambdaResolversStack.Outputs.QueryKnowledgeBaseResolverFunctionName" in ai_stack
    assert "QueryKnowledgeBaseResolverFunction: !GetAtt AISTACK.Outputs.QueryKnowledgeBaseResolverFunctionName" in main
    assert "QueryKnowledgeBaseResolverFunction: !Ref QueryKnowledgeBaseResolverFunction" in setup


class _FakeWaiter:
    def __init__(self, calls):
        self.calls = calls

    def wait(self, **kwargs):
        assert kwargs["WaiterConfig"] == setup_fn.LAYER_WAIT
        self.calls.append(("wait", kwargs["FunctionName"]))


class _Conflict(Exception):
    """Stands in for Lambda's ResourceConflictException."""


class _FakeLambda:
    def __init__(self, layers, conflicts=0):
        self.layers = list(layers)
        self.calls = []
        self.conflicts = conflicts
        self.exceptions = types.SimpleNamespace(ResourceConflictException=_Conflict)

    def get_waiter(self, name):
        assert name == "function_updated_v2"
        return _FakeWaiter(self.calls)

    def get_function_configuration(self, FunctionName):  # noqa: N803 - boto3's names
        return {"Layers": [{"Arn": arn} for arn in self.layers]}

    def update_function_configuration(self, FunctionName, Layers):  # noqa: N803
        self.calls.append(("update", FunctionName, list(Layers)))
        if self.conflicts:
            self.conflicts -= 1
            raise _Conflict()
        self.layers = list(Layers)


BOTO3 = "arn:aws:lambda:us-east-1:123456789012:layer:Boto3Layer:4"
STRANDS = "arn:aws:lambda:us-east-1:123456789012:layer:LMA-strands-layer:2"
CONFIG = "arn:aws:lambda:us-east-1:123456789012:layer:ConfigurationPythonLayer:7"
MCP = "arn:aws:lambda:us-east-1:123456789012:layer:LMA-AISTACK-X-mcp-servers:5"


def test_a_meeting_assistant_left_with_only_the_mcp_layer_gets_its_layers_back(monkeypatch):
    fake = _FakeLambda([MCP])
    monkeypatch.setattr(setup_fn, "lam", fake)
    props = {"StrandsMeetingAssistFunction": "STRANDS-LMA-MeetingAssist",
             "StrandsMeetingAssistLayers": [BOTO3, STRANDS, CONFIG, MCP]}
    setup_fn.ensureMeetingAssistLayers(props)
    assert ("update", "STRANDS-LMA-MeetingAssist", [BOTO3, STRANDS, CONFIG, MCP]) in fake.calls
    assert fake.calls[-1] == ("wait", "STRANDS-LMA-MeetingAssist")


def test_a_meeting_assistant_with_its_layers_is_left_alone(monkeypatch):
    fake = _FakeLambda([BOTO3, STRANDS, CONFIG])
    monkeypatch.setattr(setup_fn, "lam", fake)
    setup_fn.ensureMeetingAssistLayers({"StrandsMeetingAssistFunction": "STRANDS-LMA-MeetingAssist",
                                        "StrandsMeetingAssistLayers": [BOTO3, STRANDS, CONFIG]})
    assert [c for c in fake.calls if c[0] == "update"] == []


def test_no_strands_meeting_assistant_sets_no_layers(monkeypatch):
    fake = _FakeLambda([])
    monkeypatch.setattr(setup_fn, "lam", fake)
    setup_fn.ensureMeetingAssistLayers({})
    assert fake.calls == []


def test_the_setup_resource_is_given_the_functions_own_layer_list():
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    Loader.add_multi_constructor(
        "!", lambda loader, suffix, node: {suffix: loader.construct_sequence(node, deep=True)
                                          if isinstance(node, yaml.SequenceNode)
                                          else loader.construct_scalar(node)})
    template = yaml.load((ROOT / "lma-meetingassist-setup-stack/template.yaml").read_text(), Loader=Loader)
    resources = template["Resources"]
    function_layers = resources["StrandsMeetingAssistFunction"]["Properties"]["Layers"]
    given = resources["SetupFunctionResource"]["Properties"]["StrandsMeetingAssistLayers"]["If"]
    assert given[0] == "ShouldDeployStrandsFunction"
    assert given[1] == function_layers
    granted = [
        r
        for policy in resources["SetupFunctionRole"]["Properties"]["Policies"]
        for statement in policy["PolicyDocument"]["Statement"]
        if "lambda:GetLayerVersion" in statement["Action"]
        for r in statement["Resource"]
    ]
    names = [g["Sub"].split(":layer:")[1] for g in granted]
    assert names == [
        "Boto3Layer:*",
        "${LMAStackName}-strands-layer:*",
        "ConfigurationPythonLayer:*",
        "${LMAStackName}-AISTACK-*-mcp-servers:*",
    ]
    strands = resources["StrandsLayer"]["Properties"]["LayerName"]["Sub"]
    assert strands == "${LMAStackName}-strands-layer"


def test_setting_the_layers_is_retried_while_another_change_applies(monkeypatch):
    fake = _FakeLambda([MCP], conflicts=2)
    monkeypatch.setattr(setup_fn, "lam", fake)
    monkeypatch.setattr(setup_fn.time, "sleep", lambda _seconds: None)
    setup_fn.ensureMeetingAssistLayers({"StrandsMeetingAssistFunction": "STRANDS-LMA-MeetingAssist",
                                        "StrandsMeetingAssistLayers": [BOTO3, STRANDS, CONFIG, MCP]})
    assert len([c for c in fake.calls if c[0] == "update"]) == 3
    assert fake.layers == [BOTO3, STRANDS, CONFIG, MCP]


def test_the_setup_function_retries_throttled_lambda_calls():
    retries = setup_fn.lam.meta.config.retries
    assert retries["mode"] == "standard"
    assert retries["total_max_attempts"] >= 10 or retries.get("max_attempts", 0) >= 10
