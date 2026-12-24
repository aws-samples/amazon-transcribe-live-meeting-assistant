# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every CloudFront distribution is deleted before the S3 buckets it uses.

A distribution uses a bucket as an origin (`Origins[].DomainName`) and as its
log destination (`Logging.Bucket`). The buckets these stacks create are removed
on stack delete by custom resources that empty and delete them (the AI stack's
`RemoveWebAppBucketOnDelete`, the main stack's `S3BucketCleanupHandler`).
CloudFormation deletes a resource only after every resource that depends on it,
so each such custom resource must be among the distribution's dependencies
(`DependsOn`, `Ref`, `GetAtt` or `Sub`, followed transitively). Then its Delete
runs once the distribution is gone.

A bucket remover is found by what it can do, not by its name: a custom resource
that names the bucket (in its properties or its function's environment) and
whose function's role may delete the bucket or the objects in it. A custom
resource that only writes to the bucket, such as one that deploys the web UI,
is not one, and is free to depend on the distribution.

A distribution whose bucket arrives as a parameter (the logging bucket, which
`lma-main.yaml` owns) is checked in the main stack: the nested stack that
creates the distribution must depend on that bucket's remover there.

Checked statically, without AWS. Every template in the repository that declares
a distribution is checked; the AI stack's is read with its nested templates
inlined (`ai_stack_templates.flattened`).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

import pytest
import yaml
from ai_stack_templates import TEMPLATE as AI_TEMPLATE
from ai_stack_templates import flattened, load

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN = REPO_ROOT / "lma-main.yaml"

DISTRIBUTION = "AWS::CloudFront::Distribution"
BUCKET = "AWS::S3::Bucket"
FUNCTION_TYPES = {"AWS::Lambda::Function", "AWS::Serverless::Function"}
NESTED_STACK = "AWS::CloudFormation::Stack"

# Actions that let a function remove a bucket or what is in it.
REMOVING_ACTIONS = re.compile(r"^s3:(\*|Delete\w*)$")

SKIPPED_DIRS = {"node_modules", ".aws-sam", "build", "dist", ".venv", "venv", ".git", "out"}

# Distributions that must be found, so the check cannot pass by finding none.
KNOWN = {
    ("lma-ai-stack/deployment/lma-ai-stack.yaml", "WebAppCloudFrontDistribution"),
    (
        "lma-websocket-transcriber-stack/deployment/lma-websocket-transcriber.yaml",
        "WebSocketCloudFrontDistribution",
    ),
}


# ── template reading ────────────────────────────────────────────────────────


def _distribution_templates() -> Iterator[Path]:
    """CloudFormation templates (YAML with top-level Resources) that declare a distribution.

    Skipped directories are pruned during the walk. A file that names the type but
    does not parse, or is not a template, is skipped here; a template that the
    tests need is pinned by KNOWN, so skipping cannot hide it.
    """
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        for file in sorted(files):
            if not file.endswith((".yaml", ".yml")):
                continue
            path = Path(root) / file
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if DISTRIBUTION not in text:
                continue
            try:
                template = load(path)
            except yaml.YAMLError:
                continue
            if isinstance(template, dict) and isinstance(template.get("Resources"), dict):
                yield path


def _resources(path: Path) -> Dict[str, Any]:
    template = flattened() if path.resolve() == AI_TEMPLATE.resolve() else load(path)
    return template.get("Resources") or {}


def _parameters(path: Path) -> Set[str]:
    template = flattened() if path.resolve() == AI_TEMPLATE.resolve() else load(path)
    return set(template.get("Parameters") or {})


def _sub_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and isinstance(value[0], str):
        return value[0]
    return None


def _references(node: Any, names: Set[str]) -> Set[str]:
    """Names in `names` that `node` refers to through Ref, GetAtt or Sub."""
    found: Set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "Ref" and isinstance(value, str):
                found.add(value)
            elif key == "Fn::GetAtt":
                found.add(value[0] if isinstance(value, list) else str(value).split(".")[0])
            elif key == "Fn::Sub":
                text = _sub_text(value) or ""
                for var in re.findall(r"\$\{([^}!]+)\}", text):
                    found.add(var.split(".")[0])
                if isinstance(value, list) and len(value) > 1:
                    found |= _references(value[1], names)
            else:
                found |= _references(value, names)
    elif isinstance(node, list):
        for item in node:
            found |= _references(item, names)
    return found & names


def _depends_on(resource: Dict[str, Any]) -> List[str]:
    value = resource.get("DependsOn") or []
    return [value] if isinstance(value, str) else list(value)


def _graph(resources: Dict[str, Any]) -> Dict[str, Set[str]]:
    names = set(resources)
    return {
        name: set(_depends_on(r)) | _references(r.get("Properties") or {}, names)
        for name, r in resources.items()
    }


def _closure(start: str, graph: Dict[str, Set[str]]) -> Set[str]:
    seen: Set[str] = set()
    stack = [start]
    while stack:
        for nxt in graph.get(stack.pop(), ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


# ── what a distribution uses, and what removes it ───────────────────────────


def _used_buckets(distribution: Dict[str, Any], resources: Dict[str, Any], parameters: Set[str]):
    """The bucket resources, and the parameters, that the distribution's log
    destination and origin domain names name. A parameter counts as a bucket only
    where the main stack passes it one (see the second test)."""
    config = distribution["Properties"]["DistributionConfig"]
    # _origin_domains walks into an !If between two origin lists as well.
    used = [config.get("Logging") or {}, list(_origin_domains(config.get("Origins") or []))]
    buckets = {n for n in _references(used, set(resources)) if resources[n]["Type"] == BUCKET}
    return buckets, _references(used, parameters)


def _origin_domains(origins: Any) -> Iterator[Any]:
    if isinstance(origins, list):
        for origin in origins:
            if isinstance(origin, dict) and "DomainName" in origin:
                yield origin["DomainName"]
            else:
                yield from _origin_domains(origin)
    elif isinstance(origins, dict):
        for value in origins.values():
            yield from _origin_domains(value)


def _role_statements(role: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for policy in (role.get("Properties") or {}).get("Policies") or []:
        statements = (policy.get("PolicyDocument") or {}).get("Statement") or []
        yield from statements if isinstance(statements, list) else [statements]


def _single(node: Any, names: Set[str], what: str) -> Optional[str]:
    """The one resource `node` refers to, None for none; several is a test error."""
    found = _references(node, names)
    assert len(found) <= 1, f"{what} refers to several resources: {sorted(found)}"
    return next(iter(found), None)


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else [value]


def _removers(resources: Dict[str, Any], bucket: str) -> Set[str]:
    """Custom resources that act on `bucket` with a function whose role may delete
    the bucket or its objects."""
    names = set(resources)
    removers = set()
    for name, resource in resources.items():
        kind = resource.get("Type", "")
        if not (kind.startswith("Custom::") or kind == "AWS::CloudFormation::CustomResource"):
            continue
        token = (resource.get("Properties") or {}).get("ServiceToken")
        function = _single(token, names, f"{name}'s ServiceToken")
        if function is None or resources[function]["Type"] not in FUNCTION_TYPES:
            continue
        # The bucket the custom resource acts on: named in its own properties, or
        # in its function's environment. A function may be shared by removers
        # of several buckets, its role granting all of them.
        properties = {k: v for k, v in resource["Properties"].items() if k != "ServiceToken"}
        environment = resources[function]["Properties"].get("Environment")
        if bucket not in _references([properties, environment], names):
            continue
        role = _single(resources[function]["Properties"].get("Role"), names, f"{function}'s Role")
        if role is None:
            continue
        for statement in _role_statements(resources[role]):
            if statement.get("Effect") != "Allow":
                continue
            actions = _as_list(statement.get("Action") or [])
            if not any(REMOVING_ACTIONS.match(str(a)) for a in actions):
                continue
            if bucket in _references(statement.get("Resource"), names):
                removers.add(name)
    return removers


def _distributions() -> List[Tuple[str, str]]:
    found = []
    for path in _distribution_templates():
        rel = path.relative_to(REPO_ROOT).as_posix()
        for name, resource in _resources(path).items():
            if resource.get("Type") == DISTRIBUTION:
                found.append((rel, name))
    return found


DISTRIBUTIONS = _distributions()


def test_the_known_distributions_are_found():
    assert KNOWN <= set(DISTRIBUTIONS), f"found only {DISTRIBUTIONS}"


def test_the_web_app_bucket_remover_is_found():
    """The detection must see the remover this check exists for."""
    resources = _resources(AI_TEMPLATE)
    assert _removers(resources, "WebAppBucket") == {"RemoveWebAppBucketOnDelete"}


def test_the_main_stack_logging_bucket_remover_is_found():
    assert _removers(load(MAIN)["Resources"], "LoggingBucket") == {"S3BucketCleanupHandler"}


@pytest.mark.parametrize("template,distribution", DISTRIBUTIONS)
def test_bucket_removers_are_deleted_after_the_distribution(template, distribution):
    path = REPO_ROOT / template
    resources = _resources(path)
    buckets, _ = _used_buckets(resources[distribution], resources, _parameters(path))
    dependencies = _closure(distribution, _graph(resources))
    missing = {
        bucket: sorted(_removers(resources, bucket) - dependencies) for bucket in sorted(buckets)
    }
    missing = {bucket: names for bucket, names in missing.items() if names}
    assert not missing, (
        f"{distribution} uses these buckets, whose removers it does not depend on, so "
        f"CloudFormation could delete a bucket before the distribution: {missing}"
    )


def _main_stack_for(template: str) -> Optional[str]:
    """The lma-main.yaml nested stack resource whose template is built from `template`."""
    stack_dir = template.split("/")[0]
    for name, resource in load(MAIN)["Resources"].items():
        if resource.get("Type") != NESTED_STACK:
            continue
        url = str((resource.get("Properties") or {}).get("TemplateURL", ""))
        if f"/{stack_dir}/" in url:
            return name
    return None


@pytest.mark.parametrize("template,distribution", DISTRIBUTIONS)
def test_buckets_passed_in_are_removed_after_the_stack_that_has_the_distribution(
    template, distribution
):
    path = REPO_ROOT / template
    resources = _resources(path)
    _, params = _used_buckets(resources[distribution], resources, _parameters(path))
    if not params:
        return
    stack = _main_stack_for(template)
    if stack is None:
        # Not a stack lma-main.yaml creates (a test-only template): the bucket is
        # not one LMA removes.
        return
    main = load(MAIN)["Resources"]
    passed = main[stack]["Properties"].get("Parameters") or {}
    dependencies = _closure(stack, _graph(main))
    missing = {}
    for param in sorted(params):
        for bucket in _references(passed.get(param), set(main)):
            if main[bucket]["Type"] != BUCKET:
                continue
            absent = sorted(_removers(main, bucket) - dependencies)
            if absent:
                missing[f"{param}={bucket}"] = absent
    assert not missing, (
        f"{stack} creates {distribution}, which uses these buckets, but does not depend "
        f"on their removers in lma-main.yaml: {missing}"
    )


def test_the_logging_bucket_check_reaches_both_distributions():
    """Both known distributions log to the main stack's LoggingBucket."""
    for template, distribution in KNOWN:
        path = REPO_ROOT / template
        resources = _resources(path)
        _, params = _used_buckets(resources[distribution], resources, _parameters(path))
        assert "LoggingBucketName" in params, (template, distribution)
        assert _main_stack_for(template) is not None, template


def test_a_custom_resource_that_only_writes_the_web_ui_is_not_a_remover():
    """WebUIDeployment (where the web UI is copied in at deploy time) names the
    bucket and the distribution, and its role may only write objects: it must
    not count as a remover, or the check would ask for a dependency cycle."""
    resources = _resources(AI_TEMPLATE)
    if "WebUIDeployment" not in resources:
        pytest.skip("this template builds the web UI with CodeBuild instead")
    assert "WebUIDeployment" not in _removers(resources, "WebAppBucket")
    assert "WebAppCloudFrontDistribution" in _closure("WebUIDeployment", _graph(resources))
