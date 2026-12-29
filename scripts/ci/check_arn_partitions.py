#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Fail on ARNs and console links that name one AWS partition.

An ARN's second field is its partition: ``aws`` in the commercial Regions,
``aws-us-gov`` in AWS GovCloud (US) and ``aws-cn`` in China. A literal
``arn:aws:`` therefore names a resource that does not exist in the other
partitions, and the failure there usually reads as a permissions error rather than
a partition one. ``make check-arn-partitions`` runs this script; the ``Lint and
unit tests`` job runs it for every change to a template or to code (the
``arn_partitions`` step of ``scripts/ci/changed_areas.py``).

It checks three kinds of file:

* **CloudFormation templates**, found by content (any tracked YAML or JSON file that
  declares ``AWSTemplateFormatVersion``), and Step Functions definitions (any tracked
  ``*.asl.json``). Every string value that contains ``arn:aws:`` is a finding; build
  the ARN with ``!Sub "arn:${AWS::Partition}:..."`` instead, and widen an
  ``AllowedPattern`` to ``arn:aws[a-zA-Z-]*:``. YAML comments are not values, so they
  are never findings. A string containing the commercial console host
  (``console.aws.amazon.com``) is a finding too, outside a ``ConsoleDomain`` mapping:
  use ``!FindInMap [ConsoleDomain, !Ref "AWS::Partition", Domain]``. A template that
  trusts the Amazon Cognito identity pool principal
  (``cognito-identity.amazonaws.com``) must also list the AWS GovCloud (US)
  principals in the same resource, as ``lma-cognito-stack.yaml`` does, because
  that principal differs there.
* **Python**, read with the parser so that docstrings and ``#`` comments are not
  findings (they are documentation).
* **TypeScript and JavaScript**, line by line; ``//`` and block comments are not
  findings.

Test code is not checked: tests assert on literal ARNs by design. Neither are
``amazonaws.com`` service principals and hosts, which are the same in the
``aws-us-gov`` partition (``AWS::URLSuffix`` is ``amazonaws.com`` there).

A legitimate exception goes in :data:`ALLOWLIST`, with the reason it is correct.
``test_check_arn_partitions.py`` fails on an entry that no longer matches anything,
so an exception cannot outlive the line it was written for.

Usage:
    python3 scripts/ci/check_arn_partitions.py [--quiet]
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

NEEDLE = "arn:aws:"
CONSOLE_HOST = "console.aws.amazon.com"
COGNITO_PRINCIPAL = "cognito-identity.amazonaws.com"
#: The identity pool principals of the AWS GovCloud (US) Regions (us-gov-west-1,
#: us-gov-east-1), which a role trusting the commercial one must also trust.
COGNITO_GOVCLOUD_PRINCIPALS = frozenset(
    {"cognito-identity-us-gov.amazonaws.com", "cognito-identity.us-gov-east-1.amazonaws.com"}
)

#: Template keys whose string values are text for people, not values CloudFormation
#: resolves into a resource, so an example ARN in them is documentation.
PROSE_KEYS = frozenset({"Description", "ConstraintDescription"})

TEMPLATE_SUFFIXES = (".yaml", ".yml", ".json", ".template")
PYTHON_SUFFIXES = (".py",)
SCRIPT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")

#: Path fragments (matched against ``/<repo-relative path>``) that exclude a code
#: file: tests, fixtures, and build or dependency output.
EXCLUDE_FRAGMENTS = (
    "/test/",
    "/tests/",
    "/__tests__/",
    "/fixtures/",
    "/test-fixtures/",
    "/integ-tests/",
    "/node_modules/",
    "/dist/",
    "/build/",
    "/.aws-sam/",
    "/.venv/",
    "/site-packages/",
)
_TEST_NAME = re.compile(
    r"(^test_.*\.py$|.*_test\.py$|^conftest\.py$|.*\.(test|spec)\.[cm]?[jt]sx?$)"
)

#: Files this checker never reads, with the reason.
EXCLUDED_FILES = {
    # It names the patterns it searches for.
    "scripts/ci/check_arn_partitions.py": "the checker itself",
}


@dataclass(frozen=True)
class Allowed:
    """A finding that is correct as written: a file, a substring of its line, why."""

    path: str
    contains: str
    reason: str


