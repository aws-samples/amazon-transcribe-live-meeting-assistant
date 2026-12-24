# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Each API Gateway deployment is replaced whenever what it captured changes (no AWS).

An API Gateway deployment is a snapshot: the stage serves the methods, routes,
integrations, authorizers and gateway responses as they were when the
deployment was created, and a later change to any of them reaches the stage
only through a new deployment. CloudFormation creates a new
``AWS::ApiGateway::Deployment`` (or ``AWS::ApiGatewayV2::Deployment``) only for
a new logical id, so a change that keeps the id leaves the stage serving the
old snapshot. That includes a change to a function the snapshot invokes: a
function replaced under a new name (a new ``FunctionName``, or a move to a
container image) leaves the stage calling the old one, which no longer exists.

So every deployment's logical id ends with a hash of what it captures:

* every resource of its API whose type the snapshot holds, whole, as written
  (its properties, and its condition, dependencies and metadata too, so an
  edit to a suppression reason also asks for a rename, which costs nothing);
* for every function those properties name (``!GetAtt <Function>.Arn``, or
  ``${<Function>.Arn}`` in a ``!Sub``), its type, ``PackageType`` and
  ``FunctionName``, which are what replace it;
* the deployment's own condition.

A change to any of these fails this test with the logical id to rename the
deployment to (and the stage's ``DeploymentId`` with it). Renaming creates the
new deployment on the next stack update and deletes the old one.

Run via `make test-ai-stack` or pytest directly.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from ai_stack_templates import all_template_paths, load

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The resource types each kind of deployment captures, and the property that
#: names their API.
SNAPSHOTS = {
    "AWS::ApiGateway::Deployment": (
        "RestApiId",
        {
            "AWS::ApiGateway::Method",
            "AWS::ApiGateway::Resource",
            "AWS::ApiGateway::Authorizer",
            "AWS::ApiGateway::GatewayResponse",
            "AWS::ApiGateway::RequestValidator",
            "AWS::ApiGateway::Model",
        },
    ),
    "AWS::ApiGatewayV2::Deployment": (
        "ApiId",
        {
            "AWS::ApiGatewayV2::Route",
            "AWS::ApiGatewayV2::RouteResponse",
            "AWS::ApiGatewayV2::Integration",
            "AWS::ApiGatewayV2::IntegrationResponse",
            "AWS::ApiGatewayV2::Authorizer",
            "AWS::ApiGatewayV2::Model",
        },
    ),
}
FUNCTION_TYPES = ("AWS::Serverless::Function", "AWS::Lambda::Function")
HASH_LENGTH = 8


def _templates() -> list[Path]:
    paths = [*all_template_paths(), REPO_ROOT / "lma-main.yaml"]
    return [p for p in paths if "Deployment" in p.read_text(encoding="utf-8")]


def _deployments() -> list:
    found = []
    for path in _templates():
        resources = load(path).get("Resources") or {}
        for name, resource in resources.items():
            if resource.get("Type") in SNAPSHOTS:
                found.append(pytest.param(path, name, id=f"{path.name}:{name}"))
    return found


def _named_functions(node, resources: dict) -> set:
    """Functions of this template that ``node`` names by ARN."""
    names: set = set()
    if isinstance(node, dict):
        if set(node) == {"Fn::GetAtt"}:
            target = node["Fn::GetAtt"]
            target = target.split(".", 1) if isinstance(target, str) else target
            names.add(target[0])
        for value in node.values():
            names |= _named_functions(value, resources)
    elif isinstance(node, list):
        for value in node:
            names |= _named_functions(value, resources)
    elif isinstance(node, str):
        names |= set(re.findall(r"\$\{([A-Za-z0-9]+)\.Arn\}", node))
    return {n for n in names if (resources.get(n) or {}).get("Type") in FUNCTION_TYPES}


def snapshot_hash(resources: dict, deployment: str) -> str:
    """The hash a deployment's logical id must end with."""
    kind = resources[deployment]["Type"]
    api_property, captured = SNAPSHOTS[kind]
    api = (resources[deployment].get("Properties") or {}).get(api_property)
    members = {
        name: resource
        for name, resource in sorted(resources.items())
        if resource.get("Type") in captured
        and (resource.get("Properties") or {}).get(api_property) == api
    }
    # What replaces a function today: a move to a container image, or a new
    # name. A property whose change makes CloudFormation replace a function in
    # some other way belongs here too.
    functions = {}
    for name in sorted(_named_functions(members, resources)):
        properties = resources[name].get("Properties") or {}
        functions[name] = {
            "Type": resources[name]["Type"],
            "PackageType": properties.get("PackageType", "Zip"),
            "FunctionName": properties.get("FunctionName"),
        }
    body = json.dumps(
        {
            "api": api,
            "condition": resources[deployment].get("Condition"),
            "members": members,
            "functions": functions,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:HASH_LENGTH]


def test_the_deployments_are_found() -> None:
    """Guards the test below against passing because it collected nothing."""
    assert any("MCPApiKeyDeployment" in p.values[1] for p in _deployments())


@pytest.mark.parametrize(("path", "name"), _deployments())
def test_a_deployment_is_renamed_when_what_it_captures_changes(path: Path, name: str) -> None:
    resources = load(path)["Resources"]
    digest = snapshot_hash(resources, name)
    prefix = re.sub(r"[0-9a-f]{%d}$" % HASH_LENGTH, "", name)
    assert name.endswith(digest), (
        f"{path.name}: what {name} captures has changed, so the stage would keep serving "
        f"the old snapshot. Rename it to {prefix}{digest} (and the stage's DeploymentId)."
    )
    stages = [
        resource
        for resource in resources.values()
        if resource.get("Type") in ("AWS::ApiGateway::Stage", "AWS::ApiGatewayV2::Stage")
        and name in json.dumps(resource.get("Properties", {}).get("DeploymentId"))
    ]
    assert stages, f"{name} is not the deployment of any stage"
