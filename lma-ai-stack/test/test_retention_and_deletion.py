# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How long the recordings bucket and the Virtual Participant table keep data,
and what deleting a meeting is allowed to remove. See
docs/privacy-and-data-handling.md.

Checked statically (no AWS):

- the recordings bucket expires noncurrent object versions after one day and
  removes expired delete markers, for every object in the bucket;
- the consent evidence lifecycle rule is a backstop that never expires an image
  before its meeting record: MeetingRecordExpirationInDays rounded up to whole
  days plus a margin, computed by ValidateParameters (its inline code is run);
- the meetings stream passes the meeting records DynamoDB's time to live
  removes to the meeting controls function, which deletes their evidence;
- the meeting controls Lambda can list and delete object versions, which
  deleting a meeting does for each of its files;
- the Virtual Participant table has a time to live on ExpiresAfter, and
  createVirtualParticipant writes ExpiresAfter from
  MeetingRecordExpirationInDays, counted from the later of now and the
  scheduled time;
- the summary Lambda is told whether the transcript knowledge base exists;
- a meeting's record and its row in the meetings list are written together by
  createCall with the same ExpiresAfter, and no other meeting write sets it.

The meeting and Virtual Participant writes are the dispatcher's ports
(lma_api.ops), run here offline.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened
from port_evaluate import evaluate, port

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN = REPO_ROOT / "lma-main.yaml"
AI_STACK = REPO_ROOT / "lma-ai-stack" / "deployment" / "lma-ai-stack.yaml"
CREATE_CALL = port("meeting_writes", "create_call_request")
CREATE_VP = port("virtual_participants", "create_vp_request")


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


# ── recordings bucket ───────────────────────────────────────────────────────


def _recordings_rules(main: dict) -> dict:
    rules = main["RecordingsBucket"]["Properties"]["LifecycleConfiguration"]["Rules"]
    return {rule["Id"]: rule for rule in rules}


def test_the_recordings_bucket_is_versioned(main: dict) -> None:
    props = main["RecordingsBucket"]["Properties"]
    assert props["VersioningConfiguration"]["Status"] == "Enabled"


def test_noncurrent_versions_of_every_recordings_object_expire_after_one_day(main: dict) -> None:
    rule = _recordings_rules(main)["ExpireNoncurrentVersions"]
    assert rule["Status"] == "Enabled"
    assert rule["NoncurrentVersionExpiration"] == {"NoncurrentDays": 1}
    # The whole bucket: no prefix, filter or tag narrows the rule.
    for narrowing in ("Prefix", "TagFilters", "ObjectSizeGreaterThan", "ObjectSizeLessThan"):
        assert narrowing not in rule, narrowing


def test_expired_delete_markers_in_the_recordings_bucket_are_removed(main: dict) -> None:
    rule = _recordings_rules(main)["ExpireNoncurrentVersions"]
    assert rule["ExpiredObjectDeleteMarker"] is True
    # S3 refuses ExpiredObjectDeleteMarker alongside an expiry of current objects.
    assert "ExpirationInDays" not in rule and "ExpirationDate" not in rule


def test_the_content_retention_rules_are_unchanged(main: dict) -> None:
    rules = _recordings_rules(main)
    expected = {
        "AudioRetention": {"Ref": "AudioRecordingExpirationInDays"},
        "VideoRetention": {"Ref": "AudioRecordingExpirationInDays"},
        "TranscriptRetention": {"Ref": "TranscriptionExpirationInDays"},
        "VideoKeyframeRetention": {"Ref": "TranscriptionExpirationInDays"},
        "ChatAttachmentRetention": {"Ref": "TranscriptionExpirationInDays"},
        "VideoChunkCleanup": 1,
        "PendingUploadCleanup": 7,
    }
    for rule_id, days in expected.items():
        assert rules[rule_id]["ExpirationInDays"] == days, rule_id


# ── logging bucket ──────────────────────────────────────────────────────────


def _logging_rules(main: dict) -> dict:
    rules = main["LoggingBucket"]["Properties"]["LifecycleConfiguration"]["Rules"]
    return {rule["Id"]: rule for rule in rules}


