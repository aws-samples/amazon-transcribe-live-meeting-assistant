# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Attaching the MCP servers layer to the meeting assistant, and keeping it there.

The MCP layer build (``MCPLayerBuildProject``) publishes a layer version and
attaches it to the meeting assistant function. The attach step is run here, as
the buildspec writes it, under ``bash`` with the real ``jq`` and a stand-in
``aws`` command that answers from a recorded function configuration (applying
the ``--query`` with JMESPath, as the CLI does) and records what the step asks
for. The step must keep every other layer of the function, fail the build when
it cannot read or set the layers, and record which MCP layer the function keeps.

The meeting assistant's nested stack reads that record when it sets the
function's layers, so a stack update keeps the layer; the template tests below
hold the two stacks, and ``lma-main.yaml`` between them, to that contract.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened, load

REPO = Path(__file__).resolve().parents[2]
MEETING_ASSIST_TEMPLATE = REPO / "lma-meetingassist-setup-stack" / "template.yaml"
MAIN_TEMPLATE = REPO / "lma-main.yaml"

REGION = "us-east-1"
ACCOUNT = "123456789012"
AI_STACK = "LMA-AISTACK-ABC"
FUNCTION = "STRANDS-LMA-MeetingAssist"
PARAMETER = "LMA-MCPServersLayerArn"
BOTO3 = f"arn:aws:lambda:{REGION}:{ACCOUNT}:layer:Boto3Layer:12"
STRANDS = f"arn:aws:lambda:{REGION}:{ACCOUNT}:layer:LMA-strands-layer:3"
CONFIG = f"arn:aws:lambda:{REGION}:{ACCOUNT}:layer:LMA-configuration-layer:9"
OLD_MCP = f"arn:aws:lambda:{REGION}:{ACCOUNT}:layer:{AI_STACK}-mcp-servers:6"
NEW_MCP = f"arn:aws:lambda:{REGION}:{ACCOUNT}:layer:{AI_STACK}-mcp-servers:7"

#: An action an admin's change starts the build with (mcp_server_manager).
REBUILD = "UPDATE_MCP_SERVER"

PYPI_SERVER = {
    "PackageType": {"S": "pypi"},
    "NpmPackage": {"S": "awslabs.aws-documentation-mcp-server"},
}
HTTP_SERVER = {"PackageType": {"S": "streamable-http"}, "NpmPackage": {"S": ""}}

#: A stand-in for the AWS CLI: answers from state.json and appends each call it
#: is asked to make to calls.json.
STUB = r"""
import json, os, sys
import jmespath

here = os.environ["STUB_DIR"]
state = json.load(open(os.path.join(here, "state.json")))
args = sys.argv[1:]


def opt(name):
    return args[args.index(name) + 1] if name in args else None


def record(entry):
    path = os.path.join(here, "calls.json")
    calls = json.load(open(path)) if os.path.exists(path) else []
    calls.append(entry)
    json.dump(calls, open(path, "w"))


service, op = args[0], args[1]
if (service, op) == ("lambda", "get-function"):
    if state.get("fail_lookup"):
        sys.stderr.write("An error occurred (TooManyRequestsException)\n")
        sys.exit(254)
    if not state["function_exists"]:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n")
        sys.exit(254)
    sys.exit(0)
if (service, op) == ("lambda", "get-function-configuration"):
    if state.get("fail_read"):
        sys.stderr.write("An error occurred (AccessDeniedException)\n")
        sys.exit(254)
    record({"call": "get-function-configuration"})
    print(json.dumps(jmespath.search(opt("--query"), state["configuration"])))
    sys.exit(0)
if (service, op) == ("lambda", "update-function-configuration"):
    start = args.index("--layers") + 1
    layers = []
    for value in args[start:]:
        if value.startswith("--"):
            break
        layers.append(value)
    record({"call": "update-function-configuration", "layers": layers})
    if not state.get("fail_update") and not state.get("conflicts"):
        # What the function has once this change applies, or what another
        # build that overlaps this one left there.
        applied = state.get("overlapping_layers") or layers
        state["configuration"]["Layers"] = [{"Arn": arn} for arn in applied]
        json.dump(state, open(os.path.join(here, "state.json"), "w"))
    if state.get("fail_update"):
        sys.stderr.write("An error occurred (AccessDeniedException)\n")
        sys.exit(254)
    if state.get("conflicts", 0) > 0:
        state["conflicts"] -= 1
        json.dump(state, open(os.path.join(here, "state.json"), "w"))
        sys.stderr.write("An error occurred (ResourceConflictException)\n")
        sys.exit(254)
    print("InProgress")
    sys.exit(0)
if (service, op) == ("lambda", "wait"):
    record({"call": "wait", "waiter": args[2]})
    sys.exit(255 if state.get("fail_wait") else 0)
if (service, op) == ("ssm", "put-parameter"):
    record({"call": "put-parameter", "name": opt("--name"), "value": opt("--value")})
    sys.exit(254 if state.get("fail_record") else 0)
if (service, op) == ("dynamodb", "update-item"):
    record({"call": "update-item", "values": opt("--expression-attribute-values")})
    sys.exit(0)
sys.stderr.write("unexpected call: %r\n" % (args,))
sys.exit(2)
"""


