# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Template surgery for the GovCloud transform.

The operations here are generic: they know nothing about LMA's templates, only
about CloudFormation's. :mod:`.rules` says which resources, parameters and
conditions each LMA template loses or gains; this module removes, rewrites and
checks them. Its pieces are adapted from the IDP accelerator's
``GovCloudTemplateTransformer`` (``idp_sdk/_core/template_transform.py``):
reference pruning, the record of every dropped IAM statement, and the
validation that fails a transform leaving a reference to something it removed
or a policy with no statements.

Two things differ from IDP's. LMA's removals span a dozen nested templates and
several feature switches, so instead of naming the ``Fn::If`` conditions to
collapse one by one, conditions whose value is known in GovCloud are evaluated
(:meth:`TemplateEdit.apply_static_conditions`): a condition on the Region, on
the partition, or on a parameter the transform pins to one value. And the
reference check is structural and complete: every ``Ref``, ``Fn::GetAtt``,
``Fn::Sub`` variable, ``DependsOn``, ``Condition`` and ``Fn::FindInMap`` must
name something the template still declares, whether or not the transform
removed it.

Every change is recorded in :attr:`TemplateEdit.report`, which the publish
prints and the tests read.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

PSEUDO_PREFIX = "AWS::"
#: The partition a GovCloud template is deployed in.
GOVCLOUD_PARTITION = "aws-us-gov"
#: Every GovCloud (US) Region's name starts with this.
GOVCLOUD_REGION_PREFIX = "us-gov-"

_SUB_VARIABLE = re.compile(r"\$\{([^}!][^}]*)\}")

TRUE_CONDITION = {"Fn::Equals": ["true", "true"]}
FALSE_CONDITION = {"Fn::Equals": ["true", "false"]}


class TransformError(ValueError):
    """The transform could not produce a template, or produced one that fails a check."""


@dataclass
class PolicyStatementRemoval:
    """Statements dropped from, or narrowed in, one policy document.

    ``resource`` names the template resource, and for a role's inline policy
    ``<Role>.<PolicyName>``. A statement dropped by mistake does not fail at
    deploy time: it shows up later as an access-denied error. So every one is
    recorded and printed, as IDP's transform does.
    """

    resource: str
    reason: str
    removed: int
    narrowed: int = 0


@dataclass
class EditReport:
    """What one template's transform changed."""

    template: str
    removed_resources: Dict[str, str] = field(default_factory=dict)
    added_resources: Dict[str, str] = field(default_factory=dict)
    removed_outputs: List[str] = field(default_factory=list)
    added_outputs: List[str] = field(default_factory=list)
    removed_parameters: List[str] = field(default_factory=list)
    added_parameters: List[str] = field(default_factory=list)
    changed_parameters: Dict[str, str] = field(default_factory=dict)
    removed_conditions: List[str] = field(default_factory=list)
    removed_rules: List[str] = field(default_factory=list)
    policy_removals: List[PolicyStatementRemoval] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def summary_lines(self) -> List[str]:
        lines = [f"{self.template}:"]

        def add(label: str, items: Iterable[str]) -> None:
            items = list(items)
            if items:
                lines.append(f"  {label} ({len(items)}): {', '.join(items)}")

        add(
            "removed resources",
            [
                f"{name} ({rtype})"
                for name, rtype in sorted(self.removed_resources.items())
            ],
        )
        add(
            "added resources",
            [
                f"{name} ({rtype})"
                for name, rtype in sorted(self.added_resources.items())
            ],
        )
        add("removed parameters", sorted(self.removed_parameters))
        add("added parameters", sorted(self.added_parameters))
        add(
            "changed parameters",
            [
                f"{name}: {change}"
                for name, change in sorted(self.changed_parameters.items())
            ],
        )
        add("removed outputs", sorted(self.removed_outputs))
        add("added outputs", sorted(self.added_outputs))
        add("removed conditions", sorted(self.removed_conditions))
        add("removed rules", sorted(self.removed_rules))
        add(
            "IAM statements dropped or narrowed",
            [
                f"{r.resource} (-{r.removed}"
                + (f", {r.narrowed} narrowed" if r.narrowed else "")
                + f": {r.reason})"
                for r in self.policy_removals
            ],
        )
        for note in self.notes:
            lines.append(f"  note: {note}")
        return lines


# ──────────────────────────────────────────────────────────────
# Reading references
# ──────────────────────────────────────────────────────────────


def sub_parts(value: Any) -> Tuple[Optional[str], Dict[str, Any]]:
    """The string and the variable map of an ``Fn::Sub`` value."""
    if isinstance(value, str):
        return value, {}
    if isinstance(value, list) and value and isinstance(value[0], str):
        variables = value[1] if len(value) > 1 and isinstance(value[1], dict) else {}
        return value[0], variables
    return None, {}