def test_the_logging_bucket_expires_access_logs_after_180_days(main: dict) -> None:
    assert main["LoggingBucket"]["Properties"]["VersioningConfiguration"]["Status"] == "Enabled"
    rule = _logging_rules(main)["DeleteOldLogs"]
    assert rule["Status"] == "Enabled"
    assert rule["ExpirationInDays"] == 180


def test_noncurrent_log_versions_and_expired_delete_markers_are_removed(main: dict) -> None:
    rule = _logging_rules(main)["ExpireNoncurrentVersions"]
    assert rule["Status"] == "Enabled"
    assert rule["NoncurrentVersionExpiration"] == {"NoncurrentDays": 1}
    assert rule["ExpiredObjectDeleteMarker"] is True
    # S3 refuses ExpiredObjectDeleteMarker alongside an expiry of current objects.
    assert "ExpirationInDays" not in rule and "ExpirationDate" not in rule
    for narrowing in ("Prefix", "TagFilters", "ObjectSizeGreaterThan", "ObjectSizeLessThan"):
        assert narrowing not in rule, narrowing


BUCKET_TEMPLATES = (
    MAIN,
    AI_STACK,
    REPO_ROOT / "lma-asr-microvm-stack" / "template.yaml",
)


@pytest.mark.parametrize(
    "path", BUCKET_TEMPLATES, ids=lambda p: p.relative_to(REPO_ROOT).as_posix()
)
def test_versioned_buckets_whose_objects_expire_also_expire_noncurrent_versions(path: Path) -> None:
    """In a versioned bucket an expiry only hides the object behind a delete
    marker; without a noncurrent rule the data itself is kept."""
    for logical_id, resource in _resources(path).items():
        if not isinstance(resource, dict) or resource.get("Type") != "AWS::S3::Bucket":
            continue
        props = resource.get("Properties") or {}
        if (props.get("VersioningConfiguration") or {}).get("Status") != "Enabled":
            continue
        rules = (props.get("LifecycleConfiguration") or {}).get("Rules") or []
        if not any("ExpirationInDays" in r or "ExpirationDate" in r for r in rules):
            continue
        assert any(
            "NoncurrentVersionExpiration" in r or "NoncurrentVersionExpirationInDays" in r
            for r in rules
            if not set(r) & {"Prefix", "TagFilters"}
        ), f"{logical_id} expires objects but keeps their noncurrent versions"


def _validate_parameters_module(monkeypatch, function: str = "ValidateParametersFunction"):
    """A main-template function's inline code, run with cfnresponse replaced."""
    import sys
    import types

    sent = []
    cfnresponse = types.ModuleType("cfnresponse")
    cfnresponse.SUCCESS, cfnresponse.FAILED = "SUCCESS", "FAILED"
    cfnresponse.send = lambda event, context, status, data, reason=None: sent.append((status, data))
    monkeypatch.setitem(sys.modules, "cfnresponse", cfnresponse)
    main = _resources(MAIN)
    module = types.ModuleType("validate_parameters")
    exec(main[function]["Properties"]["InlineCode"], module.__dict__)  # noqa: S102
    return module, sent


def test_the_evidence_backstop_is_computed_from_the_meeting_record_retention(main: dict) -> None:
    rule = _recordings_rules(main)["ConsentEvidenceRetention"]
    assert rule["Prefix"] == "lma-consent-evidence/"
    assert rule["ExpirationInDays"] == {
        "Fn::GetAtt": "ValidateParameters.ConsentEvidenceBackstopDays"
    }
    props = main["ValidateParameters"]["Properties"]
    assert props["MeetingRecordExpirationInDays"] == {"Ref": "MeetingRecordExpirationInDays"}


@pytest.mark.parametrize("days", ["0.1", "0.5", "1", "1.01", "30", "90", "90.5", "365", "3650"])
def test_the_evidence_backstop_never_expires_images_before_their_record(
    monkeypatch, days: str
) -> None:
    module, _ = _validate_parameters_module(monkeypatch)
    backstop = module.evidence_backstop_days(days)
    # Whole days, as a lifecycle rule requires, and longer than the record is
    # kept, with time left for DynamoDB to remove the expired record.
    assert isinstance(backstop, int)
    assert backstop >= float(days) + module.EVIDENCE_BACKSTOP_MARGIN_DAYS
    # The documented margin (docs/meeting-consent.md, CHANGELOG): changing it is
    # a reviewed edit of the docs as well.
    assert module.EVIDENCE_BACKSTOP_MARGIN_DAYS == 14