@pytest.fixture(scope="module")
def resources() -> dict:
    return flattened()["Resources"]


def _build_commands(resources: dict) -> list[str]:
    spec = yaml.safe_load(resources["MCPLayerBuildProject"]["Properties"]["Source"]["BuildSpec"])
    return spec["phases"]["build"]["commands"]


@pytest.fixture(scope="module")
def attach_step(resources: dict) -> str:
    steps = [c for c in _build_commands(resources) if "update-function-configuration" in c]
    assert len(steps) == 1, (
        "expected one buildspec command that sets the meeting assistant's layers"
    )
    return steps[0]


@pytest.fixture
def run_attach(attach_step: str, tmp_path: Path):
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            pytest.fail("jq is not installed; CI must install it to run the buildspec step")
        pytest.skip("jq is not installed")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "aws"
    stub.write_text(f"#!{sys.executable}\n{STUB}")
    stub.chmod(0o755)
    # The step's retry pauses need not be waited out here.
    pause = bin_dir / "sleep"
    pause.write_text("#!/bin/sh\nexit 0\n")
    pause.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    # The step reads the build's earlier output from /tmp; give it its own copy.
    script = attach_step.replace("/tmp/", f"{work}/")

    def run(
        configuration: dict | None, servers: list[dict], action: str = "", **flags
    ) -> tuple[int, list]:
        (work / "version.txt").write_text("7\n")
        (work / "servers.json").write_text(json.dumps({"Items": servers}))
        state = {
            "function_exists": configuration is not None,
            "configuration": configuration or {},
            **flags,
        }
        (tmp_path / "state.json").write_text(json.dumps(state))
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(tmp_path),
            "FUNCTION_NAME": FUNCTION,
            "STACK_NAME": AI_STACK,
            "AWS_PARTITION": "aws",
            "AWS_DEFAULT_REGION": REGION,
            "AWS_ACCOUNT_ID": ACCOUNT,
            "MCP_SERVERS_TABLE": "servers",
            "MCP_LAYER_PARAMETER": PARAMETER,
            "ACTION": action,
            "SERVER_ID": "server-1" if action else "",
        }
        result = subprocess.run(
            ["bash", "-c", script], env=env, capture_output=True, text=True, check=False
        )
        calls_path = tmp_path / "calls.json"
        calls = json.loads(calls_path.read_text()) if calls_path.exists() else []
        if calls_path.exists():
            calls_path.unlink()
        return result.returncode, calls

    return run


def _layers_set(calls: list) -> list[list[str]]:
    return [c["layers"] for c in calls if c["call"] == "update-function-configuration"]


def _recorded(calls: list) -> list[tuple[str, str]]:
    return [(c["name"], c["value"]) for c in calls if c["call"] == "put-parameter"]


def _configuration(*layers: str) -> dict:
    return {"FunctionName": FUNCTION, "Layers": [{"Arn": arn, "CodeSize": 1} for arn in layers]}


def test_attaching_keeps_the_other_layers_and_replaces_the_earlier_mcp_layer(run_attach):
    code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG, OLD_MCP), [PYPI_SERVER])
    assert code == 0
    assert _layers_set(calls) == [[BOTO3, STRANDS, CONFIG, NEW_MCP]]


def test_a_function_without_layers_gets_the_mcp_layer(run_attach):
    code, calls = run_attach({"FunctionName": FUNCTION}, [PYPI_SERVER])
    assert code == 0
    assert _layers_set(calls) == [[NEW_MCP]]


def test_the_attached_layer_is_recorded_while_a_server_has_a_package(run_attach):
    code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG), [HTTP_SERVER, PYPI_SERVER])
    assert code == 0
    assert _recorded(calls) == [(PARAMETER, NEW_MCP)]


def test_a_server_without_a_package_type_counts_as_packaged(run_attach):
    legacy = {"NpmPackage": {"S": "some-mcp-server"}}
    code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG), [legacy])
    assert code == 0
    assert _recorded(calls) == [(PARAMETER, NEW_MCP)]


def test_none_is_recorded_when_no_installed_server_has_a_package(run_attach):
    for servers in ([], [HTTP_SERVER]):
        code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG, OLD_MCP), servers)
        assert code == 0
        assert _recorded(calls) == [(PARAMETER, "none")]


