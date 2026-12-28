# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Tests for scripts/ci/check_arn_partitions.py (no AWS)."""

from __future__ import annotations

import textwrap

import check_arn_partitions as cap
import pytest


def kinds(findings: list[cap.Finding]) -> list[tuple[int, str]]:
    return [(f.line, f.kind) for f in findings]


def template(body: str) -> str:
    return 'AWSTemplateFormatVersion: "2010-09-09"\n' + textwrap.dedent(body)


# --- templates ------------------------------------------------------------------


def test_a_literal_arn_in_a_template_is_a_finding() -> None:
    text = template(
        """\
        Resources:
          Role:
            Type: AWS::IAM::Role
            Properties:
              ManagedPolicyArns:
                - arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
        """
    )
    assert kinds(cap.scan_template("t.yaml", text)) == [(7, "arn")]


@pytest.mark.parametrize(
    "value",
    [
        '!Sub "arn:${AWS::Partition}:iam::aws:policy/AWSXRayDaemonWriteAccess"',
        "!Sub arn:${AWS::Partition}:s3:::${Bucket}/*",
        '!Join [":", ["arn", !Ref AWS::Partition, "s3", "", "", !Ref Bucket]]',
    ],
)
def test_an_arn_built_from_the_partition_is_not_a_finding(value: str) -> None:
    text = template(
        f"""\
        Resources:
          Policy:
            Properties:
              Resource: {value}
        """
    )
    assert cap.scan_template("t.yaml", text) == []


def test_the_list_form_of_sub_is_checked() -> None:
    text = template(
        """\
        Resources:
          Policy:
            Properties:
              Resource:
                - !Sub
                  - "arn:aws:s3:::${bucket}"
                  - bucket: !Ref Bucket
        """
    )
    assert kinds(cap.scan_template("t.yaml", text)) == [(7, "arn")]


def test_comments_descriptions_and_constraint_descriptions_are_prose() -> None:
    text = template(
        """\
        # A comment naming arn:aws:s3:::bucket is not a value.
        Parameters:
          SecretArn:
            Type: String
            AllowedPattern: "^(|arn:aws[a-zA-Z-]*:secretsmanager:.+)$"
            ConstraintDescription: >-
              Must be the ARN of a secret
              (arn:aws:secretsmanager:<region>:<account>:secret:<name>).
            Description: For example arn:aws:secretsmanager:us-east-1:111:secret:x
        """
    )
    assert cap.scan_template("t.yaml", text) == []


def test_an_allowed_pattern_that_accepts_only_the_commercial_partition_is_a_finding() -> None:
    text = template(
        """\
        Parameters:
          FunctionArn:
            Type: String
            AllowedPattern: "^(|arn:aws:lambda:.*)$"
        """
    )
    assert kinds(cap.scan_template("t.yaml", text)) == [(5, "arn")]


def test_inline_code_reports_the_line_inside_the_block() -> None:
    text = template(
        """\
        Resources:
          Fn:
            Properties:
              Code:
                ZipFile: |
                  import os
                  # the ARN below is built in code
                  TARGET = 'arn:aws:scheduler:::aws-sdk:ecs:runTask'
        """
    )
    # The YAML comment rule does not apply inside a block scalar: it is code, and a
    # Python comment there is part of the value. Only the line with the ARN is named.
    assert kinds(cap.scan_template("t.yaml", text)) == [(9, "arn")]


def test_a_json_template_is_checked() -> None:
    text = '{"AWSTemplateFormatVersion": "2010-09-09",\n "Resources": {"R": {"Properties":\n {"Arn": "arn:aws:sns:us-east-1:1:t"}}}}\n'
    assert kinds(cap.scan_template("t.json", text)) == [(3, "arn")]


def test_a_commercial_console_link_is_a_finding_outside_the_console_domain_map() -> None:
    text = template(
        """\
        Mappings:
          ConsoleDomain:
            aws:
              Domain: console.aws.amazon.com
        Outputs:
          Link:
            Value: !Sub "https://${AWS::Region}.console.aws.amazon.com/dynamodbv2/home"
          Mapped:
            Value: !Sub
              - "https://${AWS::Region}.${Domain}/dynamodbv2/home"
              - Domain: !FindInMap [ConsoleDomain, !Ref "AWS::Partition", Domain]
        """
    )
    assert kinds(cap.scan_template("t.yaml", text)) == [(8, "console")]


