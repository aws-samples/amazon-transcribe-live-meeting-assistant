# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The MCP servers layer leaves out the packages the meeting assistant's own layers pin.

The MCP layer build (``MCPLayerBuildProject``) installs each MCP server's package
into the layer, which is the meeting assistant's last layer, so a copy of Strands
or boto3 there would be imported in place of the pinned ones. Step 3 of the build
removes those distributions (``LAYER_EXCLUDED_PACKAGES``) after the installs and
checks the servers' requirements on them against the versions the function's
other layers hold; the next step records a warning on a server whose
requirements those versions do not meet.

Both steps are run here as the buildspec writes them, under ``bash`` with the
real ``jq`` and a stand-in ``aws`` command, over a layer directory of made-up
distributions and layer zips served from ``file://`` URLs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened

REPO = Path(__file__).resolve().parents[2]
MEETING_ASSIST = REPO / "lma-meetingassist-setup-stack"

EXCLUDED = "strands-agents boto3 botocore s3transfer"
FUNCTION = "STRANDS-LMA-MeetingAssist"
BOTO3_LAYER = "arn:aws:lambda:us-east-1:123456789012:layer:Boto3Layer:12"
STRANDS_LAYER = "arn:aws:lambda:us-east-1:123456789012:layer:LMA-strands-layer:3"
MCP_LAYER = "arn:aws:lambda:us-east-1:123456789012:layer:LMA-AISTACK-ABC-mcp-servers:6"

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
if (service, op) == ("lambda", "get-function-configuration"):
    if state.get("fail_read"):
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n")
        sys.exit(254)
    print(json.dumps(jmespath.search(opt("--query"), state["configuration"])))
    sys.exit(0)
if (service, op) == ("lambda", "get-layer-version-by-arn"):
    print(state["locations"][opt("--arn")])
    sys.exit(0)
if (service, op) == ("dynamodb", "update-item"):
    record({
        "key": json.loads(opt("--key")),
        "expression": opt("--update-expression"),
        "condition": opt("--condition-expression"),
        "values": json.loads(opt("--expression-attribute-values") or "null"),
    })
    sys.exit(0)
