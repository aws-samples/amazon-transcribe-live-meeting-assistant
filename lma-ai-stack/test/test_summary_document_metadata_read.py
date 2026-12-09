# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The summary function reads only the metadata files of the documents it writes.

write_to_s3 in bedrock_summary_lambda reads a document's ``.metadata.json``,
which names the meeting the document belongs to, before it replaces the
document. Checked statically (no AWS): the summary role's only S3 read is
``s3:GetObject`` on ``<TranscriptFilePrefix>*.metadata.json`` in the recordings
bucket, with a partition-safe ARN.
"""

from __future__ import annotations

from pathlib import Path

from ai_stack_templates import load

AI_STACK = Path(__file__).resolve().parents[1] / "deployment" / "lma-ai-stack.yaml"
METADATA_FILES = {
    "Fn::Sub": "arn:${AWS::Partition}:s3:::${S3BucketName}/${TranscriptFilePrefix}*.metadata.json"
}


def _statements():
    role = load(AI_STACK)["Resources"]["BedrockSummaryLambdaExecutionRole"]
    for policy in role["Properties"]["Policies"]:
        yield from policy["PolicyDocument"]["Statement"]


def _actions(statement) -> list[str]:
    actions = statement.get("Action")
    return actions if isinstance(actions, list) else [actions]


def test_the_summary_role_reads_document_metadata_files() -> None:
    reads = [s for s in _statements() if "s3:GetObject" in _actions(s)]
    assert len(reads) == 1, reads
    [read] = reads
    assert read["Effect"] == "Allow"
    assert _actions(read) == ["s3:GetObject"]
    assert read["Resource"] == [METADATA_FILES]


def test_the_summary_role_reads_nothing_else_in_the_bucket() -> None:
    s3_reads = {
        action
        for statement in _statements()
        for action in _actions(statement)
        if action.startswith("s3:") and action != "s3:PutObject"
    }
    assert s3_reads == {"s3:GetObject"}