def test_the_build_fails_when_it_cannot_read_the_current_layers(run_attach):
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], action=REBUILD, fail_read=True
    )
    assert code != 0
    assert _layers_set(calls) == []
    assert _recorded(calls) == []


def test_an_install_whose_layers_cannot_be_read_is_marked_failed(run_attach):
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG),
        [PYPI_SERVER],
        action="INSTALL_MCP_SERVER",
        fail_read=True,
    )
    assert code != 0
    updates = [c for c in calls if c["call"] == "update-item"]
    assert len(updates) == 1 and '"FAILED"' in updates[0]["values"]


def test_the_build_fails_when_it_cannot_set_the_layers(run_attach):
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], action=REBUILD, fail_update=True
    )
    assert code != 0
    assert _recorded(calls) == []


def test_the_layers_are_applied_before_the_layer_is_recorded(run_attach):
    code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER])
    assert code == 0
    order = [c["call"] for c in calls]
    # Waits for any earlier change first, and for its own change before recording.
    assert order == [
        "wait",
        "get-function-configuration",
        "update-function-configuration",
        "wait",
        "get-function-configuration",
        "put-parameter",
    ]
    assert calls[0]["waiter"] == calls[3]["waiter"] == "function-updated-v2"


def test_the_build_fails_when_the_layers_are_not_applied(run_attach):
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], action=REBUILD, fail_wait=True
    )
    assert code != 0
    assert _recorded(calls) == []


def test_setting_the_layers_is_retried_while_the_function_applies_another_change(run_attach):
    code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], conflicts=2)
    assert code == 0
    assert len(_layers_set(calls)) == 3
    assert _recorded(calls) == [(PARAMETER, NEW_MCP)]


def test_the_build_fails_when_the_function_cannot_be_looked_up(run_attach):
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], action=REBUILD, fail_lookup=True
    )
    assert code != 0
    assert calls == []


def test_the_build_fails_when_it_cannot_record_the_layer(run_attach):
    code, _ = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], action=REBUILD, fail_record=True
    )
    assert code != 0


def test_a_stack_run_build_logs_a_failure_and_succeeds(run_attach):
    """The build a stack create or update runs has no ACTION: failing it would fail
    the stack operation, and a rollback would run the same build again."""
    for flags in (
        {"fail_read": True},
        {"fail_update": True},
        {"fail_wait": True},
        {"fail_record": True},
        {"fail_lookup": True},
    ):
        code, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG), [PYPI_SERVER], **flags)
        assert code == 0, flags
        if "fail_record" not in flags:  # otherwise the write was tried and refused
            assert _recorded(calls) == [], flags


def test_a_function_not_created_yet_is_left_alone(run_attach):
    code, calls = run_attach(None, [PYPI_SERVER])
    assert code == 0
    assert calls == []


# --- the templates ---------------------------------------------------------


def _statements(resources: dict, role: str) -> list[dict]:
    found = []
    for policy in resources[role]["Properties"]["Policies"]:
        found.extend(policy["PolicyDocument"]["Statement"])
    return found


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _sub_text(value) -> str:
    return value["Fn::Sub"] if isinstance(value, dict) and "Fn::Sub" in value else str(value)


def _granted(resources: dict, role: str, action: str) -> list[str]:
    return [
        _sub_text(r)
        for s in _statements(resources, role)
        if action in _as_list(s["Action"])
        for r in _as_list(s["Resource"])
    ]


def test_the_build_may_read_every_layer_of_the_meeting_assistant(resources):
    """Lambda requires lambda:GetLayerVersion on every layer of the list the build sets."""
    granted = _granted(resources, "MCPLayerBuildRole", "lambda:GetLayerVersion")
    meeting_assist = load(MEETING_ASSIST_TEMPLATE)["Resources"]
    # Boto3Layer sets no LayerName, so CloudFormation names the layer after it.
    assert "LayerName" not in meeting_assist["Boto3Layer"]["Properties"]
    strands_name = meeting_assist["StrandsLayer"]["Properties"]["LayerName"]["Fn::Sub"]
    config_name = meeting_assist["ConfigurationLayer"]["Properties"]["LayerName"]["Fn::Sub"]
    for name in ("Boto3Layer", strands_name, config_name):
        expected = (
            f"arn:${{AWS::Partition}}:lambda:${{AWS::Region}}:${{AWS::AccountId}}:layer:{name}:*"
        )
        assert expected in granted