def _model_checks(monkeypatch, module) -> list:
    checked = []
    monkeypatch.setattr(module, "is_model_available", lambda model: checked.append(model) or False)
    return checked


def test_a_retention_only_update_does_not_check_the_models_again(monkeypatch) -> None:
    module, sent = _validate_parameters_module(monkeypatch)
    checked = _model_checks(monkeypatch, module)
    models = {"ModelValidation": "true", "BedrockModelIds": ["m1"]}
    module.handler(
        {
            "RequestType": "Update",
            "ResourceProperties": {**models, "MeetingRecordExpirationInDays": "30"},
            # As the first update after this change sends it: no backstop property yet.
            "OldResourceProperties": dict(models),
        },
        None,
    )
    assert checked == []
    assert sent == [("SUCCESS", {"ConsentEvidenceBackstopDays": "44"})]


@pytest.mark.parametrize(
    "request_type, old",
    [
        ("Create", None),
        ("Update", {"ModelValidation": "false", "BedrockModelIds": ["m1"]}),
        ("Update", {"ModelValidation": "true", "BedrockModelIds": ["m0"]}),
    ],
)
def test_model_checks_run_on_create_and_when_the_models_change(
    monkeypatch, request_type, old
) -> None:
    module, sent = _validate_parameters_module(monkeypatch)
    checked = _model_checks(monkeypatch, module)
    event = {
        "RequestType": request_type,
        "ResourceProperties": {
            "ModelValidation": "true",
            "BedrockModelIds": ["m1"],
            "MeetingRecordExpirationInDays": "30",
        },
    }
    if old is not None:
        event["OldResourceProperties"] = old
    module.handler(event, None)
    assert checked == ["m1"]
    assert sent[0][0] == "FAILED"


@pytest.mark.parametrize("request_type", ["Create", "Update"])
def test_validate_parameters_returns_the_evidence_backstop(monkeypatch, request_type: str) -> None:
    module, sent = _validate_parameters_module(monkeypatch)
    event = {
        "RequestType": request_type,
        "ResourceProperties": {"ModelValidation": "false", "MeetingRecordExpirationInDays": "0.5"},
    }
    module.handler(event, None)
    assert sent == [
        ("SUCCESS", {"ConsentEvidenceBackstopDays": str(1 + module.EVIDENCE_BACKSTOP_MARGIN_DAYS)})
    ]


def test_the_stack_name_check_answers_with_no_attributes(monkeypatch) -> None:
    """Only ValidateParameters returns the backstop; the other custom resource is as it was."""
    module, sent = _validate_parameters_module(monkeypatch, "StacknameCheckFunction")
    event = {
        "RequestType": "Create",
        "ResourceProperties": {"InputString": "LMA", "MaxLength": "25"},
    }
    module.handler(event, None)
    assert sent == [("SUCCESS", {})]


def test_expired_meeting_records_reach_the_meeting_controls_function(ai_stack: dict) -> None:
    """The meetings stream passes the REMOVE records of meeting records DynamoDB's TTL made."""
    mapping = ai_stack["MeetingSharingEventSourceMapping"]["Properties"]
    assert mapping["FunctionName"] == {"Fn::GetAtt": "MeetingControlsResolverFunction.Arn"}
    patterns = [json.loads(f["Pattern"]) for f in mapping["FilterCriteria"]["Filters"]]
    removals = [p for p in patterns if "REMOVE" in p.get("eventName", [])]
    assert removals == [
        {
            "eventName": ["REMOVE"],
            "userIdentity": {"type": ["Service"], "principalId": [{"prefix": "dynamodb."}]},
            "dynamodb": {
                "Keys": {"PK": {"S": [{"prefix": "c#"}]}, "SK": {"S": [{"prefix": "c#"}]}}
            },
        }
    ]
    # NEW_IMAGE: a REMOVE record carries the keys, which name the meeting.
    assert ai_stack["EventSourcingTable"]["Properties"]["StreamSpecification"] == {
        "StreamViewType": "NEW_IMAGE"
    }


