# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The MCP Server app client's secret is read from Amazon Cognito, not from a stack output.

Stack outputs are readable by anyone who may describe the stack. The secret is
read with cognito-idp:DescribeUserPoolClient instead; the outputs give the
command that does so (MCPServerClientSecretCommand), which holds the pool and
client ids only. See docs/amazon-quick-mcp-setup.md.
"""

from __future__ import annotations

from pathlib import Path

from ai_stack_templates import all_template_paths, load

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN = REPO_ROOT / "lma-main.yaml"


def _templates() -> list[Path]:
    return [MAIN, REPO_ROOT / "lma-cognito-stack" / "deployment" / "lma-cognito-stack.yaml", *all_template_paths()]


def _attributes(value) -> list[str]:
    """Every attribute an output value reads with Fn::GetAtt, as "Resource.Attribute"."""
    if isinstance(value, dict):
        found = []
        for key, inner in value.items():
            if key == "Fn::GetAtt":
                found.append(inner if isinstance(inner, str) else ".".join(map(str, inner)))
            else:
                found.extend(_attributes(inner))
        return found
    if isinstance(value, list):
        return [attribute for inner in value for attribute in _attributes(inner)]
    return []


def test_no_stack_output_holds_an_app_client_secret() -> None:
    for path in _templates():
        for name, output in (load(path).get("Outputs") or {}).items():
            for attribute in _attributes(output.get("Value")):
                assert not attribute.endswith(".ClientSecret"), f"{path.name} output {name} gives {attribute}"
                assert not attribute.endswith("Outputs.MCPServerClientSecret"), (
                    f"{path.name} output {name} forwards {attribute}"
                )


def test_the_outputs_give_the_command_that_reads_the_secret_from_cognito() -> None:
    ai_outputs = load(REPO_ROOT / "lma-ai-stack" / "deployment" / "lma-ai-stack.yaml")["Outputs"]
    command = ai_outputs["MCPServerClientSecretCommand"]
    assert command["Condition"] == "ShouldEnableMCPServer"
    text = command["Value"]["Fn::Sub"]
    assert text.startswith("aws cognito-idp describe-user-pool-client ")
    assert "--user-pool-id ${UserPoolId}" in text
    assert "--client-id ${MCPServerExternalAppClient}" in text
    assert text.endswith("--query UserPoolClient.ClientSecret --output text")
    main_outputs = load(MAIN)["Outputs"]
    assert main_outputs["MCPServerClientSecretCommand"]["Value"] == {
        "Fn::GetAtt": "AISTACK.Outputs.MCPServerClientSecretCommand"
    }
    assert "MCPServerClientSecret" not in main_outputs and "MCPServerClientSecret" not in ai_outputs