def sub_variables(text: str) -> List[str]:
    """The ``${...}`` variables of a ``Fn::Sub`` string (``${!x}`` is a literal)."""
    return _SUB_VARIABLE.findall(text)


def getatt_parts(value: Any) -> Tuple[str, str]:
    if isinstance(value, str):
        name, _, attribute = value.partition(".")
        return name, attribute
    if isinstance(value, list) and value:
        attribute = value[1] if len(value) > 1 else ""
        return str(value[0]), attribute if isinstance(attribute, str) else ""
    return "", ""


@dataclass
class References:
    """The logical names a node refers to, by kind."""

    names: Set[str] = field(default_factory=set)  # resources and parameters
    getatts: Set[Tuple[str, str]] = field(default_factory=set)
    conditions: Set[str] = field(default_factory=set)
    mappings: Set[str] = field(default_factory=set)


def collect_references(node: Any, refs: Optional[References] = None) -> References:
    """Every ``Ref``, ``GetAtt``, ``Sub`` variable, condition and mapping in ``node``."""
    refs = refs if refs is not None else References()
    if isinstance(node, dict):
        if len(node) == 1:
            key, value = next(iter(node.items()))
            if key == "Ref" and isinstance(value, str):
                if not value.startswith(PSEUDO_PREFIX):
                    refs.names.add(value)
                return refs
            if key == "Fn::GetAtt":
                name, attribute = getatt_parts(value)
                if name:
                    refs.names.add(name)
                    refs.getatts.add((name, attribute))
                if (
                    isinstance(value, list)
                    and len(value) > 1
                    and not isinstance(value[1], str)
                ):
                    collect_references(value[1], refs)
                return refs
            if key == "Fn::Sub":
                text, variables = sub_parts(value)
                if text is None:
                    collect_references(value, refs)
                    return refs
                for variable in sub_variables(text):
                    base, _, attribute = variable.partition(".")
                    if base.startswith(PSEUDO_PREFIX) or base in variables:
                        continue
                    refs.names.add(base)
                    if attribute:
                        refs.getatts.add((base, attribute))
                for item in variables.values():
                    collect_references(item, refs)
                return refs
            if key == "Fn::If" and isinstance(value, list) and value:
                if isinstance(value[0], str):
                    refs.conditions.add(value[0])
                for item in value[1:]:
                    collect_references(item, refs)
                return refs
            if key == "Condition" and isinstance(value, str):
                refs.conditions.add(value)
                return refs
            if key == "Fn::FindInMap" and isinstance(value, list) and value:
                if isinstance(value[0], str):
                    refs.mappings.add(value[0])
                for item in value[1:]:
                    collect_references(item, refs)
                return refs
        for value in node.values():
            collect_references(value, refs)
    elif isinstance(node, list):
        for item in node:
            collect_references(item, refs)
    return refs


def references_any(node: Any, names: Set[str]) -> bool:
    """True if ``node`` refers to one of ``names`` (Ref, GetAtt or a Sub variable)."""
    if not names:
        return False
    return bool(collect_references(node).names & names)


def walk_replace(node: Any, replace: Callable[[Any], Tuple[bool, Any]]) -> Any:
    """``node`` with every subtree for which ``replace`` answers ``(True, new)`` replaced.

    ``replace`` is asked about a node before its children; a replaced node is
    walked again, so a replacement may itself contain replaceable nodes.
    """
    hit, new = replace(node)
    if hit:
        return walk_replace(new, replace)
    if isinstance(node, dict):
        return {key: walk_replace(value, replace) for key, value in node.items()}
    if isinstance(node, list):
        return [walk_replace(item, replace) for item in node]
    return node


# ──────────────────────────────────────────────────────────────
# Static conditions
# ──────────────────────────────────────────────────────────────


class _Unknown(Exception):
    pass


def _static_value(node: Any, template: Dict[str, Any], pinned: Dict[str, str]) -> Any:
    """The value ``node`` takes in every GovCloud deployment, or raise :class:`_Unknown`.

    Known values: literals; ``AWS::Partition``; a parameter pinned to one value
    (by the transform, or by a single ``AllowedValues`` entry); and
    ``AWS::Region`` compared with a literal that is not a GovCloud Region (it is
    never equal), which :func:`_static_equals` handles.
    """
    if isinstance(node, (str, int, float, bool)):
        return str(node).lower() if isinstance(node, bool) else str(node)
    if isinstance(node, dict) and len(node) == 1:
        key, value = next(iter(node.items()))
        if key == "Ref" and isinstance(value, str):
            if value == "AWS::Partition":
                return GOVCLOUD_PARTITION
            if value in pinned:
                return pinned[value]
            parameter = (template.get("Parameters") or {}).get(value)
            if isinstance(parameter, dict):
                allowed = parameter.get("AllowedValues")
                if isinstance(allowed, list) and len(allowed) == 1:
                    return str(allowed[0])
        if key == "Fn::Join" and isinstance(value, list) and len(value) == 2:
            delimiter, items = value
            if isinstance(items, list):
                return str(delimiter).join(
                    _static_value(item, template, pinned) for item in items
                )
    raise _Unknown