def test_meeting_deletion_may_list_and_delete_object_versions(ai_stack: dict) -> None:
    role = ai_stack["MeetingControlsResolverFunctionExecutionRole"]["Properties"]
    actions = {
        action
        for policy in role["Policies"]
        for statement in policy["PolicyDocument"]["Statement"]
        for action in statement["Action"]
        if isinstance(action, str) and action.startswith("s3:")
    }
    assert {"s3:ListBucketVersions", "s3:DeleteObjectVersion"} <= actions


def _statements(role: dict) -> list:
    return [
        statement
        for policy in role["Properties"]["Policies"]
        for statement in policy["PolicyDocument"]["Statement"]
    ]


def test_meeting_deletion_asks_the_transcript_deletion_function_to_clear_the_knowledge_base(
    ai_stack: dict,
) -> None:
    function = ai_stack["MeetingControlsResolverFunction"]["Properties"]
    variables = function["Environment"]["Variables"]
    assert variables["TRANSCRIPT_KB_ID"] == {"Ref": "BedrockKnowledgeBaseID"}
    target = {"Fn::GetAtt": "TranscriptDeletionFunction.Arn"}
    assert variables["TRANSCRIPT_DELETION_FUNCTION_ARN"] == target
    invokes = [
        s
        for s in _statements(ai_stack["MeetingControlsResolverFunctionExecutionRole"])
        if "lambda:InvokeFunction" in s["Action"]
    ]
    # That one function, and nothing else.
    assert invokes == [{"Effect": "Allow", "Action": ["lambda:InvokeFunction"], "Resource": target}]


def test_the_transcript_deletion_function_may_remove_knowledge_base_documents(
    ai_stack: dict,
) -> None:
    """DeleteKnowledgeBaseDocuments is authorized as StartIngestionJob as well (measured)."""
    role = ai_stack["TranscriptDeletionFunctionExecutionRole"]["Properties"]
    (statement,) = [
        s
        for policy in role["Policies"]
        if isinstance(policy, dict) and "Fn::If" in policy
        for s in policy["Fn::If"][1]["PolicyDocument"]["Statement"]
    ]
    assert statement["Action"] == [
        "bedrock:ListDataSources",
        "bedrock:GetDataSource",
        "bedrock:DeleteKnowledgeBaseDocuments",
        "bedrock:StartIngestionJob",
    ]
    assert statement["Resource"] == {
        "Fn::Sub": "arn:${AWS::Partition}:bedrock:${AWS::Region}:${AWS::AccountId}"
        ":knowledge-base/${BedrockKnowledgeBaseID}"
    }


def test_meeting_deletion_may_query_only_the_index_of_consents_given_in_advance(
    ai_stack: dict,
) -> None:
    resources = [
        s["Resource"]
        for s in _statements(ai_stack["MeetingControlsResolverFunctionExecutionRole"])
        if "dynamodb:Query" in s["Action"]
    ]
    indexes = [r for r in resources if "/index/" in json.dumps(r)]
    assert indexes == [{"Fn::Sub": "${EventSourcingTable.Arn}/index/TypeDateIndex"}]


# ── Virtual Participant records ─────────────────────────────────────────────


def test_the_virtual_participant_table_expires_rows_on_expires_after(ai_stack: dict) -> None:
    props = ai_stack["VirtualParticipantTable"]["Properties"]
    assert props["TimeToLiveSpecification"] == {"AttributeName": "ExpiresAfter", "Enabled": True}


@pytest.mark.parametrize("days", ["90", "0.5"])
def test_a_new_virtual_participant_row_is_given_the_meeting_records_retention(days: str) -> None:
    """Counted from the later of now and the scheduled time."""
    retention = int(float(days) * 86400)
    scheduled = int(time.time()) + 400 * 86400
    for args, expires_from in (
        ({"meetingName": "m", "meetingPlatform": "ZOOM", "meetingId": "1", "status": "X"}, None),
        (
            {
                "meetingName": "m",
                "meetingPlatform": "ZOOM",
                "meetingId": "1",
                "status": "SCHEDULED",
                "meetingTime": scheduled,
            },
            scheduled,
        ),
    ):
        context = {
            "arguments": {"input": args},
            "identity": {"username": "owner@example.com", "sub": "s"},
        }
        before = int(time.time())
        result = evaluate(CREATE_VP, context, env={"MeetingRecordExpirationInDays": days})
        assert "error" not in result, result.get("error")
        stored = json.loads(result["evaluationResult"])["attributeValues"]["ExpiresAfter"]
        expires = int(stored["N"])
        if expires_from is None:
            assert before + retention <= expires <= int(time.time()) + retention + 5
        else:
            assert expires == expires_from + retention