#: Every legitimate exception. Keep each one narrow (one file, a distinctive part of
#: the line) and say why the literal is right where it stands.
ALLOWLIST: tuple[Allowed, ...] = (
    Allowed(
        "scripts/local/api_server.py",
        "assumed-role/lma-local-backend/local",
        "a made-up caller ARN (account 000000000000) that the local API server hands to "
        "the resolvers in process; nothing sends it to AWS",
    ),
    Allowed(
        "scripts/local/api_server.py",
        ":local/{REST_STAGE}/POST/op/{field}",
        "the local API server: the methodArn of a synthetic authorizer event for the in-process "
        "authorizer; it is never sent to AWS",
    ),
    Allowed(
        "scripts/local/api_server.py",
        ":local/{REALTIME_STAGE}/$connect",
        "the local API server: the methodArn of a synthetic $connect authorizer event, as above",
    ),
    Allowed(
        "scripts/local/local_invoker.py",
        ":000000000000:function:{function}",
        "the local API server: the invoked_function_arn of the local stand-in for the Lambda "
        "context object (account 000000000000); never sent to AWS",
    ),
    Allowed(
        "scripts/local/local_deployment.py",
        ":stream/{STREAM_NAME}",
        "the local deployment: the made-up ARN (account 000000000000) of the in-process stand-in "
        "for the call data stream, resolved into the local functions' environment; "
        "nothing sends it to AWS",
    ),
    Allowed(
        "scripts/local/local_deployment.py",
        "assumed-role/lma-local-backend/local",
        "the local deployment: the made-up caller ARN that the in-process sts:GetCallerIdentity "
        "stand-in returns; it matches the one api_server.py hands to the resolvers",
    ),
    Allowed(
        "scripts/local/local_mcp.py",
        ":000000000000:{API_ID}/{STAGE}/{method}{path}",
        "the local deployment: the methodArn of a synthetic REQUEST authorizer event for the "
        "in-process MCP authorizer; it is never sent to AWS",
    ),
    Allowed(
        "scripts/local/local_stream.py",
        ":stream/{stream_name}",
        "the local deployment: the eventSourceARN (account 000000000000) of the records the "
        "in-process stream stand-in delivers to local consumers; never sent to AWS",
    ),
    Allowed(
        "scripts/local/local_vp.py",
        "assumed-role/{BACKEND_ROLE}/{backend.caller}",
        "the local deployment: the backend caller ARN the local Virtual Participant presents to "
        "the local API server; it must equal the made-up one api_server.py uses",
    ),
    Allowed(
        "scripts/local/local_vp.py",
        ":stateMachine:{prefix}{STATE_MACHINE_SUFFIX}",
        "the local deployment: the made-up state machine ARN of the local Virtual Participant "
        "launcher, which runs containers in Docker; never sent to AWS",
    ),
    Allowed(
        "scripts/local/local_vp.py",
        ":cluster/{CLUSTER}",
        "the local deployment: the made-up ECS cluster ARN the local Virtual Participant "
        "launcher reports; never sent to AWS",
    ),
    Allowed(
        "scripts/local/local_vp.py",
        ":task/{CLUSTER}/{job.job_id}",
        "the local deployment: the made-up ECS task ARN the local Virtual Participant launcher "
        "reports for one of its Docker containers; never sent to AWS",
    ),
    Allowed(
        "scripts/local/local_vp.py",
        "{LOCAL_ACCOUNT}:execution:",
        "the local deployment: the made-up execution ARN the local launcher returns for a "
        "queued Virtual Participant; never sent to AWS",
    ),
    Allowed(
        "scripts/local/workers.py",
        ":function:{name}",
        "the local deployment: the made-up ARN (account 000000000000) that names a function the "
        "local invoker runs in process; never sent to AWS",
    ),
    Allowed(
        "scripts/local/workers.py",
        "assumed-role/lma-local-backend/local",
        "the local deployment: the made-up caller ARN that the in-process sts:GetCallerIdentity "
        "stand-in returns; nothing sends it to AWS",
    ),
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    text: str
    kind: str

    def render(self) -> str:
        return f"  {self.path}:{self.line}: [{self.kind}] {self.text}"


# --------------------------------------------------------------------------------
# File discovery
# --------------------------------------------------------------------------------


def tracked_files(root: Path = REPO_ROOT) -> list[str]:
    """Tracked and untracked-but-not-ignored files, repository-relative and sorted.

    ``git ls-files --others --exclude-standard`` includes a new file before it is
    added, and leaves out everything ``.gitignore`` names (build output,
    ``node_modules``, virtual environments).
    """
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return sorted({p for p in result.stdout.decode().split("\0") if p})


def is_excluded_code(path: str) -> bool:
    if path in EXCLUDED_FILES:
        return True
    wrapped = f"/{path}"
    if any(fragment in wrapped for fragment in EXCLUDE_FRAGMENTS):
        return True
    return bool(_TEST_NAME.match(path.rsplit("/", 1)[-1]))


def is_template(path: str, text: str) -> bool:
    return path.endswith(TEMPLATE_SUFFIXES) and "AWSTemplateFormatVersion" in text


def is_state_machine(path: str) -> bool:
    return path.endswith(".asl.json")


# --------------------------------------------------------------------------------
# Templates
# --------------------------------------------------------------------------------


def _walk(
    node: yaml.Node, keys: tuple[str, ...]
) -> Iterator[tuple[yaml.ScalarNode, tuple[str, ...]]]:
    """Every scalar value in a composed YAML tree, with the mapping keys above it."""
    if isinstance(node, yaml.ScalarNode):
        yield node, keys
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from _walk(item, keys)
    elif isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            name = key.value if isinstance(key, yaml.ScalarNode) else ""
            yield from _walk(value, (*keys, str(name)))


def _value_lines(lines: list[str], node: yaml.ScalarNode, needle: str) -> list[int]:
    """1-based numbers of the physical lines of a scalar that contain ``needle``."""
    first, last = node.start_mark.line, node.end_mark.line
    found = [n + 1 for n in range(first, min(last, len(lines) - 1) + 1) if needle in lines[n]]
    return found or [first + 1]


def scan_template(path: str, text: str) -> list[Finding]:
    """Findings in one CloudFormation template (YAML or JSON)."""
    try:
        root = yaml.compose(text)
    except yaml.YAMLError as err:
        return [Finding(path, 1, f"cannot parse: {err}".splitlines()[0], "parse")]
    if root is None:
        return []
    lines = text.splitlines()
    findings: list[Finding] = []
    # Per resource: the line of its commercial Cognito principal, and the GovCloud
    # principals it also trusts.
    cognito_lines: dict[tuple[str, ...], int] = {}
    cognito_govcloud: dict[tuple[str, ...], set[str]] = {}
    for node, keys in _walk(root, ()):
        value = node.value
        if not isinstance(value, str):
            continue
        prose = bool(keys) and keys[-1] in PROSE_KEYS
        if NEEDLE in value and not prose:
            for n in _value_lines(lines, node, NEEDLE):
                findings.append(Finding(path, n, lines[n - 1].strip(), "arn"))
        if CONSOLE_HOST in value and not prose and "ConsoleDomain" not in keys:
            for n in _value_lines(lines, node, CONSOLE_HOST):
                findings.append(Finding(path, n, lines[n - 1].strip(), "console"))
        if keys[-1:] == ("Federated",):
            resource = keys[:2]
            if value == COGNITO_PRINCIPAL:
                cognito_lines.setdefault(resource, node.start_mark.line + 1)
            elif value in COGNITO_GOVCLOUD_PRINCIPALS:
                cognito_govcloud.setdefault(resource, set()).add(value)
    for resource, line in cognito_lines.items():
        if cognito_govcloud.get(resource, set()) != COGNITO_GOVCLOUD_PRINCIPALS:
            findings.append(Finding(path, line, lines[line - 1].strip(), "cognito-principal"))
    return findings


def scan_state_machine(path: str, text: str) -> list[Finding]:
    """Findings in a Step Functions definition: any ``arn:aws:`` at all."""
    return [
        Finding(path, n, line.strip(), "arn")
        for n, line in enumerate(text.splitlines(), start=1)
        if NEEDLE in line
    ]


# --------------------------------------------------------------------------------
# Python (ported from the IDP accelerator's check_python_arn_partitions.py)
# --------------------------------------------------------------------------------


def _python_comment_start(line: str) -> int:
    """Index of the ``#`` that starts a comment on ``line``, or -1.

    Quote state is tracked within the one line, so on a line that continues a
    multi-line string (other than a docstring, which is skipped whole) a ``#`` in
    the string can be read as a comment and hide an ARN after it on that line.
    """
    in_single = in_double = escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return i
    return -1


def _docstring_lines(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        body = getattr(node, "body", None) if isinstance(node, holders) else None
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return lines


def scan_python(path: str, text: str) -> list[Finding]:
    """Findings in one Python file. Docstrings and comments are documentation."""
    if NEEDLE not in text:
        return []
    try:
        docstrings = _docstring_lines(ast.parse(text))
    except SyntaxError:
        docstrings = set()
    findings = []
    for n, line in enumerate(text.splitlines(), start=1):
        if NEEDLE not in line or n in docstrings:
            continue
        hash_at = _python_comment_start(line)
        if hash_at != -1 and line.index(NEEDLE) > hash_at:
            continue
        findings.append(Finding(path, n, line.strip(), "arn"))
    return findings


# --------------------------------------------------------------------------------
# TypeScript and JavaScript
# --------------------------------------------------------------------------------


def scan_script(path: str, text: str) -> list[Finding]:
    """Findings in one TypeScript or JavaScript file; comments are documentation.

    A line reader, not a parser: a line that starts a ``//`` or block comment, or
    that continues one, is skipped, and so is an ARN after a ``//`` on its line.
    """
    if NEEDLE not in text:
        return []
    findings = []
    in_block = False
    for n, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if in_block:
            if "*/" in stripped:
                in_block = False
            continue
        if stripped.startswith("/*"):
            in_block = "*/" not in stripped
            continue
        if stripped.startswith(("//", "*")) or NEEDLE not in line:
            continue
        slash = line.find("//")
        if slash != -1 and line[slash - 1 : slash] != ":" and slash < line.index(NEEDLE):
            continue
        findings.append(Finding(path, n, stripped, "arn"))
    return findings


# --------------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------------


def scan_file(path: str, text: str) -> list[Finding]:
    """Findings in one file, before the allowlist; [] for a file not checked."""
    if is_state_machine(path):
        return scan_state_machine(path, text)
    if is_template(path, text):
        return scan_template(path, text)
    if is_excluded_code(path):
        return []
    if path.endswith(PYTHON_SUFFIXES):
        return scan_python(path, text)
    if path.endswith(SCRIPT_SUFFIXES):
        return scan_script(path, text)
    return []


def allowed_by(finding: Finding, allowlist: Iterable[Allowed] = ALLOWLIST) -> Allowed | None:
    for entry in allowlist:
        if entry.path == finding.path and entry.contains in finding.text:
            return entry
    return None


def scan(
    root: Path = REPO_ROOT, paths: Iterable[str] | None = None
) -> tuple[list[Finding], list[Finding], int]:
    """(findings, allowed findings, files checked) over ``paths`` (default: the repo)."""
    findings: list[Finding] = []
    allowed: list[Finding] = []
    checked = 0
    suffixes = TEMPLATE_SUFFIXES + PYTHON_SUFFIXES + SCRIPT_SUFFIXES
    for path in paths if paths is not None else tracked_files(root):
        if not path.endswith(suffixes) or path in EXCLUDED_FILES:
            continue
        try:
            text = (root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        checked += 1
        for finding in scan_file(path, text):
            (allowed if allowed_by(finding) else findings).append(finding)
    return findings, allowed, checked


GUIDANCE = """
An ARN's partition is 'aws' only in the commercial Regions ('aws-us-gov' in AWS
GovCloud (US), 'aws-cn' in China), so build it from the deployment:

  CloudFormation:  !Sub "arn:${AWS::Partition}:s3:::${Bucket}"
  AllowedPattern:  "^(|arn:aws[a-zA-Z-]*:lambda:.*)$"
  Console links:   !FindInMap [ConsoleDomain, !Ref "AWS::Partition", Domain]
  Python:          the partition field of an ARN you were given
                   (method_arn.split(":")[1], sts get_caller_identity()["Arn"]),
                   or boto3.session.Session().get_partition_for_region(region)

A Cognito identity pool role must also trust the AWS GovCloud (US) principals,
behind an IsGovCloudPartition condition (see lma-cognito-stack.yaml).

If a literal is genuinely correct, add it to ALLOWLIST in
scripts/ci/check_arn_partitions.py with the reason.
""".rstrip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--quiet", action="store_true", help="print only on failure")
    args = parser.parse_args(argv)

    findings, allowed, checked = scan()
    if findings:
        print(f"ERROR: {len(findings)} partition-specific reference(s) in {checked} files checked:")
        for finding in findings:
            print(finding.render())
        print(GUIDANCE)
        return 1
    if not args.quiet:
        print(
            f"✅ No partition-specific ARNs or console links ({checked} files checked, "
            f"{len(allowed)} allowlisted)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