COGNITO_ROLE = """\
Resources:
  Role:
    Properties:
      AssumeRolePolicyDocument:
        Statement:
          - Effect: Allow
            Principal:
              Federated: cognito-identity.amazonaws.com
{extra}
"""


def test_a_cognito_identity_pool_role_without_the_govcloud_principal_is_a_finding() -> None:
    text = template(COGNITO_ROLE.format(extra=""))
    assert kinds(cap.scan_template("t.yaml", text)) == [(9, "cognito-principal")]


GOVCLOUD_STATEMENTS = """\
          - !If
            - IsGovCloudPartition
            - Effect: Allow
              Principal:
                Federated: cognito-identity-us-gov.amazonaws.com
            - !Ref AWS::NoValue
          - !If
            - IsGovCloudPartition
            - Effect: Allow
              Principal:
                Federated: cognito-identity.us-gov-east-1.amazonaws.com
            - !Ref AWS::NoValue"""


def test_a_cognito_identity_pool_role_with_the_govcloud_principals_is_not_a_finding() -> None:
    text = template(COGNITO_ROLE.format(extra=GOVCLOUD_STATEMENTS))
    assert cap.scan_template("t.yaml", text) == []


def test_a_cognito_identity_pool_role_with_one_of_the_govcloud_principals_is_a_finding() -> None:
    extra = GOVCLOUD_STATEMENTS.split("          - !If")[1]
    text = template(COGNITO_ROLE.format(extra="          - !If" + extra.rstrip()))
    assert kinds(cap.scan_template("t.yaml", text)) == [(9, "cognito-principal")]


def test_each_cognito_identity_pool_role_is_checked_on_its_own() -> None:
    compliant = COGNITO_ROLE.format(extra=GOVCLOUD_STATEMENTS)
    second = """\
  Other:
    Properties:
      AssumeRolePolicyDocument:
        Statement:
          - Principal:
              Federated: cognito-identity.amazonaws.com
"""
    text = template(compliant + second)
    findings = cap.scan_template("t.yaml", text)
    assert [f.kind for f in findings] == ["cognito-principal"]
    assert findings[0].line > 20


def test_service_principals_and_hosts_are_not_findings() -> None:
    text = template(
        """\
        Resources:
          Role:
            Properties:
              Principal:
                Service: lambda.amazonaws.com
              Endpoint: https://s3.us-east-1.amazonaws.com
        """
    )
    assert cap.scan_template("t.yaml", text) == []


def test_an_unparseable_template_is_a_finding_rather_than_skipped() -> None:
    text = template("Resources: [unclosed\n")
    assert [f.kind for f in cap.scan_template("t.yaml", text)] == ["parse"]


def test_a_yaml_file_that_is_not_a_template_is_not_checked() -> None:
    workflow = "on: push\njobs:\n  x:\n    steps:\n      - run: echo arn:aws:iam::1:role/x\n"
    assert cap.scan_file(".github/workflows/x.yml", workflow) == []


def test_a_state_machine_definition_is_checked() -> None:
    text = '{"StartAt": "A", "States": {"A": {"Resource": "arn:aws:states:::lambda:invoke"}}}'
    assert kinds(cap.scan_file("x/statemachine.asl.json", text)) == [(1, "arn")]


# --- Python -----------------------------------------------------------------------


def test_python_finds_a_formatted_arn_and_skips_comments_and_docstrings() -> None:
    text = textwrap.dedent(
        '''\
        """Module docstring: arn:aws:s3:::example is documentation."""


        def f(region, account):
            """Builds arn:aws:states:... (documentation)."""
            # arn:aws:lambda in a comment is documentation too
            url = "https://example.com/#anchor"  # then arn:aws:x in a comment
            return f"arn:aws:states:{region}:{account}:stateMachine:x"
        '''
    )
    assert kinds(cap.scan_python("m.py", text)) == [(8, "arn")]


def test_python_a_hash_inside_a_string_does_not_hide_a_later_arn() -> None:
    text = 'x = "#" + "arn:aws:s3:::bucket"\n'
    assert kinds(cap.scan_python("m.py", text)) == [(1, "arn")]


