# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the templates grant and keep for the files attached to a meeting assistant
conversation (no AWS).

The files are objects in the recordings bucket under ``lma-assistant-attachments/``
(docs/meeting-assistant.md, "Attaching files"). Pinned here:

* the bucket's lifecycle rule deletes the folder's files a day after they are
  written, and the bucket's noncurrent version rule then removes them;
* the chat attachments resolver, which signs the upload links and the meeting
  assistant's reads, may read and write that folder and nothing else of the
  new kind, and decrypt it through S3;
* its two resolvers are declared in the Lambda resolvers stack on the parent's
  chat attachments data source, which the parent passes in;
* the meeting assistant may call the read field; transcript deletion may list
  and delete every version in the folder;
* the resolver's types and size limits are the meeting assistant's.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml
from ai_stack_templates import flattened, load

REPO = Path(__file__).resolve().parents[2]
MAIN = REPO / "lma-main.yaml"
AI = REPO / "lma-ai-stack" / "deployment" / "lma-ai-stack.yaml"
RESOLVERS = REPO / "lma-ai-stack" / "deployment" / "lma-ai-lambda-resolvers.yaml"
MEETING_ASSIST = REPO / "lma-meetingassist-setup-stack" / "template.yaml"
RESOLVER_CODE = REPO / "lma-ai-stack" / "source" / "lambda_functions" / "chat_attachments_resolver" / "index.py"
MEETING_ATTACHMENTS = REPO / "lma-meetingassist-setup-stack" / "src" / "meeting_attachments.py"
PREFIX = "lma-assistant-attachments/"


@pytest.fixture(scope="module")
def ai() -> Dict[str, Any]:
    return flattened()["Resources"]