sys.stderr.write("unexpected call: %r\n" % (args,))
sys.exit(2)
"""


def _commands() -> list[str]:
    spec = flattened()["Resources"]["MCPLayerBuildProject"]["Properties"]["Source"]["BuildSpec"]
    return yaml.safe_load(spec)["phases"]["build"]["commands"]


def _one(commands: list[str], marker: str) -> str:
    found = [c for c in commands if marker in c]
    assert len(found) == 1, f"expected one buildspec command containing {marker!r}"
    return found[0]


@pytest.fixture(scope="module")
def steps() -> dict:
    commands = _commands()
    return {
        "exclude": _one(commands, "Step 3 - Leaving out"),
        "record": _one(commands, "SET BuildWarning"),
    }


def _dist(layer: Path, name: str, version: str, files: dict[str, str], requires=()) -> None:
    """A distribution as pip --target installs it: its files and a dist-info."""
    info = layer / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines += [f"Requires-Dist: {r}" for r in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n\nA description.\n")
    record = []
    for rel, text in files.items():
        path = layer / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        record.append(f"{rel},sha256=x,1")
    record += [f"{info.name}/METADATA,,", f"{info.name}/RECORD,,", "../../bin/tool,,"]
    (info / "RECORD").write_text("\n".join(record) + "\n")


#: What the Strands layer's strands-agents copy requires (its METADATA).
STRANDS_REQUIRES = ["boto3<2.0.0,>=1.26.0", "mcp<2.0.0,>=1.11.0", 'boto3-stubs; extra == "all"']


def _layer_zip(path: Path, dists: dict[str, str], requires=None) -> str:
    with zipfile.ZipFile(path, "w") as archive:
        for name, version in dists.items():
            meta = [f"Name: {name}", f"Version: {version}"]
            meta += [f"Requires-Dist: {r}" for r in (requires or {}).get(name, [])]
            archive.writestr(
                f"python/{name.replace('-', '_')}-{version}.dist-info/METADATA",
                "\n".join(meta) + "\n\n",
            )
            archive.writestr(f"python/{name.replace('-', '_')}/__init__.py", "")
    return path.as_uri()


def _server(server_id: str, package: str, package_type: str = "pypi") -> dict:
    return {
        "ServerId": {"S": server_id},
        "PackageType": {"S": package_type},
        "NpmPackage": {"S": package},
    }


@pytest.fixture
def build(steps: dict, tmp_path: Path):
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            pytest.fail("jq is not installed; CI must install it to run the buildspec step")
        pytest.skip("jq is not installed")
    # The step's requirement check uses the packaging module pip vendors, as the
    # build's python3.12 has it.
    try:
        import pip._vendor.packaging.requirements  # noqa: F401
    except ImportError:
        if os.environ.get("CI"):
            pytest.fail("pip is not installed in the test interpreter; the step's check needs it")
        pytest.skip("pip is not installed in the test interpreter")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(f"#!{sys.executable}\n{STUB}")
    (bin_dir / "aws").chmod(0o755)
    # The build runs python3.12; this interpreter (with pip) stands in for it.
    (bin_dir / "python3.12").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (bin_dir / "python3.12").chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    layer = tmp_path / "layer" / "python"
    layer.mkdir(parents=True)
    boto3_zip = _layer_zip(tmp_path / "boto3.zip", {"boto3": "1.45.1", "botocore": "1.45.1"})
    strands_zip = _layer_zip(
        tmp_path / "strands.zip",
        {
            "strands-agents": "1.70.0",
            "boto3": "1.45.8",
            "botocore": "1.45.8",
            "s3transfer": "0.19.0",
        },
        {"strands-agents": STRANDS_REQUIRES},
    )

    def run(step: str, servers: list[dict], action: str = "", env_extra=None, **flags):
        (work / "servers.json").write_text(json.dumps({"Items": servers}))
        state = {
            "configuration": {
                "Layers": [{"Arn": a} for a in (BOTO3_LAYER, STRANDS_LAYER, MCP_LAYER)]
            },
            "locations": {BOTO3_LAYER: boto3_zip, STRANDS_LAYER: strands_zip},
            **flags,
        }
        (tmp_path / "state.json").write_text(json.dumps(state))
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(tmp_path),
            "FUNCTION_NAME": FUNCTION,
            "AWS_ACCOUNT_ID": "123456789012",
            "MCP_SERVERS_TABLE": "servers",
            "LAYER_EXCLUDED_PACKAGES": EXCLUDED,
            "ACTION": action,
            "SERVER_ID": "s-1" if action else "",
            **(env_extra or {}),
        }
        env = {k: v for k, v in env.items() if v is not None}
        result = subprocess.run(
            ["bash", "-c", steps[step].replace("/tmp/", f"{work}/")],
            cwd=layer,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        calls_path = tmp_path / "calls.json"
        calls = json.loads(calls_path.read_text()) if calls_path.exists() else []
        if calls_path.exists():
            calls_path.unlink()
        out = work / "build-warnings.json"
        return result, calls, (json.loads(out.read_text()) if out.exists() else None)

    run.layer = layer
    return run


def _install_typical(layer: Path) -> None:
    """What installing a server whose requirements pull in Strands and boto3 leaves."""
    _dist(layer, "boto3", "1.46.0", {"boto3/__init__.py": "", "boto3/session.py": ""})
    _dist(layer, "botocore", "1.46.0", {"botocore/__init__.py": ""}, ["jmespath"])
    _dist(layer, "s3transfer", "0.20.0", {"s3transfer/__init__.py": ""})
    _dist(layer, "strands-agents", "1.71.0", {"strands/__init__.py": "", "strands/agent.py": ""})
    _dist(layer, "jmespath", "1.0.1", {"jmespath/__init__.py": ""})
    # A stale bytecode file pip did not record.
    (layer / "boto3" / "__pycache__").mkdir()
    (layer / "boto3" / "__pycache__" / "old.cpython-312.pyc").write_text("")


def test_the_packages_the_meeting_assistant_pins_are_left_out(build):
    layer = build.layer
    _install_typical(layer)
    _dist(
        layer,
        "example-mcp-server",
        "1.0.0",
        {"example_mcp_server/__init__.py": ""},
        ["boto3>=1.40"],
    )
    result, _, out = build("exclude", [_server("s-1", "example-mcp-server")])
    assert result.returncode == 0, result.stdout + result.stderr
    names = sorted(p.name for p in layer.iterdir())
    assert names == [
        "example_mcp_server",
        "example_mcp_server-1.0.0.dist-info",
        "jmespath",
        "jmespath-1.0.1.dist-info",
    ]
    assert sorted(out["removed"]) == [
        "boto3 1.46.0",
        "botocore 1.46.0",
        "s3transfer 0.20.0",
        "strands-agents 1.71.0",
    ]


def test_a_directory_another_distribution_shares_is_kept(build):
    layer = build.layer
    _dist(layer, "strands-agents", "1.71.0", {"strands/__init__.py": "", "strands/agent.py": ""})
    _dist(layer, "strands-extra", "0.1.0", {"strands/extra.py": ""})
    result, _, _ = build("exclude", [])
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(p.name for p in (layer / "strands").iterdir()) == ["extra.py"]


def test_a_server_whose_requirements_are_met_gets_no_warning(build):
    _install_typical(build.layer)
    _dist(
        build.layer,
        "ok-server",
        "1.0.0",
        {"ok_server/__init__.py": ""},
        ["boto3>=1.40,<2", "strands-agents>=1.0"],
    )
    result, _, out = build("exclude", [_server("s-1", "ok-server==1.0.0")])
    assert result.returncode == 0, result.stdout + result.stderr
    assert out["warnings"] == {}
    assert "WARNING" not in result.stdout


def test_an_unmet_requirement_through_a_dependency_is_reported_for_its_server(build):
    layer = build.layer
    _install_typical(layer)
    _dist(layer, "needs-new-boto", "2.0.0", {"needs_new_boto/__init__.py": ""}, ["helper-lib"])
    _dist(
        layer,
        "helper-lib",
        "1.0.0",
        {"helper_lib/__init__.py": ""},
        ["boto3>=1.46.0", "strands-agents>=1.71"],
    )
    _dist(layer, "other-server", "1.0.0", {"other_server/__init__.py": ""}, ["botocore"])
    servers = [
        _server("s-1", "needs-new-boto"),
        _server("s-2", "other-server"),
        _server("s-3", "", "streamable-http"),
    ]
    result, _, out = build("exclude", servers)
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(out["warnings"]) == {"s-1"}
    message = out["warnings"]["s-1"]
    # The later layer's copy is the one the function imports: boto3 1.45.8.
    assert (
        "helper-lib requires boto3>=1.46.0; the meeting assistant provides boto3 1.45.8" in message
    )
    assert (
        "helper-lib requires strands-agents>=1.71; the meeting assistant provides strands-agents 1.70.0"
        in message
    )
    assert "WARNING: MCP server needs-new-boto:" in result.stdout


def test_requirements_of_extras_not_asked_for_are_not_checked(build):
    layer = build.layer
    _dist(
        layer,
        "extras-server",
        "1.0.0",
        {"extras_server/__init__.py": ""},
        ['boto3>=9.0; extra == "aws"', 'pyyaml; python_version < "3"'],
    )
    _dist(layer, "uses-extra", "1.0.0", {"uses_extra/__init__.py": ""}, ["extras-server[aws]"])
    result, _, out = build(
        "exclude", [_server("s-1", "extras-server"), _server("s-2", "uses-extra")]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(out["warnings"]) == {"s-2"}
    assert "extras-server requires boto3>=9.0" in out["warnings"]["s-2"]


def test_when_the_function_s_layers_cannot_be_read_the_packages_are_still_left_out(build):
    _install_typical(build.layer)
    _dist(build.layer, "srv", "1.0.0", {"srv/__init__.py": ""}, ["boto3>=99"])
    result, _, out = build("exclude", [_server("s-1", "srv")], fail_read=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (build.layer / "boto3").exists()
    # Not checked, so the warnings recorded earlier are kept (see the record step).
    assert out["warnings"] is None
    assert "were not checked" in result.stdout


def test_a_failure_to_leave_them_out_fails_an_install_and_marks_it_failed(build):
    _install_typical(build.layer)
    # Without the list the step's script fails before it removes anything.
    result, calls, _ = build(
        "exclude",
        [_server("s-1", "srv")],
        action="INSTALL_MCP_SERVER",
        env_extra={"LAYER_EXCLUDED_PACKAGES": None},
    )
    assert result.returncode != 0
    assert len(calls) == 1 and calls[0]["values"][":status"] == {"S": "FAILED"}


def test_a_stack_run_build_that_cannot_leave_them_out_continues(build):
    """No ACTION: the build a stack create or update runs logs the error and goes on,
    as for its other steps, so it cannot fail the stack operation."""
    _install_typical(build.layer)
    result, calls, _ = build(
        "exclude", [_server("s-1", "srv")], env_extra={"LAYER_EXCLUDED_PACKAGES": None}
    )
    assert result.returncode == 0
    assert "ERROR: the packages the meeting assistant's own layers provide" in result.stdout
    assert calls == []


def test_the_record_step_sets_and_clears_each_packaged_server_s_warning(build):
    servers = [_server("s-1", "a"), _server("s-2", "b"), _server("s-3", "", "streamable-http")]
    work = build.layer.parents[1] / "work"
    work.mkdir(exist_ok=True)
    (work / "build-warnings.json").write_text(
        json.dumps({"removed": [], "warnings": {"s-1": 'needs "x" & y'}})
    )
    result, calls, _ = build("record", servers)
    assert result.returncode == 0, result.stdout + result.stderr
    by_server = {c["key"]["ServerId"]["S"]: c for c in calls}
    assert set(by_server) == {"s-1", "s-2"}
    assert by_server["s-1"]["expression"] == "SET BuildWarning = :warning"
    assert by_server["s-1"]["values"] == {":warning": {"S": 'needs "x" & y'}}
    assert by_server["s-2"]["expression"] == "REMOVE BuildWarning"
    # A server uninstalled meanwhile is not written back as a new item.
    assert {c["condition"] for c in calls} == {"attribute_exists(ServerId)"}
    assert all(c["key"]["AccountId"]["S"] == "123456789012" for c in calls)


def test_the_record_step_keeps_earlier_warnings_when_the_check_did_not_run(build):
    work = build.layer.parents[1] / "work"
    work.mkdir(exist_ok=True)
    (work / "build-warnings.json").write_text(json.dumps({"removed": [], "warnings": None}))
    result, calls, _ = build("record", [_server("s-1", "a")])
    assert result.returncode == 0
    assert calls == []


# --- the template --------------------------------------------------------------


def test_the_excluded_packages_are_the_ones_the_meeting_assistant_s_layers_pin():
    env = {
        v["Name"]: v["Value"]
        for v in flattened()["Resources"]["MCPLayerBuildProject"]["Properties"]["Environment"][
            "EnvironmentVariables"
        ]
    }
    excluded = set(env["LAYER_EXCLUDED_PACKAGES"].split())
    assert excluded == set(EXCLUDED.split())
    pinned = set()
    for layer in ("strands_layer", "boto3_layer"):
        for line in (MEETING_ASSIST / layer / "requirements.txt").read_text().splitlines():
            line = line.split("#")[0].strip()
            if line:
                pinned.add(re.split(r"[\[=<>~!; ]", line, maxsplit=1)[0].lower())
    # botocore and s3transfer are boto3's own requirements, installed with it.
    # gql and tavily-python are kept for a server that needs its own version of
    # them (the build installs neither itself); a package added to either layer
    # must be added to one of the two lists.
    kept_for_servers = {"gql", "tavily-python"}
    assert pinned - excluded == kept_for_servers, pinned - excluded
    assert excluded - pinned == {"botocore", "s3transfer"}


def test_the_build_installs_no_base_packages_over_the_meeting_assistant_s_layers():
    """Everything the meeting assistant imports is in its own layers, so the build
    installs only the servers' packages; the next package a layer pins cannot be
    overridden by a base install the build adds without this failing."""
    installs = [c for c in _commands() if "pip install" in c]
    assert len(installs) == 1, installs
    assert '"$package"' in installs[0]
    assert "-r requirements.txt" not in installs[0]


def test_a_module_an_installed_package_puts_in_the_layer_is_not_imported_by_the_step(build):
    _install_typical(build.layer)
    (build.layer / "json.py").write_text("raise SystemExit('the layer copy was imported')\n")
    result, _, out = build("exclude", [])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "the layer copy was imported" not in result.stdout + result.stderr
    assert len(out["removed"]) == 4


def test_a_package_the_pinned_strands_needs_another_version_of_is_reported(build):
    """The meeting assistant's Strands imports this layer's mcp; a version its own
    requirements exclude is reported on the servers that use it."""
    layer = build.layer
    _dist(layer, "mcp", "2.1.0", {"mcp/__init__.py": ""})
    _dist(layer, "uses-mcp", "1.0.0", {"uses_mcp/__init__.py": ""}, ["mcp>=2"])
    _dist(layer, "no-mcp", "1.0.0", {"no_mcp/__init__.py": ""})
    result, _, out = build("exclude", [_server("s-1", "uses-mcp"), _server("s-2", "no-mcp")])
    assert result.returncode == 0, result.stdout + result.stderr
    text = "the meeting assistant's strands-agents 1.70.0 requires mcp<2.0.0,>=1.11.0; the MCP layer has mcp 2.1.0"
    assert set(out["warnings"]) == {"s-1"}
    assert text in out["warnings"]["s-1"]
    assert f"WARNING: {text}" in result.stdout


def test_a_conflict_no_server_reaches_is_reported_on_every_server(build):
    layer = build.layer
    _dist(layer, "mcp", "2.1.0", {"mcp/__init__.py": ""})
    _dist(layer, "a", "1.0.0", {"a/__init__.py": ""})
    _dist(layer, "b", "1.0.0", {"b/__init__.py": ""})
    result, _, out = build("exclude", [_server("s-1", "a"), _server("s-2", "b")])
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(out["warnings"]) == {"s-1", "s-2"}


def test_a_version_that_cannot_be_parsed_does_not_stop_the_check(build):
    layer = build.layer
    _dist(layer, "mcp", "not.a-version!", {"mcp/__init__.py": ""})
    _dist(layer, "srv", "1.0.0", {"srv/__init__.py": ""}, ["boto3>=9"])
    result, _, out = build("exclude", [_server("s-1", "srv")])
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "srv requires boto3>=9; the meeting assistant provides boto3 1.45.8"
        in out["warnings"]["s-1"]
    )
    assert "mcp" not in out["warnings"]["s-1"]


def test_the_buildspec_fits_codebuild_s_limit():
    """CodeBuild refuses a project whose buildspec is longer than 25600 characters,
    which fails the stack update; the steps' descriptions are YAML comments outside it."""
    spec = flattened()["Resources"]["MCPLayerBuildProject"]["Properties"]["Source"]["BuildSpec"]
    assert len(spec) <= 24000, len(spec)


def test_every_build_command_is_a_string():
    """CodeBuild refuses a command YAML reads as a mapping (an unquoted ": " in a
    one-line command), and the build then fails before it starts."""
    spec = yaml.safe_load(
        flattened()["Resources"]["MCPLayerBuildProject"]["Properties"]["Source"]["BuildSpec"]
    )
    for phase in spec["phases"].values():
        for command in phase["commands"]:
            assert isinstance(command, str), command
