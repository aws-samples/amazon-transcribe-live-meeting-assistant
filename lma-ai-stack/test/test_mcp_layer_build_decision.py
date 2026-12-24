# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The MCP layer build and the stack's decision to skip it read the same servers.

``MCPLayerCodeBuildRun`` starts no build when no installed MCP server has a
package (``start_codebuild/mcp_layer.py``). It decides that from the same rows,
filtered the same way, as the buildspec's ``jq`` filters; this holds the buildspec
to the filters ``package_lines`` mirrors, and the custom resource to what it needs.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from ai_stack_templates import flattened

STARTER = Path(__file__).resolve().parents[1] / "source" / "lambda_functions" / "start_codebuild"
sys.path.insert(0, str(STARTER))
import mcp_layer  # noqa: E402  pylint: disable=wrong-import-position

#: The buildspec lines mcp_layer.package_lines mirrors, in its order.
BUILD_FILTERS = (
    'jq -r \'.Items[] | select(.PackageType.S != "streamable-http" and .PackageType.S != null)'
    " | .NpmPackage.S' /tmp/servers.json > mcp-servers.txt;",
    "jq -r '.Items[] | select(.PackageType.S == null) | .NpmPackage.S' /tmp/servers.json"
    " >> mcp-servers.txt;",
)


@pytest.fixture(scope="module")
def resources() -> dict:
    return flattened()["Resources"]


def _buildspec(resources: dict) -> str:
    return resources["MCPLayerBuildProject"]["Properties"]["Source"]["BuildSpec"]


def test_the_buildspec_filters_are_the_ones_the_decision_mirrors(resources):
    spec = _buildspec(resources)
    positions = [spec.find(line) for line in BUILD_FILTERS]
    assert all(p >= 0 for p in positions), "the buildspec's jq filters changed; update mcp_layer"
    assert positions == sorted(positions)
    assert mcp_layer.HTTP_PACKAGE_TYPE == "streamable-http"


def test_the_buildspec_queries_the_table_the_decision_reads(resources):
    spec = _buildspec(resources)
    assert 'aws dynamodb query --table-name "$MCP_SERVERS_TABLE"' in spec
    assert "AccountId = :accountId" in spec
    env = resources["MCPLayerBuildProject"]["Properties"]["Environment"]["EnvironmentVariables"]
    table = next(v["Value"] for v in env if v["Name"] == "MCP_SERVERS_TABLE")
    props = resources["MCPLayerCodeBuildRun"]["Properties"]["McpLayer"]
    assert props["ServersTable"] == table


def test_the_decision_names_the_layer_and_function_the_build_uses(resources):
    props = resources["MCPLayerCodeBuildRun"]["Properties"]["McpLayer"]
    spec = _buildspec(resources)
    assert props["LayerName"] == {"Fn::Sub": "${AWS::StackName}-mcp-servers"}
    assert '--layer-name "$STACK_NAME-mcp-servers"' in spec
    assert props["FunctionName"] == {"Fn::Sub": "STRANDS-${LMAStackName}-MeetingAssist"}
    assert 'FUNCTION_NAME="STRANDS-${LMA_STACK_NAME}-MeetingAssist"' in spec


def test_each_release_runs_the_decision(resources):
    """A new release changes the resource's properties, so CloudFormation runs it."""
    props = resources["MCPLayerCodeBuildRun"]["Properties"]
    assert props["BootstrapVersion"] == {"Ref": "BootstrapVersion"}


def test_the_decision_may_read_the_servers_and_detach_the_layer(resources):
    role = resources["LambdaCodeBuildStartBuildExecutionRole"]["Properties"]
    statements = [s for p in role["Policies"] for s in p["PolicyDocument"]["Statement"]]
    actions = {
        a
        for s in statements
        for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    for needed in (
        "dynamodb:Query",
        "kms:Decrypt",
        "lambda:GetFunctionConfiguration",
        "lambda:UpdateFunctionConfiguration",
    ):
        assert needed in actions, needed


def test_attaching_the_layer_keeps_the_functions_other_layers(resources):
    """The build reads the function's layers by ``Arn`` (a Layers entry has no
    ``LayerArn``), so the list it writes back keeps every layer but the old MCP one."""
    buildspec = _buildspec(resources)
    assert "--query 'Layers[].Arn' --output json > /tmp/current.json || fail_attach" in buildspec
    assert "LayerArn" not in buildspec


def test_the_build_may_read_every_layer_it_writes_back(resources):
    """UpdateFunctionConfiguration needs lambda:GetLayerVersion on each layer in the
    list, so the build role covers every layer the meeting assistant is given."""
    setup = (Path(__file__).resolve().parents[2] / "lma-meetingassist-setup-stack" / "template.yaml").read_text()
    function = setup[setup.index("FunctionName: !Sub \"STRANDS-${LMAStackName}-MeetingAssist\""):]
    layers_block = function[function.index("Layers:"): function.index("Timeout:")]
    assert "!Ref Boto3Layer" in layers_block and "!Ref StrandsLayer" in layers_block
    assert "!Ref ConfigurationLayer," in layers_block
    statements = resources["MCPLayerBuildRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    granted = [
        str(r)
        for st in statements
        if st.get("Action") == "lambda:GetLayerVersion"
        for r in st["Resource"]
    ]
    for name in (
        "layer:Boto3Layer:*",
        "layer:${LMAStackName}-strands-layer:*",
        "layer:${LMAStackName}-configuration-layer:*",
        # Still attached while an update from 0.4.2 or earlier runs the AI stack's part.
        "layer:ConfigurationPythonLayer:*",
    ):
        assert any(name in g for g in granted), name
    assert re.search(r"LayerName: !Sub \"\$\{LMAStackName\}-strands-layer\"", setup)
    assert re.search(r"LayerName: !Sub \"\$\{LMAStackName\}-configuration-layer\"", setup)


def test_the_detach_may_read_the_layers_it_keeps(resources):
    """The skip path's detach writes back the other layers too, so its role needs
    lambda:GetLayerVersion on them as the build role does."""
    statements = [
        st
        for policy in resources["LambdaCodeBuildStartBuildExecutionRole"]["Properties"]["Policies"]
        for st in policy["PolicyDocument"]["Statement"]
    ]
    granted = [str(r) for st in statements if st.get("Action") == "lambda:GetLayerVersion" for r in st["Resource"]]
    for name in (
        "layer:Boto3Layer:*",
        "layer:${LMAStackName}-strands-layer:*",
        "layer:${LMAStackName}-configuration-layer:*",
        # Still attached while an update from 0.4.2 or earlier runs the AI stack's part.
        "layer:ConfigurationPythonLayer:*",
    ):
        assert any(name in g for g in granted), name


def test_a_skip_may_record_that_no_mcp_layer_is_kept(resources):
    """A skip writes "none" to the parameter the meeting assistant's stack reads."""
    props = resources["MCPLayerCodeBuildRun"]["Properties"]["McpLayer"]
    assert props["ParameterName"] == {"Ref": "MCPServersLayerParameter"}
    statements = [
        st
        for policy in resources["LambdaCodeBuildStartBuildExecutionRole"]["Properties"]["Policies"]
        for st in policy["PolicyDocument"]["Statement"]
    ]
    granted = [st["Resource"] for st in statements if st.get("Action") == "ssm:PutParameter"]
    assert granted == [
        {
            "Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}"
            ":parameter/${MCPServersLayerParameter}"
        }
    ]
    assert mcp_layer.NO_LAYER == "none"