# --- TypeScript and JavaScript ------------------------------------------------------


def test_scripts_find_a_literal_arn_and_skip_comments() -> None:
    text = textwrap.dedent(
        """\
        // arn:aws:lambda in a line comment
        /*
         * arn:aws:lambda in a block comment
         */
        /* arn:aws:one-line block */
        const a = 1; // arn:aws:trailing comment
        const url = 'https://example.com'; const arn = 'arn:aws:lambda:us-east-1:1:function:f';
        """
    )
    assert kinds(cap.scan_script("m.ts", text)) == [(7, "arn")]


# --- what is excluded ---------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "lma-ai-stack/source/lambda_functions/x/test_index.py",
        "lma-ai-stack/source/lambda_functions/x/index_test.py",
        "lma-ai-stack/test/test_templates.py",
        "lib/lma_sdk/tests/unit/test_x.py",
        "lma-virtual-participant-stack/backend/src/lma-api.test.ts",
        "lma-ai-stack/source/ui/src/x.spec.js",
        "integ-tests/helpers.py",
        "lma-ai-stack/source/ui/node_modules/pkg/index.js",
        "lma-ai-stack/source/ui/conftest.py",
        "scripts/ci/check_arn_partitions.py",
    ],
)
def test_test_and_dependency_code_is_not_checked(path: str) -> None:
    code = 'ARN = "arn:aws:lambda:us-east-1:111:function:f"\n'
    assert cap.scan_file(path, code) == []


@pytest.mark.parametrize(
    "path",
    [
        "lma-ai-stack/source/lambda_functions/x/index.py",
        "lib/lma_sdk/lma_sdk/operations/x.py",
        "lma-websocket-transcriber-stack/source/app/src/x.ts",
        "lma-ai-stack/source/ui/src/x.jsx",
        "scripts/local/x.py",
    ],
)
def test_shipped_code_is_checked(path: str) -> None:
    code = 'ARN = "arn:aws:lambda:us-east-1:111:function:f"\n'
    assert len(cap.scan_file(path, code)) == 1


# --- the allowlist ------------------------------------------------------------------


def test_every_allowlist_entry_has_a_reason_and_hides_exactly_one_line() -> None:
    for entry in cap.ALLOWLIST:
        assert len(entry.reason) > 30, entry
        assert len(entry.contains) >= 12, f"too broad to name one line: {entry}"
        text = (cap.REPO_ROOT / entry.path).read_text(encoding="utf-8")
        hidden = [f for f in cap.scan_file(entry.path, text) if entry.contains in f.text]
        assert len(hidden) == 1, f"{entry} hides {len(hidden)} findings; it must name one line"


def test_the_allowlist_never_hides_a_template() -> None:
    # Templates are fixed, not excused: every literal in one has a partition-safe form.
    for entry in cap.ALLOWLIST:
        assert not entry.path.endswith(cap.TEMPLATE_SUFFIXES), entry


def test_an_allowlisted_finding_is_reported_as_allowed(tmp_path) -> None:
    entry = cap.ALLOWLIST[0]
    target = tmp_path / entry.path
    target.parent.mkdir(parents=True)
    target.write_text((cap.REPO_ROOT / entry.path).read_text(encoding="utf-8"))
    findings, allowed, checked = cap.scan(tmp_path, [entry.path])
    assert checked == 1
    assert any(entry.contains in f.text for f in allowed)
    assert not any(entry.contains in f.text for f in findings)


# --- the command --------------------------------------------------------------------


def test_main_fails_with_the_findings_and_the_guidance(monkeypatch, capsys) -> None:
    finding = cap.Finding("t.yaml", 3, "- arn:aws:iam::aws:policy/X", "arn")
    monkeypatch.setattr(cap, "scan", lambda: ([finding], [], 1))
    assert cap.main([]) == 1
    out = capsys.readouterr().out
    assert "t.yaml:3: [arn]" in out
    assert "arn:${AWS::Partition}" in out


def test_main_passes_quietly_when_clean(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cap, "scan", lambda: ([], [], 5))
    assert cap.main(["--quiet"]) == 0
    assert capsys.readouterr().out == ""