def _is_region_ref(node: Any) -> bool:
    return isinstance(node, dict) and node == {"Ref": "AWS::Region"}


def _static_equals(args: Any, template, pinned) -> Optional[bool]:
    if not isinstance(args, list) or len(args) != 2:
        return None
    left, right = args
    for region_side, other in ((left, right), (right, left)):
        if _is_region_ref(region_side) and isinstance(other, str):
            if not other.startswith(GOVCLOUD_REGION_PREFIX):
                return False
            return None
    try:
        return _static_value(left, template, pinned) == _static_value(
            right, template, pinned
        )
    except _Unknown:
        pass
    # A parameter compared with a literal none of its allowed values equals.
    for param_side, other in ((left, right), (right, left)):
        if (
            isinstance(param_side, dict)
            and set(param_side) == {"Ref"}
            and isinstance(other, (str, int, float))
            and param_side["Ref"] not in pinned
        ):
            parameter = (template.get("Parameters") or {}).get(param_side["Ref"])
            allowed = (
                parameter.get("AllowedValues") if isinstance(parameter, dict) else None
            )
            if (
                isinstance(allowed, list)
                and allowed
                and str(other) not in [str(a) for a in allowed]
            ):
                return False
    return None


def evaluate_condition(
    node: Any, template: Dict[str, Any], pinned: Dict[str, str], known: Dict[str, bool]
) -> Optional[bool]:
    """True or False when ``node`` has one value in every GovCloud deployment, else None."""
    if not isinstance(node, dict) or len(node) != 1:
        return None
    key, value = next(iter(node.items()))
    if key == "Condition" and isinstance(value, str):
        return known.get(value)
    if key == "Fn::Equals":
        return _static_equals(value, template, pinned)
    if key == "Fn::Not" and isinstance(value, list) and len(value) == 1:
        inner = evaluate_condition(value[0], template, pinned, known)
        return None if inner is None else not inner
    if key in ("Fn::And", "Fn::Or") and isinstance(value, list):
        results = [evaluate_condition(item, template, pinned, known) for item in value]
        if key == "Fn::And":
            if any(r is False for r in results):
                return False
            if all(r is True for r in results):
                return True
            return None
        if any(r is True for r in results):
            return True
        if all(r is False for r in results):
            return False
        return None
    return None


# ──────────────────────────────────────────────────────────────
# The edit
# ──────────────────────────────────────────────────────────────