# ── the summary's knowledge-base copy ───────────────────────────────────────


def test_the_summary_lambda_is_told_whether_there_is_a_transcript_knowledge_base(
    ai_stack: dict,
) -> None:
    variables = ai_stack["BedrockSummaryLambda"]["Properties"]["Environment"]["Variables"]
    assert variables["TRANSCRIPT_KB_ID"] == {"Ref": "BedrockKnowledgeBaseID"}


# ── a meeting's record and its row in the meetings list ─────────────────────
#
# The meetings list reads the list rows (cls#<date>#s#<shard>) and then the
# records (c#<CallId>). A list row that outlived its record would be listed
# with nothing behind it, so the two are written together and expire together.

SCHEMA = REPO_ROOT / "lma-ai-stack" / "source" / "api" / "schema.graphql"


def test_the_meetings_table_expires_items_on_expires_after(ai_stack: dict) -> None:
    props = ai_stack["EventSourcingTable"]["Properties"]
    assert props["TimeToLiveSpecification"] == {"AttributeName": "ExpiresAfter", "Enabled": True}
    # The list index carries the expiry with the row.
    [index] = props["GlobalSecondaryIndexes"]
    assert "ExpiresAfter" in index["Projection"]["NonKeyAttributes"]


def test_only_create_call_sets_a_meetings_expiry() -> None:
    """No later write can move the record's ExpiresAfter away from its list row's.

    The meeting's update mutations write each field of their input onto the
    record (updateCall.request.vtl), so an input type that declared ExpiresAfter
    would let one change the record's expiry and not the list row's. The inputs
    that declare it are createCall's and those of items in other partitions.
    """
    schema = SCHEMA.read_text(encoding="utf-8")
    declaring = set()
    for match in re.finditer(r"^input (\w+) \{(.*?)^\}", schema, re.MULTILINE | re.DOTALL):
        if re.search(r"^\s*ExpiresAfter\s*:", match.group(2), re.MULTILINE):
            declaring.add(match.group(1))
    assert declaring == {
        "CreateCallInput",
        "AddTranscriptSegmentInput",
        "AddVideoKeyframeInput",
        "AddChatAttachmentInput",
        "PublishMeetingNotificationInput",
    }, "an input type that writes a meeting record must not set ExpiresAfter"


def test_a_meetings_record_and_its_list_row_get_the_same_expiry() -> None:
    """One transaction writes both items, with the same ExpiresAfter."""
    expires = int(time.time()) + 90 * 86400
    context = {
        "arguments": {
            "input": {
                "CallId": "m 1",
                "CreatedAt": "2026-11-29T13:05:00.000Z",
                "ExpiresAfter": expires,
                "Owner": "owner@example.com",
            }
        },
        "identity": {"username": "owner@example.com", "sub": "s"},
    }
    result = evaluate(CREATE_CALL, context, env={"EventSourcingTable": "meetings"})
    assert "error" not in result, result.get("error")
    request = json.loads(result["evaluationResult"])
    assert request["operation"] == "TransactWriteItems"
    record, listed, name_row = request["transactItems"]
    assert record["key"] == {"PK": {"S": "c#m 1"}, "SK": {"S": "c#m 1"}}
    assert listed["key"] == {
        "PK": {"S": "cls#2026-11-29#s#03"},
        "SK": {"S": "ts#2026-11-29T13:05:00.000Z#id#m 1"},
    }
    assert int(record["attributeValues"]["ExpiresAfter"]["N"]) == expires
    assert int(listed["attributeValues"]["ExpiresAfter"]["N"]) == expires
    # The row that holds the meeting's file name, when it is the first to hold it.
    assert int(name_row["update"]["expressionValues"][":expiresAfter"]["N"]) == expires


# ── deleteCall and shareCall: the record and its own list row ───────────────

# The writes of a meeting's row in the meetings list from the ListPK/ListSK they
# are given.
LIST_ROW_WRITES = {"deleteCall": "delete_call_request", "shareCall": "share_call_request"}
LIST_ROW_CONDITION = "attribute_not_exists(#PK) OR #CallId = :callId"


