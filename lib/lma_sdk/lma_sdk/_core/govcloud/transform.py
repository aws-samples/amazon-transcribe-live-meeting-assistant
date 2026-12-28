# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Transform LMA's whole stack tree for AWS GovCloud (US).

:func:`transform_tree` starts at ``lma-main.yaml``, transforms it, and follows
each nested stack the transformed template still declares to its template,
which a *loader* supplies: :func:`source_loader` reads the repository's source
templates (CI), and the publish reads the packaged copies it uploaded. Each
template is transformed once, by its kind's rule (:mod:`.rules`) and then the
common changes, and checked on its own (:meth:`.engine.TemplateEdit.validate`).

The tree is then checked as a whole, because a nested stack's parameters and
outputs are a contract CloudFormation only enforces at deploy time: every
parameter a parent passes must be declared by the child, every child parameter
without a default must be passed, and every ``Outputs.X`` a parent reads must
be an output of the child.

Any problem raises :class:`.engine.TransformError` naming the template; nothing
is written for a tree that fails.
"""

from __future__ import annotations

import copy
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from lma_sdk._core.govcloud import cfn_yaml, rules
from lma_sdk._core.govcloud.engine import (
    TemplateEdit,
    TransformError,
    collect_references,
    getatt_parts,
    sub_parts,
    sub_variables,
)

logger = logging.getLogger(__name__)

#: ``loader(kind, parent_location, stack_resource)`` -> ``(location, template)``.
#: ``parent_location`` and ``stack_resource`` are ``None`` for the root and the
#: standalone templates.
Loader = Callable[
    [str, Optional[str], Optional[Dict[str, Any]]], Tuple[str, Dict[str, Any]]
]


@dataclass
class Node:
    kind: str
    location: str
    original: Dict[str, Any]
    edit: TemplateEdit

    @property
    def template(self) -> Dict[str, Any]:
        return self.edit.template


@dataclass
class TreeResult:
    """The transformed templates, by location, and which stack resource holds which."""

    nodes: Dict[str, Node] = field(default_factory=dict)
    #: ``(parent location, logical id)`` -> child location.
    edges: Dict[Tuple[str, str], str] = field(default_factory=dict)
    root: str = ""

    def summary_lines(self) -> List[str]:
        lines: List[str] = []
        for node in self.nodes.values():
            lines.extend(node.edit.report.summary_lines())
        removals = [
            r for n in self.nodes.values() for r in n.edit.report.policy_removals
        ]
        lines.append(
            f"IAM statements dropped: {sum(r.removed for r in removals)}, narrowed: "
            f"{sum(r.narrowed for r in removals)}, in {len(removals)} policy document(s)"
        )
        return lines


def transform_template(
    kind: str,
    template: Dict[str, Any],
    options: rules.TransformOptions,
    name: Optional[str] = None,
) -> TemplateEdit:
    """One template, transformed and checked on its own."""
    rule = rules.RULES.get(kind)
    if rule is None:
        raise TransformError(f"no GovCloud rule for template kind {kind!r}")
    edit = TemplateEdit(name or kind, copy.deepcopy(template))
    rule(edit, options)
    rules.common(edit, options)
    issues = edit.validate(rules.DENIED_TYPES, rules.DENIED_PREFIXES)
    if issues:
        raise TransformError(
            f"the GovCloud transform of {edit.name} left {len(issues)} problem(s):\n"
            + "\n".join(f"  - {issue}" for issue in issues)
        )
    return edit


def transform_tree(
    loader: Loader,
    options: Optional[rules.TransformOptions] = None,
    standalone: Tuple[str, ...] = (),
) -> TreeResult:
    """Transform the tree under ``lma-main.yaml`` (and any standalone templates)."""
    options = options or rules.TransformOptions()
    result = TreeResult()
    pending: List[
        Tuple[str, Optional[str], Optional[str], Optional[Dict[str, Any]]]
    ] = [("main", None, None, None)] + [(kind, None, None, None) for kind in standalone]
    while pending:
        kind, parent, logical_id, resource = pending.pop(0)
        location, template = loader(kind, parent, resource)
        if parent is not None and logical_id is not None:
            result.edges[(parent, logical_id)] = location
        if location in result.nodes:
            continue
        logger.info("GovCloud transform: %s (%s)", location, kind)
        edit = transform_template(kind, template, options, name=location)
        node = Node(kind, location, template, edit)
        result.nodes[location] = node
        if not result.root:
            result.root = location
        if kind in standalone:
            # A template published on its own: its nested stacks are not part of
            # LMA's deployment (lma-bedrockagent-stack's knowledge base, for one,
            # passes parameters the current knowledge base template no longer has).
            continue
        for child_id, body in edit.resources.items():
            if (
                not isinstance(body, dict)
                or body.get("Type") != "AWS::CloudFormation::Stack"
            ):
                continue
            child_kind = rules.CHILD_KINDS.get((kind, child_id))
            if child_kind is None:
                raise TransformError(
                    f"{location}: nested stack {child_id} is not in the GovCloud rules' "
                    "CHILD_KINDS (lma_sdk/_core/govcloud/rules.py)"
                )
            if child_kind in rules.EXCLUDED_KINDS:
                raise TransformError(
                    f"{location}: nested stack {child_id} ({child_kind}) should have been removed"
                )
            pending.append((child_kind, location, child_id, body))
    issues = check_tree(result)
    if issues:
        raise TransformError(
            f"the GovCloud templates disagree with each other in {len(issues)} place(s):\n"
            + "\n".join(f"  - {issue}" for issue in issues)
        )
    return result


def _outputs_read(node: Any, stack: str) -> List[str]:
    """The ``Outputs.X`` of nested stack ``stack`` that ``node`` reads."""
    found: List[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            if len(value) == 1:
                key, inner = next(iter(value.items()))
                if key == "Fn::GetAtt":
                    name, attribute = getatt_parts(inner)
                    if name == stack and attribute.startswith("Outputs."):
                        found.append(attribute[len("Outputs.") :])
                elif key == "Fn::Sub":
                    text, _ = sub_parts(inner)
                    for variable in sub_variables(text or ""):
                        name, _, attribute = variable.partition(".")
                        if name == stack and attribute.startswith("Outputs."):
                            found.append(attribute[len("Outputs.") :])
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(node)
    return found


def check_tree(result: TreeResult) -> List[str]:
    issues: List[str] = []
    for (parent, logical_id), child in result.edges.items():
        parent_template = result.nodes[parent].template
        child_template = result.nodes[child].template
        resource = (parent_template.get("Resources") or {}).get(logical_id) or {}
        passed = set(
            ((resource.get("Properties") or {}).get("Parameters") or {}).keys()
        )
        declared = child_template.get("Parameters") or {}
        for name in sorted(passed - set(declared)):
            issues.append(
                f"{parent} passes {logical_id} the parameter {name}, which {child} does not declare"
            )
        for name, body in declared.items():
            if isinstance(body, dict) and "Default" not in body and name not in passed:
                issues.append(
                    f"{parent} does not pass {logical_id} its required parameter {name}"
                )
        outputs = set(child_template.get("Outputs") or {})
        for name in sorted(set(_outputs_read(parent_template, logical_id)) - outputs):
            issues.append(
                f"{parent} reads {logical_id}.Outputs.{name}, which {child} does not output"
            )
    return issues


# ──────────────────────────────────────────────────────────────
# The source tree (CI)
# ──────────────────────────────────────────────────────────────


def source_loader(project_dir: str) -> Loader:
    """Read each kind's source template from a checkout."""

    def load(kind: str, parent: Optional[str], resource: Optional[Dict[str, Any]]):
        relative = rules.SOURCE_PATHS[kind]
        return relative, cfn_yaml.load(os.path.join(project_dir, relative))

    return load


def transform_sources(
    project_dir: str, output_dir: str, options: Optional[rules.TransformOptions] = None
) -> TreeResult:
    """Transform the checkout's templates and write each beside its source path.

    ``output_dir/<source path>`` receives each transformed template, so the lint
    gate's messages name the template they are about.
    """
    result = transform_tree(
        source_loader(project_dir), options, standalone=rules.STANDALONE_KINDS
    )
    for location, node in result.nodes.items():
        path = os.path.join(output_dir, location)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cfn_yaml.dump(node.template, path)
    return result


def referenced_names(template: Dict[str, Any]) -> set:
    """Every resource and parameter name a template refers to (for tests)."""
    return collect_references(template).names