def _statements(role: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for policy in role["Properties"].get("Policies", []):
        if isinstance(policy, dict) and "PolicyDocument" in policy:
            yield from policy["PolicyDocument"]["Statement"]


def _actions(statement: Dict[str, Any]) -> List[str]:
    action = statement["Action"]
    return [action] if isinstance(action, str) else list(action)


def _resources(statement: Dict[str, Any]) -> List[str]:
    resource = statement["Resource"]
    return [json.dumps(r) for r in (resource if isinstance(resource, list) else [resource])]


def test_the_bucket_deletes_the_files_a_day_after_they_are_written() -> None:
    rules = load(MAIN)["Resources"]["RecordingsBucket"]["Properties"]["LifecycleConfiguration"]["Rules"]
    [rule] = [r for r in rules if r.get("Prefix") == PREFIX]
    assert rule["Id"] == "AssistantAttachmentCleanup"
    assert rule["Status"] == "Enabled"
    assert rule["ExpirationInDays"] == 1
    # The bucket is versioned: the whole-bucket rule then removes the noncurrent
    # version a day later (test_retention_and_deletion.py pins it).
    assert any(r["Id"] == "ExpireNoncurrentVersions" for r in rules)


def test_the_resolver_reads_and_writes_the_folder_and_nothing_else_of_it(ai) -> None:
    role = ai["ChatAttachmentsResolverFunctionExecutionRole"]
    statements = [s for s in _statements(role) if any(PREFIX in r for r in _resources(s))]
    assert len(statements) == 1
    [statement] = statements
    assert sorted(_actions(statement)) == ["s3:GetObject", "s3:PutObject"]
    assert _resources(statement) == [
        json.dumps({"Fn::Sub": f"arn:${{AWS::Partition}}:s3:::${{S3BucketName}}/{PREFIX}*"})
    ]
    function = ai["ChatAttachmentsResolverFunction"]["Properties"]
    assert function["Environment"]["Variables"]["ASSISTANT_ATTACHMENTS_PREFIX"] == PREFIX


def test_the_resolver_can_encrypt_and_decrypt_through_s3(ai) -> None:
    policy = ai["RecordingsBucketEncryptionKeyPolicy"]["Properties"]
    assert {"Ref": "ChatAttachmentsResolverFunctionExecutionRole"} in policy["Roles"]
    rendered = json.dumps(policy["PolicyDocument"])
    assert "kms:GenerateDataKey" in rendered and "kms:Decrypt" in rendered and '"s3.' in rendered


@pytest.mark.parametrize(
    "logical_id, type_name, field",
    [
        ("CreateAssistantAttachmentUploadAppSyncResolver", "Mutation", "createAssistantAttachmentUpload"),
        ("GetAssistantAttachmentAppSyncResolver", "Query", "getAssistantAttachment"),
    ],
)
def test_the_two_fields_resolve_through_the_parents_chat_attachments_data_source(
    logical_id: str, type_name: str, field: str
) -> None:
    resolver = load(RESOLVERS)["Resources"][logical_id]["Properties"]
    assert (resolver["TypeName"], resolver["FieldName"]) == (type_name, field)
    assert resolver["DataSourceName"] == {"Ref": "ChatAttachmentsDataSourceName"}
    assert resolver["CodeS3Location"] == "../source/appsync/chatAttachmentsLambda.js"
    parameters = load(AI)["Resources"]["LambdaResolversStack"]["Properties"]["Parameters"]
    assert parameters["ChatAttachmentsDataSourceName"] == {
        "Fn::GetAtt": "ChatAttachmentsLambdaDataSource.Name"
    }


def test_neither_field_has_a_resolver_in_the_parent() -> None:
    fields = {
        r["Properties"].get("FieldName")
        for r in load(AI)["Resources"].values()
        if r["Type"] == "AWS::AppSync::Resolver"
    }
    assert not fields & {"createAssistantAttachmentUpload", "getAssistantAttachment"}


def test_the_meeting_assistant_may_call_the_read_field() -> None:
    role = load(MEETING_ASSIST)["Resources"]["StrandsMeetingAssistFunctionRole"]
    rendered = json.dumps(role, default=str)
    assert "types/Query/fields/getAssistantAttachment" in rendered
    assert "createAssistantAttachmentUpload" not in rendered


def test_transcript_deletion_can_remove_every_version_in_the_folder(ai) -> None:
    statements = list(_statements(ai["TranscriptDeletionFunctionExecutionRole"]))
    deletes = [s for s in statements if "s3:DeleteObjectVersion" in _actions(s)]
    assert any(f"{PREFIX}*" in r for s in deletes for r in _resources(s))
    listing = [s for s in statements if "s3:ListBucketVersions" in _actions(s)]
    assert f"{PREFIX}*" in json.dumps([s["Condition"] for s in listing])


def _module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_the_resolver_takes_the_types_and_sizes_the_meeting_assistant_reads(monkeypatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    resolver = _module(RESOLVER_CODE, "chat_attachments_resolver_for_limits")
    assistant = _module(MEETING_ATTACHMENTS, "meeting_attachments_for_limits")
    assert resolver.ASSISTANT_IMAGE_TYPES == set(assistant.IMAGE_FORMATS)
    assert resolver.ASSISTANT_DOCUMENT_TYPES == set(assistant.DOCUMENT_FORMATS)
    assert resolver.MAX_ASSISTANT_IMAGE_BYTES == assistant.MAX_IMAGE_BYTES
    assert resolver.MAX_ASSISTANT_DOCUMENT_BYTES == assistant.MAX_DOCUMENT_BYTES
    assert not any("presentation" in t or "powerpoint" in t for t in resolver.ASSISTANT_DOCUMENT_TYPES)


CHAT_INTERFACE = REPO / "lma-ai-stack" / "source" / "lambda_functions" / "strands_chat_interface" / "lambda_function.py"
CONVERSATION_ATTACHMENTS = REPO / "lma-meetingassist-setup-stack" / "src" / "conversation_attachments.py"


def test_the_id_rules_and_file_cap_are_the_same_in_every_copy(monkeypatch) -> None:
    """The resolver, the chat interface and the meeting assistant check the same ids and cap."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.syspath_prepend(str(MEETING_ATTACHMENTS.parent))
    resolver = _module(RESOLVER_CODE, "chat_attachments_resolver_for_ids")
    chat = _module(CHAT_INTERFACE, "strands_chat_interface_for_ids")
    assistant = _module(CONVERSATION_ATTACHMENTS, "conversation_attachments_for_ids")
    for module in (chat, assistant):
        assert module.CONVERSATION_ID.pattern == resolver.CONVERSATION_ID.pattern, module.__name__
        assert module.ATTACHMENT_ID.pattern == resolver.ATTACHMENT_ID.pattern, module.__name__
    assert chat.MAX_ATTACHMENTS == assistant.MAX_ATTACHMENTS == 5
