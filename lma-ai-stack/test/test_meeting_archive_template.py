# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting archive's resources: the function that builds a meeting's ZIP
archive, its role, its AppSync wiring, and the lifecycle rule that removes the
archives a day after they are written.

Asserted here: the archives' prefix expires after one day, with unfinished
multipart uploads; the function's role writes and deletes only under that
prefix, and lists object versions only there; the transcript deletion
function may delete every version under it too; the function's role reads
only the meeting content prefixes an archive holds, lists only the archive
prefix, reads only the meeting's own DynamoDB partitions, and invokes
only itself; the role can use the bucket's key; both AppSync fields resolve
through the function.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened, function_layers

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN = REPO_ROOT / "lma-main.yaml"
AI_STACK = REPO_ROOT / "lma-ai-stack" / "deployment" / "lma-ai-stack.yaml"
ARCHIVE_PREFIX = "lma-meeting-archives/"


class _CfnLoader(yaml.SafeLoader):
    """YAML loader that tolerates CloudFormation short-form intrinsics."""


def _intrinsic(loader: yaml.Loader, tag_suffix: str, node: yaml.Node):  # noqa: ANN202
    name = f"Fn::{tag_suffix}" if tag_suffix != "Ref" else "Ref"
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _intrinsic)


def _resources(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_CfnLoader)["Resources"]


@pytest.fixture(scope="module")
def main() -> dict:
    return _resources(MAIN)


@pytest.fixture(scope="module")
def ai_stack() -> dict:
    # The AI stack with its nested templates' resources inlined; see ai_stack_templates.
    return flattened()["Resources"]


def _statements(ai_stack: dict) -> list:
    role = ai_stack["MeetingArchiveFunctionExecutionRole"]["Properties"]
    return [
        statement
        for policy in role["Policies"]
        for statement in policy["PolicyDocument"]["Statement"]
    ]


def _resources_of(statement: dict) -> list:
    resource = statement["Resource"]
    resources = resource if isinstance(resource, list) else [resource]
    return [r.get("Fn::Sub", r) if isinstance(r, dict) else r for r in resources]


def _for_action(ai_stack: dict, action: str) -> list:
    return [s for s in _statements(ai_stack) if action in s["Action"]]