def test_the_build_records_the_layer_in_the_stacks_parameter(resources):
    env = {
        v["Name"]: v["Value"]
        for v in resources["MCPLayerBuildProject"]["Properties"]["Environment"][
            "EnvironmentVariables"
        ]
    }
    assert env["MCP_LAYER_PARAMETER"] == {"Ref": "MCPServersLayerParameter"}
    granted = _granted(resources, "MCPLayerBuildRole", "ssm:PutParameter")
    assert granted == [
        "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/${MCPServersLayerParameter}"
    ]
    parameter = resources["MCPServersLayerParameter"]
    assert parameter["Type"] == "AWS::SSM::Parameter"
    assert parameter["Properties"]["Value"] == "none"


def test_a_release_update_records_the_layer_before_the_meeting_assistant_reads_it(resources):
    run = resources["MCPLayerCodeBuildRun"]
    # CloudFormation orders it after the parameter by DependsOn or by a Ref.
    assert "MCPServersLayerParameter" in run.get("DependsOn", []) or (
        '{"Ref": "MCPServersLayerParameter"}' in json.dumps(run["Properties"])
    )
    outputs = load(Path(__file__).resolve().parents[1] / "deployment" / "lma-ai-stack.yaml")[
        "Outputs"
    ]
    assert outputs["MCPServersLayerParameterName"]["Value"] == {"Ref": "MCPServersLayerParameter"}
    main = load(MAIN_TEMPLATE)["Resources"]["MEETINGASSISTSETUP"]
    passed = main["Properties"]["Parameters"]["MCPServersLayerArn"]
    assert passed == {"Fn::GetAtt": "AISTACK.Outputs.MCPServersLayerParameterName"}
    # The Fn::GetAtt on the AI stack's output is also what makes CloudFormation
    # update the meeting assistant's stack after the AI stack.


def test_the_meeting_assistant_lists_the_recorded_mcp_layer_last(resources):
    template = load(MEETING_ASSIST_TEMPLATE)
    parameter = template["Parameters"]["MCPServersLayerArn"]
    assert parameter["Type"] == "AWS::SSM::Parameter::Value<String>"
    assert template["Conditions"]["HasMCPServersLayer"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "MCPServersLayerArn"}, "none"]}]
    }
    layers = template["Resources"]["StrandsMeetingAssistFunction"]["Properties"]["Layers"]
    assert layers[-1] == {
        "Fn::If": ["HasMCPServersLayer", {"Ref": "MCPServersLayerArn"}, {"Ref": "AWS::NoValue"}]
    }
    # Lambda allows five layers; boto3, Strands, configuration and MCP are four.
    assert len(layers) <= 5


def test_the_build_and_the_skip_agree_on_which_servers_have_a_package(run_attach):
    """A release update that skips the build records none exactly when the build
    itself would (start_codebuild/mcp_layer.py)."""
    import importlib.util

    path = REPO / "lma-ai-stack/source/lambda_functions/start_codebuild/mcp_layer.py"
    spec = importlib.util.spec_from_file_location("mcp_layer_for_attach_test", path)
    mcp_layer = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mcp_layer
    spec.loader.exec_module(mcp_layer)
    legacy = {"NpmPackage": {"S": "some-mcp-server"}}
    for servers in ([], [HTTP_SERVER], [PYPI_SERVER], [legacy], [HTTP_SERVER, PYPI_SERVER]):
        has_package = any(line.strip() for line in mcp_layer.package_lines(servers))
        _, calls = run_attach(_configuration(BOTO3, STRANDS, CONFIG), servers)
        assert _recorded(calls) == [(PARAMETER, NEW_MCP if has_package else "none")], servers


def test_an_overlapping_build_s_layer_is_recorded_when_the_function_has_it(run_attach):
    """Another build that sets the function's layers after this one leaves its own
    MCP layer there; the record names the layer the function has, not this build's."""
    other = f"arn:aws:lambda:{REGION}:{ACCOUNT}:layer:{AI_STACK}-mcp-servers:8"
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG),
        [PYPI_SERVER],
        overlapping_layers=[BOTO3, STRANDS, CONFIG, other],
    )
    assert code == 0
    assert _recorded(calls) == [(PARAMETER, other)]


def test_an_older_layer_put_back_meanwhile_does_not_replace_this_build_s_in_the_record(run_attach):
    """The meeting assistant stack's setup resource, or a build that published
    earlier, can put an older MCP layer back after this build's change; the record
    keeps naming the newer one, so the next stack update attaches it."""
    code, calls = run_attach(
        _configuration(BOTO3, STRANDS, CONFIG, OLD_MCP),
        [PYPI_SERVER],
        overlapping_layers=[BOTO3, STRANDS, CONFIG, OLD_MCP],
    )
    assert code == 0
    assert _recorded(calls) == [(PARAMETER, NEW_MCP)]
