# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""No CloudFormation template in the repository deploys or grants AWS AppSync.

The LMA API is served by the REST API and the realtime WebSocket API
(lma-ai-api.yaml, lma-ai-realtime.yaml). This holds every template to that:
no ``AWS::AppSync::*`` resource, no role trusted by the AppSync service, no
``appsync:*`` IAM action, no output named for AppSync, and no custom resource
that only served AppSync. The deprecated AppSync parameters of lma-main.yaml
are still accepted (and ignored) for one release, so parameters are not
checked here.

The roles that deploy the stack keep ``appsync:*``: an in-place update from a
release that had AppSync deletes its AppSync API during cleanup with the
deploying role's permissions (``DEPLOYERS``).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]


class _Loader(yaml.SafeLoader):
    """Parses CloudFormation short-form intrinsics into plain data."""


def _intrinsic(loader: _Loader, suffix: str, node: yaml.Node):
    name = "Fn::" + suffix if suffix not in ("Ref", "Condition") else suffix
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _intrinsic)


def _templates() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "*.yaml", "*.yml"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    found = []
    for name in listed:
        path = REPO / name
        if "node_modules" in path.parts or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^Resources:\s*$", text, re.M) and (
            "AWSTemplateFormatVersion" in text or "Transform:" in text
        ):
            found.append(path)
    return sorted(found)


TEMPLATES = _templates()

#: Resources that deploy LMA, and may delete an earlier release's AppSync API.
DEPLOYERS = {
    (
        "iam-roles/cloudformation-management/LMA-Cloudformation-Service-Role.yaml",
        "CloudFormationServiceRole",
    ),
    ("scripts/ci/cfn/remote-runner.yml", "DeployPolicy"),
}


def _load(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}  # noqa: S506


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def _actions(node):
    """Every IAM action named anywhere under ``node``."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("Action", "NotAction"):
                for action in value if isinstance(value, list) else [value]:
                    if isinstance(action, str):
                        yield action
            else:
                yield from _actions(value)
    elif isinstance(node, list):
        for value in node:
            yield from _actions(value)


def test_the_templates_were_found() -> None:
    names = {path.relative_to(REPO).as_posix() for path in TEMPLATES}
    for expected in (
        "lma-main.yaml",
        "lma-ai-stack/deployment/lma-ai-stack.yaml",
        "lma-ai-stack/deployment/lma-ai-api.yaml",
        "lma-ai-stack/deployment/lma-ai-realtime.yaml",
        "lma-meetingassist-setup-stack/template.yaml",
        "lma-virtual-participant-stack/template.yaml",
    ):
        assert expected in names, expected


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.relative_to(REPO).as_posix())
def test_no_template_deploys_or_grants_appsync(path: Path) -> None:
    template = _load(path)
    resources = template.get("Resources") or {}
    problems = []
    for name, resource in resources.items():
        if not isinstance(resource, dict):
            continue
        kind = str(resource.get("Type") or "")
        if kind.startswith("AWS::AppSync::") or "AppSync" in kind or "EventApiDns" in kind:
            problems.append(f"{name}: resource type {kind}")
        for text in _strings(resource.get("Properties") or {}):
            if re.fullmatch(r"appsync\.(amazonaws\.com|\$\{AWS::URLSuffix\})", text):
                problems.append(f"{name}: trusts the AppSync service")
        deployer = (path.relative_to(REPO).as_posix(), name) in DEPLOYERS
        for action in _actions(resource):
            if action.lower().startswith("appsync:") and not deployer:
                problems.append(f"{name}: grants {action}")
    for name in template.get("Outputs") or {}:
        if "appsync" in name.lower() or name in ("GraphqlApiUrl", "GraphQLUrl"):
            problems.append(f"output {name}")
    assert not problems, problems


def test_the_deployers_are_still_declared() -> None:
    """Guards the exemption: each deploying resource it names still exists."""
    for template, name in DEPLOYERS:
        assert name in (_load(REPO / template).get("Resources") or {}), (template, name)