def test_archives_expire_a_day_after_they_are_written(main: dict) -> None:
    rules = {
        rule["Id"]: rule
        for rule in main["RecordingsBucket"]["Properties"]["LifecycleConfiguration"]["Rules"]
    }
    rule = rules["MeetingArchiveCleanup"]
    assert rule["Status"] == "Enabled"
    assert rule["Prefix"] == ARCHIVE_PREFIX
    assert rule["ExpirationInDays"] == 1
    assert rule["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}


def test_the_function_writes_only_under_the_archive_prefix(ai_stack: dict) -> None:
    writes = {
        a
        for s in _statements(ai_stack)
        for a in s["Action"]
        if a.startswith("s3:") and ("Put" in a or "Delete" in a or "Multipart" in a)
    }
    assert writes == {
        "s3:PutObject",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts",
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
    }
    for action in writes:
        statements = _for_action(ai_stack, action)
        assert statements, action
        for statement in statements:
            assert _resources_of(statement) == [
                f"arn:${{AWS::Partition}}:s3:::${{S3BucketName}}/{ARCHIVE_PREFIX}*"
            ]


def test_the_function_lists_versions_only_under_the_archive_prefix(ai_stack: dict) -> None:
    """An archive the meeting's deletion overtook is removed, every version of it."""
    listing = _for_action(ai_stack, "s3:ListBucketVersions")
    assert len(listing) == 1
    assert _resources_of(listing[0]) == ["arn:${AWS::Partition}:s3:::${S3BucketName}"]
    assert listing[0]["Condition"] == {"StringLike": {"s3:prefix": [f"{ARCHIVE_PREFIX}*"]}}


def test_the_transcript_deletion_function_deletes_every_version_of_the_archives(
    ai_stack: dict,
) -> None:
    """Deleting a transcript under the Retention settings deletes the meeting's archives."""
    function = ai_stack["TranscriptDeletionFunction"]["Properties"]
    assert function["Environment"]["Variables"]["ARCHIVE_PREFIX"] == ARCHIVE_PREFIX
    role = ai_stack["TranscriptDeletionFunctionExecutionRole"]["Properties"]
    statements = [
        statement
        for policy in role["Policies"]
        if isinstance(policy, dict) and "PolicyDocument" in policy
        for statement in policy["PolicyDocument"]["Statement"]
    ]
    deletes = [
        resource
        for statement in statements
        if "s3:DeleteObjectVersion" in statement["Action"]
        for resource in _resources_of(statement)
    ]
    assert f"arn:${{AWS::Partition}}:s3:::${{S3BucketName}}/{ARCHIVE_PREFIX}*" in deletes
    listed = [
        prefix
        for statement in statements
        if "s3:ListBucketVersions" in statement["Action"]
        for prefix in statement["Condition"]["StringLike"]["s3:prefix"]
    ]
    assert f"{ARCHIVE_PREFIX}*" in listed


def test_the_function_reads_only_the_content_an_archive_holds(ai_stack: dict) -> None:
    allowed = {
        f"arn:${{AWS::Partition}}:s3:::${{S3BucketName}}/{prefix}*"
        for prefix in (
            "lma-audio-recordings/",
            "lma-video-recordings/",
            "lma-video-keyframes/",
            "lma-chat-attachments/",
            "lma-consent-evidence/",
            ARCHIVE_PREFIX,
        )
    }
    read = {r for s in _for_action(ai_stack, "s3:GetObject") for r in _resources_of(s)}
    assert read == allowed
    listing = _for_action(ai_stack, "s3:ListBucket")
    assert len(listing) == 1
    assert listing[0]["Condition"] == {"StringLike": {"s3:prefix": [f"{ARCHIVE_PREFIX}*"]}}


def test_meeting_json_holds_only_fields_get_call_answers() -> None:
    """The archive's meeting.json is an allow-list of the schema's Call fields
    -- every listed field one of them -- never the consent record."""
    import re

    schema = (REPO_ROOT / "lma-ai-stack" / "source" / "appsync" / "schema.graphql").read_text()
    body = re.search(r"\ntype Call implements[^{]*\{(.*?)\n\}", schema, re.S).group(1)
    call_fields = set(re.findall(r"^\s+([A-Za-z]+)\s*[:(]", body, re.M))
    source = (
        REPO_ROOT / "lma-ai-stack" / "source" / "lambda_functions" / "meeting_archive" / "index.py"
    ).read_text()
    listed = set(
        re.findall(
            r'^    "([A-Za-z]+)",$', source.split("DETAILS_FIELDS = (")[1].split(")")[0], re.M
        )
    )
    assert listed, "DETAILS_FIELDS not found"
    assert listed <= call_fields
    assert not listed & {"PK", "SK", "ExpiresAfter", "Consent", "CallSummaryText"}


def test_the_function_reads_only_meeting_partitions_and_writes_no_items(ai_stack: dict) -> None:
    dynamo = [
        s for s in _statements(ai_stack) if any(a.startswith("dynamodb:") for a in s["Action"])
    ]
    assert len(dynamo) == 1
    assert sorted(dynamo[0]["Action"]) == ["dynamodb:GetItem", "dynamodb:Query"]
    keys = dynamo[0]["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    assert sorted(keys) == ["att#*", "c#*", "kf#*", "nt#*", "trs#*", "wb#*"]


def test_the_mcp_server_builds_meeting_exports_with_the_function(ai_stack: dict) -> None:
    """get_meeting_export invokes this function, which applies the getCall rule itself."""
    server = ai_stack["MCPServerAnalyticsFunction"]["Properties"]
    assert server["Environment"]["Variables"]["MEETING_ARCHIVE_FUNCTION"] == {
        "Ref": "MeetingArchiveFunction"
    }
    invokes = [
        resource
        for policy in server["Policies"]
        if isinstance(policy, dict) and "Statement" in policy
        for statement in policy["Statement"]
        if "lambda:InvokeFunction" in statement["Action"]
        for resource in statement["Resource"]
    ]
    assert {"Fn::GetAtt": "MeetingArchiveFunction.Arn"} in invokes
    archive = ai_stack["MeetingArchiveFunction"]["Properties"]
    assert function_layers(ai_stack["MeetingArchiveFunction"]) == ["configuration_layer"]
    assert archive["Environment"]["Variables"]["LMA_VERSION"] == {"Ref": "BootstrapVersion"}


def test_the_function_invokes_only_itself(ai_stack: dict) -> None:
    invoke = _for_action(ai_stack, "lambda:InvokeFunction")
    assert len(invoke) == 1
    assert _resources_of(invoke[0]) == [
        "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${LMAStackName}-MeetingArchive-img"
    ]
    assert ai_stack["MeetingArchiveFunction"]["Properties"]["FunctionName"] == {
        "Fn::Sub": "${LMAStackName}-MeetingArchive-img"
    }


def test_the_function_has_a_boundary_its_own_log_group_and_no_retries(ai_stack: dict) -> None:
    function = ai_stack["MeetingArchiveFunction"]
    props = function["Properties"]
    assert props["Timeout"] == 900
    assert props["EventInvokeConfig"]["MaximumRetryAttempts"] == 0
    assert function["DependsOn"] == ["MeetingArchiveFunctionLogGroup"]
    assert (
        props["LoggingConfig"]["LogGroup"]
        == ai_stack["MeetingArchiveFunctionLogGroup"]["Properties"]["LogGroupName"]
    )
    assert "PermissionsBoundary" in ai_stack["MeetingArchiveFunctionExecutionRole"]["Properties"]


def test_the_role_may_use_the_recordings_bucket_key(ai_stack: dict) -> None:
    roles = ai_stack["RecordingsBucketEncryptionKeyPolicy"]["Properties"]["Roles"]
    assert {"Ref": "MeetingArchiveFunctionExecutionRole"} in roles


@pytest.mark.parametrize(
    ("resolver", "type_name", "field"),
    [
        ("PrepareMeetingArchiveAppSyncResolver", "Mutation", "prepareMeetingArchive"),
        ("GetMeetingArchiveAppSyncResolver", "Query", "getMeetingArchive"),
    ],
)
def test_both_fields_resolve_through_the_archive_function(
    ai_stack: dict, resolver, type_name, field
) -> None:
    props = ai_stack[resolver]["Properties"]
    assert (props["TypeName"], props["FieldName"]) == (type_name, field)
    assert props["DataSourceName"] == {"Fn::GetAtt": "MeetingArchiveLambdaDataSource.Name"}
    source = ai_stack["MeetingArchiveLambdaDataSource"]["Properties"]
    assert source["LambdaConfig"]["LambdaFunctionArn"] == {
        "Fn::GetAtt": "MeetingArchiveFunction.Arn"
    }