class TemplateEdit:
    """One template being transformed, with the record of what changed."""

    def __init__(self, name: str, template: Dict[str, Any]):
        self.name = name
        self.template = template
        self.report = EditReport(template=name)
        #: Parameters whose value the transform fixes (see :meth:`pin_parameter`).
        self.pinned: Dict[str, str] = {}
        #: Every logical id the transform removed, for the error messages.
        self.removed_ids: Set[str] = set()

    # ---- sections ----

    def section(self, key: str) -> Dict[str, Any]:
        value = self.template.get(key)
        if not isinstance(value, dict):
            value = {}
            self.template[key] = value
        return value

    @property
    def resources(self) -> Dict[str, Any]:
        return self.section("Resources")

    @property
    def parameters(self) -> Dict[str, Any]:
        return self.section("Parameters")

    @property
    def conditions(self) -> Dict[str, Any]:
        return self.section("Conditions")

    @property
    def outputs(self) -> Dict[str, Any]:
        return self.section("Outputs")

    def tidy_empty_sections(self) -> None:
        for key in ("Conditions", "Outputs", "Rules", "Mappings", "Parameters"):
            if key in self.template and not self.template[key]:
                del self.template[key]

    # ---- parameters ----

    def pin_parameter(self, name: str, value: str, reason: str) -> None:
        """Fix a parameter to one value: its ``AllowedValues`` become ``[value]``.

        The parameter stays declared, so a parent stack that passes it still
        deploys; a value other than ``value`` is refused by CloudFormation.
        """
        parameter = self.parameters.get(name)
        if not isinstance(parameter, dict):
            raise TransformError(f"{self.name}: no parameter {name} to pin")
        parameter["AllowedValues"] = [value]
        parameter["Default"] = value
        self.pinned[name] = value
        self.report.changed_parameters[name] = f"pinned to {value!r} ({reason})"

    def restrict_parameter(
        self,
        name: str,
        *,
        drop: Iterable[str],
        default: Optional[str] = None,
        reason: str,
    ) -> None:
        """Remove values from a parameter's ``AllowedValues`` (and move its default)."""
        parameter = self.parameters.get(name)
        if not isinstance(parameter, dict):
            raise TransformError(f"{self.name}: no parameter {name} to restrict")
        dropped = set(drop)
        allowed = [v for v in parameter.get("AllowedValues") or [] if v not in dropped]
        if not allowed:
            raise TransformError(
                f"{self.name}: restricting {name} leaves no allowed value"
            )
        parameter["AllowedValues"] = allowed
        if default is not None:
            parameter["Default"] = default
        if parameter.get("Default") not in allowed:
            raise TransformError(
                f"{self.name}: {name}'s default {parameter.get('Default')!r} is not allowed"
            )
        if len(allowed) == 1:
            self.pinned[name] = allowed[0]
        self.report.changed_parameters[name] = (
            f"no longer allows {', '.join(sorted(dropped))}; default {parameter.get('Default')!r}"
            f" ({reason})"
        )

    def set_parameter_default(self, name: str, value: Any, reason: str) -> None:
        parameter = self.parameters.get(name)
        if not isinstance(parameter, dict):
            raise TransformError(f"{self.name}: no parameter {name} to change")
        allowed = parameter.get("AllowedValues")
        if isinstance(allowed, list) and value not in allowed:
            allowed.insert(0, value)
        parameter["Default"] = value
        self.report.changed_parameters[name] = f"default {value!r} ({reason})"

    def add_parameter(
        self,
        name: str,
        body: Dict[str, Any],
        group: Optional[str] = None,
        label: Optional[str] = None,
    ) -> None:
        if name in self.parameters:
            raise TransformError(f"{self.name}: parameter {name} already exists")
        self.parameters[name] = body
        self.report.added_parameters.append(name)
        interface = (self.template.get("Metadata") or {}).get(
            "AWS::CloudFormation::Interface"
        )
        if group and isinstance(interface, dict):
            groups = interface.setdefault("ParameterGroups", [])
            for entry in groups:
                if (entry.get("Label") or {}).get("default") == group:
                    entry.setdefault("Parameters", []).append(name)
                    break
            else:
                groups.append({"Label": {"default": group}, "Parameters": [name]})
            if label:
                interface.setdefault("ParameterLabels", {})[name] = {"default": label}

    def remove_parameters(self, names: Iterable[str], reason: str) -> None:
        """Remove parameters, their console labels, and the Rules that read them.

        A remaining reference to a removed parameter fails :meth:`validate`.
        """
        names = [n for n in names if n in self.parameters]
        if not names:
            return
        for name in names:
            del self.parameters[name]
            self.report.removed_parameters.append(name)
        self._tidy_interface(set(names))
        rules = self.template.get("Rules") or {}
        for rule_name in list(rules):
            if references_any(rules[rule_name], set(names)):
                del rules[rule_name]
                self.report.removed_rules.append(rule_name)
        logger.debug("%s: removed parameters %s (%s)", self.name, names, reason)

    def remove_unused_parameters(self, candidates: Iterable[str], reason: str) -> None:
        """Remove those of ``candidates`` that nothing but the console metadata reads."""
        probe = {
            k: v
            for k, v in self.template.items()
            if k not in ("Parameters", "Metadata")
        }
        used = collect_references(probe).names
        self.remove_parameters([c for c in candidates if c not in used], reason)

    def _tidy_interface(self, removed: Set[str]) -> None:
        interface = (self.template.get("Metadata") or {}).get(
            "AWS::CloudFormation::Interface"
        )
        if not isinstance(interface, dict):
            return
        groups = interface.get("ParameterGroups") or []
        for group in groups:
            group["Parameters"] = [
                p for p in group.get("Parameters") or [] if p not in removed
            ]
        interface["ParameterGroups"] = [g for g in groups if g.get("Parameters")]
        labels = interface.get("ParameterLabels") or {}
        for name in removed:
            labels.pop(name, None)

    # ---- resources ----

    def add_resources(self, resources: Dict[str, Any]) -> None:
        for name, body in resources.items():
            if name in self.resources:
                raise TransformError(f"{self.name}: resource {name} already exists")
            self.resources[name] = body
            self.report.added_resources[name] = body.get("Type", "?")

    def add_outputs(self, outputs: Dict[str, Any]) -> None:
        for name, body in outputs.items():
            if name in self.outputs:
                raise TransformError(f"{self.name}: output {name} already exists")
            self.outputs[name] = body
            self.report.added_outputs.append(name)

    def remove_outputs(self, names: Iterable[str]) -> None:
        for name in names:
            if name in self.outputs:
                del self.outputs[name]
                self.report.removed_outputs.append(name)

    def remove_resources(
        self, names: Iterable[str], reason: str, *, required: bool = True
    ) -> None:
        """Remove resources, and prune what only served them.

        Pruned with them: Lambda permissions on a removed function, IAM and
        bucket policy statements naming a removed resource (recorded), policies
        those leave empty, ``DependsOn`` entries and outputs. Anything else that
        still names a removed resource fails :meth:`validate`; the rules remove
        it explicitly instead.
        """
        names = list(dict.fromkeys(names))
        missing = [n for n in names if n not in self.resources]
        if missing and required:
            raise TransformError(
                f"{self.name}: cannot remove {', '.join(missing)}: no such resource. The "
                "template changed and the GovCloud rules (lma_sdk/_core/govcloud/rules.py) "
                "need the same change."
            )
        removed = set()
        for name in names:
            if name in self.resources:
                rtype = self.resources[name].get("Type", "?")
                del self.resources[name]
                self.report.removed_resources[name] = rtype
                removed.add(name)
        self.removed_ids |= removed
        self._prune_references_to(removed, reason)

    def remove_resources_of_type(
        self, prefixes: Tuple[str, ...], reason: str
    ) -> List[str]:
        names = [
            name
            for name, body in self.resources.items()
            if isinstance(body, dict) and str(body.get("Type", "")).startswith(prefixes)
        ]
        self.remove_resources(names, reason)
        return names

    def _prune_references_to(self, removed: Set[str], reason: str) -> None:
        if not removed:
            return
        targets = set(removed)
        resources = self.resources
        while True:
            dropped = set()
            for name in list(resources):
                body = resources[name]
                if not isinstance(body, dict):
                    continue
                props = body.get("Properties") or {}
                if body.get("Type") == "AWS::Lambda::Permission" and references_any(
                    props.get("FunctionName"), targets
                ):
                    dropped.add(name)
                    continue
                if body.get("Type") in (
                    "AWS::IAM::Policy",
                    "AWS::IAM::ManagedPolicy",
                    "AWS::S3::BucketPolicy",
                ):
                    document = props.get("PolicyDocument")
                    if isinstance(document, dict) and not self._prune_statements(
                        document, targets, name, reason
                    ):
                        dropped.add(name)
                        continue
                policies = props.get("Policies")
                if isinstance(policies, list):
                    kept = []
                    changed = False
                    for policy in policies:
                        pruned = self._prune_policy_item(policy, targets, name, reason)
                        if pruned is None:
                            changed = True
                        else:
                            kept.append(pruned)
                    if changed:
                        if kept:
                            props["Policies"] = kept
                        else:
                            props.pop("Policies", None)
            for name in dropped:
                self.report.removed_resources[name] = resources[name].get("Type", "?")
                del resources[name]
            if not dropped:
                break
            targets |= dropped
            self.removed_ids |= dropped
        for body in resources.values():
            if not isinstance(body, dict) or "DependsOn" not in body:
                continue
            deps = body["DependsOn"]
            if isinstance(deps, str):
                deps = [deps]
            kept_deps = [d for d in deps if d not in targets]
            if kept_deps:
                body["DependsOn"] = kept_deps if len(kept_deps) > 1 else kept_deps[0]
            else:
                del body["DependsOn"]
        for output in [
            n for n, body in self.outputs.items() if references_any(body, targets)
        ]:
            self.remove_outputs([output])

    def _prune_policy_item(
        self, policy: Any, targets: Set[str], name: str, reason: str
    ) -> Any:
        """A role's inline policy with the statements naming ``targets`` pruned.

        None when nothing is left of it. A policy chosen by ``Fn::If`` is pruned
        in each branch; an emptied branch becomes ``AWS::NoValue``.
        """
        if isinstance(policy, dict) and set(policy) == {"Fn::If"}:
            value = policy["Fn::If"]
            if isinstance(value, list) and len(value) == 3:
                branches = []
                for branch in value[1:]:
                    pruned = self._prune_policy_item(branch, targets, name, reason)
                    branches.append(
                        {"Ref": "AWS::NoValue"} if pruned is None else pruned
                    )
                if all(b == {"Ref": "AWS::NoValue"} for b in branches):
                    return None
                return {"Fn::If": [value[0], *branches]}
            return policy
        document = policy.get("PolicyDocument") if isinstance(policy, dict) else None
        if not isinstance(document, dict):
            return policy
        policy_name = policy.get("PolicyName")
        label = (
            f"{name}.{policy_name if isinstance(policy_name, str) else '<computed>'}"
        )
        return (
            policy if self._prune_statements(document, targets, label, reason) else None
        )

    def _prune_statements(
        self, document: Dict[str, Any], removed: Set[str], label: str, reason: str
    ) -> bool:
        """Drop statements naming a removed resource; True if any statement remains.

        A statement whose ``Resource`` list names a removed resource in some of
        its entries keeps the others (counted as narrowed); one that names a
        removed resource anywhere else (its only resource, a condition, a
        principal) is dropped. Both are recorded.
        """
        statements = document.get("Statement")
        if isinstance(statements, dict):
            statements = [statements]
        if not isinstance(statements, list):
            return True
        kept: List[Any] = []
        narrowed = 0
        for statement in statements:
            if not isinstance(statement, dict) or not references_any(
                statement, removed
            ):
                kept.append(statement)
                continue
            if statement.get("Effect") == "Deny":
                # Dropping a Deny widens what the policy allows; a rule must decide.
                raise TransformError(
                    f"{self.name}: {label} has a Deny statement naming a removed resource "
                    f"({', '.join(sorted(collect_references(statement).names & removed))}); the "
                    "GovCloud rules (lma_sdk/_core/govcloud/rules.py) must handle it explicitly"
                )
            resource = statement.get("Resource")
            rest = {k: v for k, v in statement.items() if k != "Resource"}
            if isinstance(resource, list) and not references_any(rest, removed):
                surviving = [r for r in resource if not references_any(r, removed)]
                if surviving:
                    narrowed += 1
                    kept.append({**statement, "Resource": surviving})
            # Otherwise the whole statement goes.
        removed_count = len(statements) - len(kept)
        if removed_count or narrowed:
            document["Statement"] = kept
            self.record_policy_removal(label, reason, removed_count, narrowed)
        return bool(kept)

    def record_policy_removal(
        self, label: str, reason: str, removed: int, narrowed: int = 0
    ) -> None:
        if removed <= 0 and narrowed <= 0:
            return
        self.report.policy_removals.append(
            PolicyStatementRemoval(label, reason, removed, narrowed)
        )
        logger.info(
            "%s: policy %s: removed %d statement(s)%s (%s)",
            self.name,
            label,
            removed,
            f", narrowed {narrowed}" if narrowed else "",
            reason,
        )

    def drop_statements(
        self, predicate: Callable[[Dict[str, Any]], bool], reason: str
    ) -> None:
        """Drop every policy statement in the template for which ``predicate`` is true."""
        for name, body in list(self.resources.items()):
            if not isinstance(body, dict):
                continue
            props = body.get("Properties") or {}
            documents: List[Tuple[str, Dict[str, Any]]] = []
            if isinstance(props.get("PolicyDocument"), dict):
                documents.append((name, props["PolicyDocument"]))
            for policy in props.get("Policies") or []:
                if isinstance(policy, dict) and isinstance(
                    policy.get("PolicyDocument"), dict
                ):
                    policy_name = policy.get("PolicyName")
                    documents.append(
                        (
                            f"{name}.{policy_name if isinstance(policy_name, str) else '<computed>'}",
                            policy["PolicyDocument"],
                        )
                    )
            for label, document in documents:
                statements = document.get("Statement")
                if isinstance(statements, dict):
                    statements = [statements]
                if not isinstance(statements, list):
                    continue
                kept = [
                    s for s in statements if not (isinstance(s, dict) and predicate(s))
                ]
                if len(kept) != len(statements):
                    document["Statement"] = kept
                    self.record_policy_removal(
                        label, reason, len(statements) - len(kept)
                    )
            # A policy left empty is dropped: IAM refuses Statement: [].
            if isinstance(props.get("Policies"), list):
                props["Policies"] = [
                    p
                    for p in props["Policies"]
                    if not (
                        isinstance(p, dict)
                        and isinstance(p.get("PolicyDocument"), dict)
                        and p["PolicyDocument"].get("Statement") == []
                    )
                ]
                if not props["Policies"]:
                    del props["Policies"]
            if (
                body.get("Type") in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy")
                and isinstance(props.get("PolicyDocument"), dict)
                and props["PolicyDocument"].get("Statement") == []
            ):
                self.remove_resources([name], f"emptied by: {reason}")

    # ---- conditions ----

    def apply_static_conditions(self) -> None:
        """Evaluate the conditions that have one value in GovCloud, and apply them.

        A resource or output under a condition that is always false is removed;
        an ``Fn::If`` on a known condition becomes the branch it selects; a
        condition another condition reads is replaced there by a constant; and a
        known condition nothing reads any more is removed. Repeated until
        nothing changes, because each step can make another condition known.
        """
        while True:
            known: Dict[str, bool] = {}
            for _ in range(len(self.conditions) + 1):
                before = dict(known)
                for name, body in self.conditions.items():
                    if name not in known:
                        value = evaluate_condition(
                            body, self.template, self.pinned, known
                        )
                        if value is not None:
                            known[name] = value
                if known == before:
                    break
            if not known:
                return

            def collapse(node: Any) -> Tuple[bool, Any]:
                if isinstance(node, dict) and len(node) == 1 and "Fn::If" in node:
                    value = node["Fn::If"]
                    if (
                        isinstance(value, list)
                        and len(value) == 3
                        and value[0] in known
                    ):
                        return True, value[1] if known[value[0]] else value[2]
                if isinstance(node, dict) and len(node) == 1 and "Condition" in node:
                    name = node["Condition"]
                    if isinstance(name, str) and name in known:
                        return True, copy.deepcopy(
                            TRUE_CONDITION if known[name] else FALSE_CONDITION
                        )
                return False, None

            for key in list(self.template):
                if key in ("Resources", "Outputs", "Conditions", "Rules"):
                    self.template[key] = walk_replace(self.template[key], collapse)
            self._drop_no_value_list_items()
            false_ = {n for n, v in known.items() if not v}
            for section in ("Resources", "Outputs"):
                entries = self.template.get(section) or {}
                for name in [
                    n
                    for n, body in entries.items()
                    if isinstance(body, dict) and body.get("Condition") in false_
                ]:
                    if name not in entries:
                        continue  # pruned with a resource removed before it
                    if section == "Resources":
                        self.remove_resources(
                            [name],
                            f"condition {entries[name]['Condition']} is false in GovCloud",
                        )
                    else:
                        self.remove_outputs([name])
                for body in entries.values():
                    if isinstance(body, dict) and body.get("Condition") in known:
                        del body["Condition"]

            for name in known:
                if name in self.conditions:
                    del self.conditions[name]
                    self.report.removed_conditions.append(name)
            # Removing resources can make more parameters unused, but cannot make
            # a condition known; collapsing a condition can make another known.

    def _drop_no_value_list_items(self) -> None:
        """An ``Fn::If`` collapsed to ``AWS::NoValue`` inside a list leaves the entry out."""

        no_value = {"Ref": "AWS::NoValue"}

        def strip(node: Any) -> Any:
            if isinstance(node, dict):
                if set(node) == {"Fn::If"} and isinstance(node["Fn::If"], list):
                    # An If's branches may be AWS::NoValue; only their insides are tidied.
                    return {"Fn::If": [strip(item) for item in node["Fn::If"]]}
                return {k: strip(v) for k, v in node.items() if v != no_value}
            if isinstance(node, list):
                return [strip(item) for item in node if item != no_value]
            return node

        for key in ("Resources", "Outputs"):
            if key in self.template:
                self.template[key] = strip(self.template[key])

    def remove_unused_conditions(self) -> None:
        while True:
            used = collect_references(
                {k: v for k, v in self.template.items() if k != "Conditions"}
            ).conditions
            for body in list(self.resources.values()) + list(self.outputs.values()):
                if isinstance(body, dict) and isinstance(body.get("Condition"), str):
                    used.add(body["Condition"])
            used |= collect_references(self.conditions).conditions
            unused = [name for name in self.conditions if name not in used]
            if not unused:
                return
            for name in unused:
                del self.conditions[name]
                self.report.removed_conditions.append(name)

    # ---- rewriting values ----

    def replace_getatt(self, name: str, attribute: str, value: Any) -> int:
        """Replace ``Fn::GetAtt [name, attribute]``, in Sub strings too, with ``value``.

        In a ``Fn::Sub`` string the reference becomes a variable of the Sub's own
        map, bound to ``value``.
        """
        count = [0]
        variable = f"Gov{re.sub(r'[^A-Za-z0-9]', '', name + attribute)}"

        def replace(node: Any) -> Tuple[bool, Any]:
            if not (isinstance(node, dict) and len(node) == 1):
                return False, None
            key, inner = next(iter(node.items()))
            if key == "Fn::GetAtt" and getatt_parts(inner) == (name, attribute):
                count[0] += 1
                return True, copy.deepcopy(value)
            if key == "Fn::Sub":
                text, variables = sub_parts(inner)
                token = "${" + name + "." + attribute + "}"
                if text is not None and token in text:
                    count[0] += 1
                    new_vars = dict(variables)
                    new_vars[variable] = copy.deepcopy(value)
                    return True, {
                        "Fn::Sub": [
                            text.replace(token, "${" + variable + "}"),
                            new_vars,
                        ]
                    }
            return False, None

        for key in ("Resources", "Outputs", "Conditions"):
            if key in self.template:
                self.template[key] = walk_replace(self.template[key], replace)
        return count[0]

    def replace_ref(self, name: str, value: Any) -> int:
        """Replace ``Ref name``, in Sub strings too, with ``value``."""
        count = [0]
        variable = f"Gov{re.sub(r'[^A-Za-z0-9]', '', name)}Ref"

        def replace(node: Any) -> Tuple[bool, Any]:
            if not (isinstance(node, dict) and len(node) == 1):
                return False, None
            key, inner = next(iter(node.items()))
            if key == "Ref" and inner == name:
                count[0] += 1
                return True, copy.deepcopy(value)
            if key == "Fn::Sub":
                text, variables = sub_parts(inner)
                token = "${" + name + "}"
                if text is not None and token in text and name not in variables:
                    count[0] += 1
                    new_vars = dict(variables)
                    new_vars[variable] = copy.deepcopy(value)
                    return True, {
                        "Fn::Sub": [
                            text.replace(token, "${" + variable + "}"),
                            new_vars,
                        ]
                    }
            return False, None

        for key in ("Resources", "Outputs", "Conditions"):
            if key in self.template:
                self.template[key] = walk_replace(self.template[key], replace)
        return count[0]

    def rewrite_strings(self, pattern: str, replacement: str, reason: str) -> int:
        """Apply a regular-expression substitution to every string value in the template."""
        regex = re.compile(pattern)
        count = [0]

        def rewrite(node: Any) -> Any:
            if isinstance(node, str):
                new, n = regex.subn(replacement, node)
                count[0] += n
                return new
            if isinstance(node, dict):
                return {k: rewrite(v) for k, v in node.items()}
            if isinstance(node, list):
                return [rewrite(item) for item in node]
            return node

        for key in ("Resources", "Outputs", "Parameters", "Mappings"):
            if key in self.template:
                self.template[key] = rewrite(self.template[key])
        if count[0]:
            self.report.notes.append(f"rewrote {count[0]} value(s): {reason}")
        return count[0]

    def resource(self, name: str) -> Dict[str, Any]:
        body = self.resources.get(name)
        if not isinstance(body, dict):
            raise TransformError(
                f"{self.name}: no resource {name}. The template changed and the GovCloud "
                "rules (lma_sdk/_core/govcloud/rules.py) need the same change."
            )
        return body

    def properties(self, name: str) -> Dict[str, Any]:
        return self.resource(name).setdefault("Properties", {})

    def append_description(self, text: str) -> None:
        description = str(self.template.get("Description") or "").rstrip()
        if text not in description:
            self.template["Description"] = f"{description} {text}".strip()

    # ---- validation ----

    def validate(
        self, denied_types: Iterable[str], denied_prefixes: Tuple[str, ...]
    ) -> List[str]:
        """The problems with the transformed template; empty when there are none.

        * a resource of a type GovCloud does not offer (the deny-list holds the
          ones cfn-lint has no schema for, such as the Lambda MicroVM types);
        * a reference to anything the template does not declare;
        * a policy document with an empty ``Statement`` list, which IAM refuses.
        """
        issues: List[str] = []
        denied = set(denied_types)
        for name, body in self.resources.items():
            rtype = str(body.get("Type", "")) if isinstance(body, dict) else ""
            if rtype in denied or rtype.startswith(denied_prefixes):
                issues.append(
                    f"resource {name} has type {rtype}, which GovCloud does not offer"
                )
        issues.extend(self.dangling_references())
        for name, body in self.resources.items():
            props = (body or {}).get("Properties") or {}
            documents = [props.get("PolicyDocument")] + [
                p.get("PolicyDocument")
                for p in props.get("Policies") or []
                if isinstance(p, dict)
            ]
            for document in documents:
                if isinstance(document, dict) and document.get("Statement") == []:
                    issues.append(
                        f"resource {name} has a policy with an empty Statement list"
                    )
        return issues

    def _sam_generated(self, name: str) -> bool:
        """True if ``name`` is a resource the SAM transform generates (``<Function>Role``).

        cfn-lint, which runs the SAM transform, checks those references in the
        lint gate; here a name is accepted when it extends a serverless resource's.
        """
        if "AWS::Serverless" not in str(self.template.get("Transform", "")):
            return False
        return any(
            name.startswith(owner)
            and name != owner
            and str((body or {}).get("Type", "")).startswith("AWS::Serverless::")
            for owner, body in self.resources.items()
        )

    def dangling_references(self) -> List[str]:
        declared = set(self.resources) | set(self.parameters)
        conditions = set(self.conditions)
        mappings = set(self.template.get("Mappings") or {})
        issues: List[str] = []

        def note(where: str, refs: References) -> None:
            for name in sorted(refs.names - declared):
                if self._sam_generated(name):
                    continue
                issues.append(
                    f"{where} refers to {name}, which the template does not declare"
                    + (
                        " (removed by the transform)"
                        if name in self.removed_ids
                        else ""
                    )
                )
            for name in sorted(refs.conditions - conditions):
                issues.append(
                    f"{where} uses condition {name}, which the template does not declare"
                )
            for name in sorted(refs.mappings - mappings):
                issues.append(
                    f"{where} reads mapping {name}, which the template does not declare"
                )

        for section in ("Resources", "Outputs"):
            for name, body in (self.template.get(section) or {}).items():
                if not isinstance(body, dict):
                    continue
                note(f"{section[:-1].lower()} {name}", collect_references(body))
                condition = body.get("Condition")
                if isinstance(condition, str) and condition not in conditions:
                    issues.append(
                        f"{section[:-1].lower()} {name} has condition {condition}, "
                        "which the template does not declare"
                    )
                deps = body.get("DependsOn")
                for dep in [deps] if isinstance(deps, str) else deps or []:
                    if dep not in self.resources:
                        issues.append(
                            f"resource {name} depends on {dep}, which the template does not declare"
                        )
        for name, body in self.conditions.items():
            refs = collect_references(body)
            note(f"condition {name}", refs)
        for name, body in (self.template.get("Rules") or {}).items():
            note(f"rule {name}", collect_references(body))
        return issues
