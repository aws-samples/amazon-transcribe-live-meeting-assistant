# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed tables' point-in-time recovery matches the stack parameter.

See docs/privacy-and-data-handling.md#point-in-time-recovery-of-the-dynamodb-tables.

Read-only, seconds, runs against any stack:

``test_following_tables_point_in_time_recovery_matches_the_parameter``
    Each table that holds meeting content or personal data about accounts (those
    the stack deploys: the voice enrollment table exists only with voice
    enrollment on, the MCP API key table only with the MCP server on) reports,
    from ``DescribeContinuousBackups``, point-in-time recovery off when
    ``MeetingDataPointInTimeRecoveryDays`` is 0, and on with that recovery period
    otherwise. These are the AI stack's meeting content tables and MCP API key
    table, and the Cognito stack's sign-in table.
``test_other_tables_keep_a_35_day_window``
    The AI stack's configuration table, and the voice consent log, the skills
    table and the OAuth state table where the stack has them, keep
    point-in-time recovery on for 35 days, whatever the parameter says.

Both skip on a stack deployed before the parameter existed. On a stack last
updated before the parameter reached the sign-in and MCP API key tables, the
first test reports those two tables until the stack is updated.
"""

from __future__ import annotations

import boto3
import pytest

PARAMETER = "MeetingDataPointInTimeRecoveryDays"
#: Tables that follow the parameter, by the nested stack that has them.
FOLLOWING_TABLES = {
    "AISTACK": (
        "EventSourcingTable",
        "VirtualParticipantTable",
        "VPTaskRegistry",
        "TroubleshootingJobsTable",
        "VoiceEnrollmentTable",
        "MCPApiKeysTable",
    ),
    "COGNITOSTACK": ("UserSignInTable",),
}
#: The tables among them that every stack has.
ALWAYS_DEPLOYED = {
    "AISTACK": (
        "EventSourcingTable",
        "VirtualParticipantTable",
        "VPTaskRegistry",
        "TroubleshootingJobsTable",
    ),
    "COGNITOSTACK": ("UserSignInTable",),
}
#: AI stack tables that keep 35 days; checked where the stack has them.
OTHER_TABLES = ("ConfigurationTable", "VoiceConsentLogTable", "SkillsTable", "OAuthStateTable")


def _stack_resources(cfn, stack: str) -> list[dict]:
    resources: list[dict] = []
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        resources.extend(page["StackResourceSummaries"])
    return resources


@pytest.fixture(scope="module")
def deployment(stack_name: str, region: str | None) -> dict:
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    parameters = {p["ParameterKey"]: p.get("ParameterValue") for p in stack.get("Parameters", [])}
    if PARAMETER not in parameters:
        pytest.skip(f"{stack_name} was deployed before {PARAMETER} existed")
    nested = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in _stack_resources(cfn, stack_name)
        if r["LogicalResourceId"] in FOLLOWING_TABLES
    }
    tables = {}
    for logical_id in FOLLOWING_TABLES:
        assert nested.get(logical_id), f"{stack_name} has no {logical_id} nested stack"
        tables[logical_id] = {
            r["LogicalResourceId"]: r["PhysicalResourceId"]
            for r in _stack_resources(cfn, nested[logical_id])
            if r["ResourceType"] == "AWS::DynamoDB::Table"
        }
    return {
        "days": int(parameters[PARAMETER]),
        "tables": tables,
        "dynamodb": session.client("dynamodb"),
    }


def _point_in_time_recovery(dynamodb, table: str) -> dict:
    backups = dynamodb.describe_continuous_backups(TableName=table)["ContinuousBackupsDescription"]
    return backups["PointInTimeRecoveryDescription"]


def test_following_tables_point_in_time_recovery_matches_the_parameter(deployment: dict) -> None:
    days = deployment["days"]
    for stack, logical_ids in FOLLOWING_TABLES.items():
        deployed = deployment["tables"][stack]
        for always in ALWAYS_DEPLOYED[stack]:
            assert always in deployed, f"{stack} has no {always}"
        for logical_id in (t for t in logical_ids if t in deployed):
            pitr = _point_in_time_recovery(deployment["dynamodb"], deployed[logical_id])
            if days == 0:
                assert pitr["PointInTimeRecoveryStatus"] == "DISABLED", f"{logical_id}: {pitr}"
            else:
                assert pitr["PointInTimeRecoveryStatus"] == "ENABLED", f"{logical_id}: {pitr}"
                assert pitr.get("RecoveryPeriodInDays") == days, f"{logical_id}: {pitr}"


def test_other_tables_keep_a_35_day_window(deployment: dict) -> None:
    deployed = deployment["tables"]["AISTACK"]
    assert "ConfigurationTable" in deployed, "the AI stack has no ConfigurationTable"
    for logical_id in (t for t in OTHER_TABLES if t in deployed):
        pitr = _point_in_time_recovery(deployment["dynamodb"], deployed[logical_id])
        assert pitr["PointInTimeRecoveryStatus"] == "ENABLED", f"{logical_id}: {pitr}"
        assert pitr.get("RecoveryPeriodInDays", 35) == 35, f"{logical_id}: {pitr}"