def _evaluate(module: str, name: str, call_input: dict) -> dict:
    context = {"arguments": {"input": call_input}, "identity": {"sub": "s"}}
    return evaluate(port(module, name), context, env={"EventSourcingTable": "meetings"})


def test_deletecall_deletes_the_record_and_its_own_list_row() -> None:
    list_key = {"ListPK": "cls#2026-11-29#s#03", "ListSK": "ts#2026-11-29T13:05:00.000Z#id#m 1"}
    result = _evaluate("meeting_writes", "delete_call_request", {"CallId": "m 1", **list_key})
    assert "error" not in result, result.get("error")
    record, listed = json.loads(result["evaluationResult"])["transactItems"]
    assert record["key"] == {"PK": {"S": "c#m 1"}, "SK": {"S": "c#m 1"}}
    assert "condition" not in record
    assert listed["key"] == {"PK": {"S": list_key["ListPK"]}, "SK": {"S": list_key["ListSK"]}}
    assert listed["condition"] == {
        "expression": LIST_ROW_CONDITION,
        "expressionNames": {"#PK": "PK", "#CallId": "CallId"},
        "expressionValues": {":callId": {"S": "m 1"}},
    }


def test_sharecall_shares_the_record_and_its_own_list_row() -> None:
    list_key = {"ListPK": "cls#2026-11-29#s#03", "ListSK": "ts#2026-11-29T13:05:00.000Z#id#m 1"}
    call_input = {"CallId": "m 1", **list_key, "SharedWith": ["ana@example.com"]}
    result = _evaluate("meeting_writes", "share_call_request", call_input)
    assert "error" not in result, result.get("error")
    record, listed = json.loads(result["evaluationResult"])["transactItems"]
    assert record["key"] == {"PK": {"S": "c#m 1"}, "SK": {"S": "c#m 1"}}
    assert listed["key"] == {"PK": {"S": list_key["ListPK"]}, "SK": {"S": list_key["ListSK"]}}
    assert listed["condition"]["expression"] == LIST_ROW_CONDITION
    assert listed["condition"]["expressionValues"] == {":callId": {"S": "m 1"}}


@pytest.mark.parametrize("field", sorted(LIST_ROW_WRITES))
@pytest.mark.parametrize(
    "list_key",
    [
        {"ListPK": "cls#2026-11-29#s#03", "ListSK": "ts#2026-11-29T13:05:00.000Z#id#m 2"},
        {"ListPK": "c#m 1", "ListSK": "c#m 1"},
        {"ListPK": "cls#2026-11-29#s#03", "ListSK": "m 1"},
        {"ListPK": "trs#m 1", "ListSK": "ts#2026-11-29T13:05:00.000Z#id#m 1"},
        {"ListPK": "", "ListSK": ""},
    ],
)
def test_list_keys_that_are_not_the_meetings_row_are_refused(field: str, list_key: dict) -> None:
    result = _evaluate("meeting_writes", LIST_ROW_WRITES[field], {"CallId": "m 1", **list_key})
    assert result.get("error"), result.get("evaluationResult")
    assert "meetings list" in result["error"]["message"]


# ── transcript segment writes ───────────────────────────────────────────────

SEGMENT_WRITES = ("delete_transcript_segment_request", "share_transcript_segment_request")


@pytest.mark.parametrize("name", SEGMENT_WRITES)
def test_a_transcript_segment_is_written_by_its_key(name: str) -> None:
    key = {"PK": "trs#m 1", "SK": "ts#2026-11-29T13:05:00.000Z#id#seg-1"}
    result = _evaluate("segment_writes", name, {**key, "SharedWith": "[ana@example.com]"})
    assert "error" not in result, result.get("error")
    assert json.loads(result["evaluationResult"])["key"] == {
        "PK": {"S": key["PK"]},
        "SK": {"S": key["SK"]},
    }


@pytest.mark.parametrize("name", SEGMENT_WRITES)
@pytest.mark.parametrize("pk", ["c#m 1", "cls#2026-11-29#s#03", "kf#m 1", ""])
def test_a_segment_key_outside_a_transcript_is_refused(name: str, pk: str) -> None:
    result = _evaluate("segment_writes", name, {"PK": pk, "SK": "x", "SharedWith": "[]"})
    assert result.get("error"), result.get("evaluationResult")
    assert "transcript" in result["error"]["message"]
