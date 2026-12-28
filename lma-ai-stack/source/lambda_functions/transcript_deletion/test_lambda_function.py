#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Unit tests for the transcript deletion function.

DynamoDB, S3, EventBridge Scheduler and the knowledge base are in-memory fakes,
so the handler runs end to end without AWS.
"""

import json
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

FUNCTION_DIR = Path(__file__).resolve().parent
LAYER = FUNCTION_DIR.parents[1] / "lambda_layers" / "configuration_layer"
for path in (str(FUNCTION_DIR), str(LAYER)):
    if path not in sys.path:
        sys.path.insert(0, path)

import lambda_function as lf  # noqa: E402

CALL_ID = "Weekly sync - 2026-11-02-09:00:00.000"
BUCKET = "recordings"
FUNCTION_ARN = "arn:aws:lambda:us-east-1:123456789012:function:stack-TranscriptDeletion"
CONTEXT = SimpleNamespace(invoked_function_arn=FUNCTION_ARN)


def _conflict(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "Operation")


class FakeTable:
    """The event sourcing table: items by (PK, SK), queried two items a page."""

    PAGE = 2

    def __init__(self):
        self.items = {}

    def put(self, **item):
        self.items[(item["PK"], item["SK"])] = dict(item)

    def query(self, KeyConditionExpression, ExclusiveStartKey=None, **_):
        partition = KeyConditionExpression.get_expression()["values"][1]
        keys = sorted(k for k in self.items if k[0] == partition)
        if ExclusiveStartKey:
            keys = [k for k in keys if k > (ExclusiveStartKey["PK"], ExclusiveStartKey["SK"])]
        page = keys[: self.PAGE]
        response = {"Items": [dict(self.items[k]) for k in page]}
        if len(keys) > self.PAGE:
            response["LastEvaluatedKey"] = {"PK": page[-1][0], "SK": page[-1][1]}
        return response

    def get_item(self, Key, **_):
        item = self.items.get((Key["PK"], Key["SK"]))
        return {"Item": dict(item)} if item else {}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, **kwargs):
        item = self.items.get((Key["PK"], Key["SK"]))
        if item is None:
            raise _conflict("ConditionalCheckFailedException")
        values = ExpressionAttributeValues
        if UpdateExpression == "REMOVE TranscriptDeletionScheduledFor":
            if (
                "TranscriptDeletedAt" in item
                or item.get("Status") != values[":started"]
                or item.get("SessionStartedNumber") != values[":session"]
                or item.get("TranscriptDeletionScheduledFor") != values[":at"]
            ):
                raise _conflict("ConditionalCheckFailedException")
            item.pop("TranscriptDeletionScheduledFor", None)
            return
        if UpdateExpression.startswith("SET Checklist = :checklist"):
            condition = kwargs["ConditionExpression"]
            if "attribute_not_exists(ChecklistVersion)" in condition:
                holds = "ChecklistVersion" not in item
            else:
                holds = item.get("ChecklistVersion") == values[":version"]
            if not holds:
                raise _conflict("ConditionalCheckFailedException")
            item["Checklist"] = values[":checklist"]
            item["ChecklistVersion"] = values[":next"]
            return
        if UpdateExpression.startswith("SET #c.") and UpdateExpression.endswith("#c.#v = :next"):
            consent = item.get("Consent")
            condition = kwargs["ConditionExpression"]
            if "attribute_not_exists(#c.#v)" in condition:
                holds = isinstance(consent, dict) and "Version" not in consent
            else:
                holds = isinstance(consent, dict) and consent.get("Version") == values[":version"]
            if not holds:
                raise _conflict("ConditionalCheckFailedException")
            if ":events" in values:
                consent["Events"] = values[":events"]
            if ":evidence" in values:
                consent["Evidence"] = values[":evidence"]
            consent["Version"] = values[":next"]
            return
        if UpdateExpression.startswith("SET TranscriptDeletionScheduledFor"):
            item["TranscriptDeletionScheduledFor"] = values[":at"]
            return
        if UpdateExpression == "SET #links = :links":
            item[kwargs["ExpressionAttributeNames"]["#links"]] = values[":links"]
            return
        item.setdefault("TranscriptDeletedAt", values[":now"])
        item.setdefault("TranscriptDeletionTrigger", values[":trigger"])
        item.setdefault("TranscriptDeletionScope", values[":scope"])
        item["TranscriptDeletionLastRunAt"] = values[":now"]
        item["TranscriptSegmentsDeleted"] = (
            item.get("TranscriptSegmentsDeleted", 0) + values[":segments"]
        )
        item["TranscriptFilesDeleted"] = item.get("TranscriptFilesDeleted", 0) + values[":files"]
        item.pop("IssuesDetected", None)
        item.pop("TranscriptDeletionScheduledFor", None)

    def batch_writer(self):
        table = self

        class _Writer:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def delete_item(self, Key):
                table.items.pop((Key["PK"], Key["SK"]), None)

        return _Writer()


class FakeS3:
    """A versioned bucket: each key holds a list of version ids."""

    def __init__(self):
        self.versions = {}
        self.fail_deletes = False

    def put(self, key, count=1):
        self.versions.setdefault(key, []).extend(f"v{n}" for n in range(count))

    def get_paginator(self, _name):
        s3 = self

        class _Paginator:
            def paginate(self, Bucket, Prefix):
                assert Bucket == BUCKET
                entries = [
                    {"Key": key, "VersionId": version}
                    for key, versions in s3.versions.items()
                    if key.startswith(Prefix)
                    for version in versions
                ]
                yield {"Versions": entries}

        return _Paginator()

    def delete_objects(self, Bucket, Delete):
        assert Bucket == BUCKET
        if self.fail_deletes:
            return {"Errors": [{"Code": "AccessDenied", "Message": "denied"}]}
        for entry in Delete["Objects"]:
            versions = self.versions.get(entry["Key"], [])
            if entry["VersionId"] in versions:
                versions.remove(entry["VersionId"])
            if not versions:
                self.versions.pop(entry["Key"], None)
        return {}


class FakeScheduler:
    def __init__(self):
        self.schedules = {}

    def create_schedule(self, **definition):
        if definition["Name"] in self.schedules:
            raise _conflict("ConflictException")
        self.schedules[definition["Name"]] = definition

    def update_schedule(self, **definition):
        self.schedules[definition["Name"]] = definition

    def delete_schedule(self, Name, GroupName):
        if Name not in self.schedules:
            raise _conflict("ResourceNotFoundException")
        del self.schedules[Name]


class FakeKnowledgeBase:
    def __init__(self):
        self.deleted = []

    def list_data_sources(self, **_):
        return {"dataSourceSummaries": [{"dataSourceId": "DS1"}, {"dataSourceId": "WEB"}]}

    def get_data_source(self, knowledgeBaseId, dataSourceId):
        kind = "S3" if dataSourceId == "DS1" else "WEB"
        return {"dataSource": {"dataSourceConfiguration": {"type": kind}}}

    def delete_knowledge_base_documents(self, knowledgeBaseId, dataSourceId, documentIdentifiers):
        self.deleted.append((knowledgeBaseId, dataSourceId, documentIdentifiers))


@pytest.fixture
def aws(monkeypatch):
    table, s3, scheduler, kb = FakeTable(), FakeS3(), FakeScheduler(), FakeKnowledgeBase()
    monkeypatch.setattr(
        lf, "_clients", {"table": table, "s3": s3, "scheduler": scheduler, "bedrock-agent": kb}
    )
    monkeypatch.setattr(lf, "RECORDINGS_BUCKET", BUCKET)
    monkeypatch.setattr(lf, "TRANSCRIPT_KB_ID", "KB12345678")
    monkeypatch.setattr(lf, "SCHEDULE_GROUP_NAME", "stack-TranscriptDeletion")
    monkeypatch.setattr(lf, "SCHEDULER_ROLE_ARN", "arn:aws:iam::123456789012:role/scheduler")
    monkeypatch.setattr(lf, "DEAD_LETTER_QUEUE_ARN", "arn:aws:sqs:us-east-1:123456789012:dlq")
    monkeypatch.setattr(lf, "IS_TRANSCRIPT_SUMMARY_ENABLED", True)
    table.put(PK=f"c#{CALL_ID}", SK=f"c#{CALL_ID}", IssuesDetected="quoted words", Agenda="1. Plan")
    for n in range(5):
        table.put(PK=f"trs#{CALL_ID}", SK=f"s#{n}", Channel="CALLER", Transcript=f"said {n}")
    table.put(PK=f"trs#{CALL_ID}", SK="s#answer", Channel="AGENT_ASSISTANT", Transcript="answer")
    # A category marker, as earlier versions wrote them; deleted like any other item.
    table.put(PK=f"trs#{CALL_ID}", SK="s#category", Channel="CATEGORY_MATCH", Transcript="Pricing")
    table.put(PK="trs#another-meeting", SK="s#0", Channel="CALLER", Transcript="kept")
    name = lf.posixify_filename(CALL_ID)
    s3.put(f"lma-transcripts/{name}-TRANSCRIPT.txt", count=3)
    s3.put(f"lma-transcripts/{name}-TRANSCRIPT.txt.metadata.json")
    s3.put(f"lma-transcripts/{name}-SUMMARY.txt")
    s3.put(f"lma-transcripts/{CALL_ID}.transcribe.json")
    return SimpleNamespace(table=table, s3=s3, scheduler=scheduler, kb=kb)


def _set_delay(monkeypatch, minutes):
    monkeypatch.setattr(lf, "current_delay", lambda: minutes)


def _meeting(aws):
    return aws.table.items[(f"c#{CALL_ID}", f"c#{CALL_ID}")]


def _scheduled_at(aws) -> datetime:
    (definition,) = aws.scheduler.schedules.values()
    expression = definition["ScheduleExpression"]
    return datetime.strptime(expression, "at(%Y-%m-%dT%H:%M:%S)").replace(tzinfo=timezone.utc)


def _minutes_from_now(moment: datetime) -> float:
    return (moment - datetime.now(timezone.utc)).total_seconds() / 60


# ── what is deleted ─────────────────────────────────────────────────────────


def test_deletes_every_transcript_item_across_pages(aws):
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    remaining = sorted(sk for pk, sk in aws.table.items if pk == f"trs#{CALL_ID}")
    assert remaining == []
    assert outcome["segmentsDeleted"] == 7


def test_leaves_other_meetings_transcripts_alone(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert ("trs#another-meeting", "s#0") in aws.table.items


def test_deletes_every_version_of_each_transcript_file_and_keeps_the_summary(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    name = lf.posixify_filename(CALL_ID)
    assert sorted(aws.s3.versions) == [f"lma-transcripts/{name}-SUMMARY.txt"]


def test_removes_the_transcript_files_from_the_knowledge_base(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    ((kb_id, data_source, documents),) = aws.kb.deleted
    uris = sorted(document["s3"]["uri"] for document in documents)
    name = lf.posixify_filename(CALL_ID)
    assert (kb_id, data_source) == ("KB12345678", "DS1")
    assert uris == [
        f"s3://{BUCKET}/lma-transcripts/{CALL_ID}.transcribe.json",
        f"s3://{BUCKET}/lma-transcripts/{name}-TRANSCRIPT.txt",
    ]


def test_a_knowledge_base_failure_does_not_fail_the_deletion(aws):
    def refuse(**_):
        raise _conflict("ValidationException")

    aws.kb.delete_knowledge_base_documents = refuse
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert outcome["action"] == "deleted"
    assert "TranscriptDeletedAt" in _meeting(aws)


def _syncing_error() -> ClientError:
    """What DeleteKnowledgeBaseDocuments answers while a sync of the data source runs."""
    return ClientError(
        {
            "Error": {
                "Code": "ValidationException",
                "Message": "There is at least one running ingestion job for this data source",
            }
        },
        "DeleteKnowledgeBaseDocuments",
    )


def _syncing_for(aws, monkeypatch, refusals):
    """The knowledge base refuses ``refusals`` times as syncing, then takes the removal."""
    waits = []
    monkeypatch.setattr(lf.time, "sleep", waits.append)
    taken = aws.kb.delete_knowledge_base_documents
    left = [refusals]

    def syncing(**kwargs):
        if left[0] is None or left[0] > 0:
            if left[0] is not None:
                left[0] -= 1
            raise _syncing_error()
        return taken(**kwargs)

    aws.kb.delete_knowledge_base_documents = syncing
    return waits


def test_a_running_sync_is_waited_out_and_the_entries_removed(aws, monkeypatch):
    waits = _syncing_for(aws, monkeypatch, refusals=2)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert len(aws.kb.deleted) == 1
    assert waits == list(lf.KNOWLEDGE_BASE_BUSY_WAITS[:2])


def test_a_sync_still_running_after_the_wait_does_not_fail_the_transcript_deletion(
    aws, monkeypatch
):
    waits = _syncing_for(aws, monkeypatch, refusals=None)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    # The transcript is deleted and recorded; the check once more after it,
    # scheduled as usual, removes the entries.
    assert outcome["action"] == "deleted"
    assert "TranscriptDeletedAt" in _meeting(aws)
    assert aws.kb.deleted == []
    # The shorter wait: the run shares its timeout with the other steps.
    assert waits == list(lf.KNOWLEDGE_BASE_SHORT_WAITS)
    assert any(
        json.loads(d["Target"]["Input"]).get("Sweep") for d in aws.scheduler.schedules.values()
    )


def test_the_check_once_more_removes_entries_whose_files_are_already_gone(aws):
    name = lf.posixify_filename(CALL_ID)
    for key in list(aws.s3.versions):
        del aws.s3.versions[key]
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled", "Sweep": True}, CONTEXT)
    ((_kb, _source, documents),) = aws.kb.deleted
    assert f"s3://{BUCKET}/lma-transcripts/{name}-TRANSCRIPT.txt" in {
        d["s3"]["uri"] for d in documents
    }


# ── a deleted meeting ───────────────────────────────────────────────────────


def test_a_deleted_meeting_has_its_transcript_and_summary_entries_removed(aws, monkeypatch):
    monkeypatch.setattr(lf, "current_delay", lambda: pytest.fail("no setting is read"))
    before = {key: dict(item) for key, item in aws.table.items.items()}
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)
    assert outcome == {"action": "removed-from-knowledge-base", "dataSources": 1}
    ((kb_id, data_source, documents),) = aws.kb.deleted
    name = lf.posixify_filename(CALL_ID)
    assert (kb_id, data_source) == ("KB12345678", "DS1")
    assert sorted(d["s3"]["uri"] for d in documents) == [
        f"s3://{BUCKET}/lma-transcripts/{CALL_ID}.transcribe.json",
        f"s3://{BUCKET}/lma-transcripts/{name}-SUMMARY.txt",
        f"s3://{BUCKET}/lma-transcripts/{name}-TRANSCRIPT.txt",
    ]
    # Nothing else: no record written, no file deleted, no schedule made.
    assert aws.table.items == before
    assert aws.scheduler.schedules == {}
    assert f"lma-transcripts/{name}-SUMMARY.txt" in aws.s3.versions


def test_a_deleted_meeting_is_tried_again_while_the_knowledge_base_keeps_syncing(aws, monkeypatch):
    _syncing_for(aws, monkeypatch, refusals=None)
    with pytest.raises(lf.KnowledgeBaseBusy):
        lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)


def test_a_deleted_meeting_waits_the_longer_wait_before_it_is_tried_again(aws, monkeypatch):
    waits = _syncing_for(aws, monkeypatch, refusals=None)
    with pytest.raises(lf.KnowledgeBaseBusy):
        lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)
    assert waits == list(lf.KNOWLEDGE_BASE_BUSY_WAITS)


def test_a_deleted_meeting_whose_removal_is_refused_is_tried_again(aws):
    def refuse(**_):
        raise _conflict("AccessDeniedException")

    aws.kb.delete_knowledge_base_documents = refuse
    with pytest.raises(lf.KnowledgeBaseRemovalFailed):
        lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)


def test_a_deleted_meeting_is_tried_again_when_the_data_sources_cannot_be_listed(aws):
    def refuse(**_):
        raise _conflict("ThrottlingException")

    aws.kb.list_data_sources = refuse
    with pytest.raises(ClientError):
        lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)


def test_a_deleted_meeting_waits_out_a_sync(aws, monkeypatch):
    _syncing_for(aws, monkeypatch, refusals=1)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)
    assert outcome["dataSources"] == 1 and len(aws.kb.deleted) == 1


def test_a_deleted_meeting_on_a_deployment_without_a_knowledge_base_removes_nothing(
    aws, monkeypatch
):
    monkeypatch.setattr(lf, "TRANSCRIPT_KB_ID", "")
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "meeting-deleted"}, CONTEXT)
    assert outcome["dataSources"] == 0 and aws.kb.deleted == []


CHECKLIST = [
    {
        "ItemId": "q1",
        "Text": "Who owns the budget?",
        "Kind": "question",
        "Status": "covered",
        "StatusSource": "assistant",
        "Evidence": [
            {"SegmentId": "s1", "StartTime": 64.5, "Quote": "Dana owns it"},
            {"SegmentId": "s2", "StartTime": 70, "Quote": None},
        ],
        "Note": "Agreed",
    },
    {"ItemId": "t1", "Text": "Hiring", "Kind": "topic", "Status": "open", "Evidence": []},
]


def test_deleting_the_transcript_removes_each_checklist_quote_and_keeps_where_it_was(aws):
    _meeting(aws).update(Checklist=CHECKLIST, ChecklistVersion=3)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    meeting = _meeting(aws)
    assert meeting["Checklist"][0]["Evidence"] == [
        {"SegmentId": "s1", "StartTime": 64.5, "Quote": None},
        {"SegmentId": "s2", "StartTime": 70, "Quote": None},
    ]
    # The status, note and the other item are kept; the version moves on, so a
    # checklist write that read the old one is read again.
    assert meeting["Checklist"][0]["Status"] == "covered"
    assert meeting["Checklist"][0]["Note"] == "Agreed"
    assert meeting["Checklist"][1] == CHECKLIST[1]
    assert meeting["ChecklistVersion"] == 4


def test_a_checklist_the_meeting_was_created_with_is_still_stripped(aws):
    _meeting(aws).update(Checklist=CHECKLIST)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert _meeting(aws)["Checklist"][0]["Evidence"][0]["Quote"] is None
    assert _meeting(aws)["ChecklistVersion"] == 1


def _consent_with_links():
    chat_link = {
        "Basis": "platform_identity",
        "PlatformParticipantId": "8:acs:0000-bo",
        "Channel": "REMOTE",
        "Speaker": "Bo Chen (spk_0)",
        "LinkedAt": "2026-11-03T14:06:10Z",
        "LinkedBy": "LMA",
    }
    spoken_link = {
        "Basis": "same_segment",
        "SegmentId": "s1",
        "Channel": "REMOTE",
        "Speaker": "Ana Silva",
        "LinkedAt": "2026-11-03T14:07:10Z",
        "LinkedBy": "LMA",
    }
    return {
        "Mode": "notify",
        "Status": "granted",
        "Version": 7,
        "Events": [
            {
                "ParticipantName": "Bo",
                "Decision": "consent",
                "Source": "chat",
                "SpeakerLink": chat_link,
            },
            {
                "ParticipantName": "Ana",
                "Decision": "consent",
                "Source": "voice",
                "SpeakerLink": spoken_link,
            },
            {"ParticipantName": "Cy", "Decision": "consent", "Source": "chat"},
        ],
    }


def test_deleting_the_transcript_removes_each_consent_platform_id_and_keeps_the_link_s_basis(aws):
    _meeting(aws).update(Consent=_consent_with_links())
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    consent = _meeting(aws)["Consent"]
    assert "8:acs:0000-bo" not in json.dumps(consent)
    assert consent["Events"][0]["SpeakerLink"] == {
        "Basis": "platform_identity",
        "Channel": "REMOTE",
        "Speaker": "Bo Chen (spk_0)",
        "LinkedAt": "2026-11-03T14:06:10Z",
        "LinkedBy": "LMA",
    }
    # A spoken reply's link and an unlinked reply are kept as they were.
    assert consent["Events"][1:] == _consent_with_links()["Events"][1:]
    # The version moves on, so a consent write that read the old record is read again.
    assert consent["Version"] == 8
    assert consent["Status"] == "granted"


def test_deleting_the_transcript_removes_each_reply_message_s_element_and_id(aws):
    record = _consent_with_links()
    message = {
        "Sender": "Bo",
        "Text": "I agree",
        "ReceivedAt": "2026-11-03T14:06:09Z",
        "MessageId": "m-7",
        "PlatformTime": "2:06 PM",
        "SnippetSource": "page",
        "SnippetSha256": "a" * 64,
        "SnippetLength": 900,
        "Snippet": "<div data-message-id='m-7'>Bo I agree</div>",
    }
    record["Evidence"] = [
        {"EvidenceId": "e1", "Kind": "screenshot", "ChatMessage": message},
        {"EvidenceId": "e2", "Kind": "screenshot"},
    ]
    _meeting(aws).update(Consent=record)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    consent = _meeting(aws)["Consent"]
    assert consent["Evidence"][0]["ChatMessage"] == {
        key: value for key, value in message.items() if key not in ("Snippet", "MessageId")
    }
    assert consent["Evidence"][1] == {"EvidenceId": "e2", "Kind": "screenshot"}
    assert "8:acs:0000-bo" not in json.dumps(consent)
    assert consent["Version"] == 8


def test_a_consent_record_with_only_message_elements_is_stripped_of_them(aws):
    record = _consent_with_links()
    record["Events"] = record["Events"][1:]
    record["Evidence"] = [{"ChatMessage": {"Sender": "Bo", "Snippet": "<div/>"}}]
    _meeting(aws).update(Consent=record)
    assert lf.strip_consent_transcript_content(CALL_ID) == 1
    consent = _meeting(aws)["Consent"]
    assert consent["Evidence"] == [{"ChatMessage": {"Sender": "Bo"}}]
    assert consent["Events"] == record["Events"]
    assert consent["Version"] == 8


def test_a_consent_record_without_platform_ids_is_left_alone(aws):
    record = _consent_with_links()
    record["Events"] = record["Events"][1:]
    _meeting(aws).update(Consent=record)
    assert lf.strip_consent_transcript_content(CALL_ID) == 0
    assert _meeting(aws)["Consent"]["Version"] == 7


def test_a_consent_record_that_changes_meanwhile_is_read_again(aws, monkeypatch):
    _meeting(aws).update(Consent=_consent_with_links())
    original = aws.table.update_item
    raced = []

    def update_item(**kwargs):
        if kwargs["UpdateExpression"].startswith("SET #c.#e") and not raced:
            raced.append(True)
            _meeting(aws)["Consent"]["Version"] = 8
        return original(**kwargs)

    monkeypatch.setattr(aws.table, "update_item", update_item)
    assert lf.strip_consent_transcript_content(CALL_ID) == 1
    assert _meeting(aws)["Consent"]["Version"] == 9
    assert "PlatformParticipantId" not in _meeting(aws)["Consent"]["Events"][0]["SpeakerLink"]


def test_a_consent_record_that_never_stops_changing_fails_the_run_so_it_is_retried(
    aws, monkeypatch
):
    _meeting(aws).update(Consent=_consent_with_links())
    original = aws.table.update_item

    def update_item(**kwargs):
        if kwargs["UpdateExpression"].startswith("SET #c.#e"):
            _meeting(aws)["Consent"]["Version"] += 1
        return original(**kwargs)

    monkeypatch.setattr(aws.table, "update_item", update_item)
    with pytest.raises(lf.ConsentTranscriptContentNotRemoved):
        lf.strip_consent_transcript_content(CALL_ID)


def test_a_checklist_that_changes_meanwhile_is_read_again(aws, monkeypatch):
    _meeting(aws).update(Checklist=CHECKLIST, ChecklistVersion=3)
    original = aws.table.update_item
    raced = []

    def update_item(**kwargs):
        if kwargs["UpdateExpression"].startswith("SET Checklist") and not raced:
            raced.append(True)
            _meeting(aws)["ChecklistVersion"] = 4
        return original(**kwargs)

    monkeypatch.setattr(aws.table, "update_item", update_item)
    assert lf.strip_checklist_quotes(CALL_ID) == 1
    assert _meeting(aws)["ChecklistVersion"] == 5
    assert _meeting(aws)["Checklist"][0]["Evidence"][0]["Quote"] is None


def test_a_checklist_that_never_stops_changing_fails_the_run_so_it_is_retried(aws, monkeypatch):
    _meeting(aws).update(Checklist=CHECKLIST, ChecklistVersion=3)
    original = aws.table.update_item

    def update_item(**kwargs):
        if kwargs["UpdateExpression"].startswith("SET Checklist"):
            _meeting(aws)["ChecklistVersion"] += 1
        return original(**kwargs)

    monkeypatch.setattr(aws.table, "update_item", update_item)
    with pytest.raises(lf.ChecklistQuotesNotRemoved):
        lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert _meeting(aws)["Checklist"][0]["Evidence"][0]["Quote"] == "Dana owns it"


def test_a_meeting_without_quotes_is_not_written(aws):
    _meeting(aws).update(Checklist=[CHECKLIST[1]], ChecklistVersion=2)
    assert lf.strip_checklist_quotes(CALL_ID) == 0
    assert _meeting(aws)["ChecklistVersion"] == 2
    del _meeting(aws)["Checklist"]
    assert lf.strip_checklist_quotes(CALL_ID) == 0


def test_stamps_the_meeting_and_keeps_its_other_fields(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    meeting = _meeting(aws)
    assert meeting["TranscriptDeletionTrigger"] == "scheduled"
    assert meeting["TranscriptSegmentsDeleted"] == 7
    assert meeting["TranscriptFilesDeleted"] == 3
    assert "IssuesDetected" not in meeting
    assert meeting["Agenda"] == "1. Plan"


def test_a_second_run_keeps_the_first_deletion_time(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    first = _meeting(aws)["TranscriptDeletedAt"]
    aws.table.put(PK=f"trs#{CALL_ID}", SK="s#late", Channel="CALLER", Transcript="late")
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert _meeting(aws)["TranscriptDeletedAt"] == first
    assert _meeting(aws)["TranscriptSegmentsDeleted"] == 8


def test_a_file_that_cannot_be_deleted_fails_the_invocation_for_a_retry(aws):
    aws.s3.fail_deletes = True
    with pytest.raises(RuntimeError, match="could not delete"):
        lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert "TranscriptDeletedAt" not in _meeting(aws)


def test_a_meeting_with_no_record_still_has_its_transcript_deleted(aws):
    del aws.table.items[(f"c#{CALL_ID}", f"c#{CALL_ID}")]
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert outcome["segmentsDeleted"] == 7


# ── when ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("trigger", ["meeting-ended", "summary-written"])
def test_nothing_happens_while_the_setting_is_off(aws, monkeypatch, trigger):
    _set_delay(monkeypatch, None)
    assert lf.handler({"CallId": CALL_ID, "Trigger": trigger}, CONTEXT) == {"action": "none"}
    assert not aws.scheduler.schedules
    assert len([k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"]) == 7


def test_meeting_end_schedules_the_deletion_after_the_summary_wait_and_the_delay(aws, monkeypatch):
    _set_delay(monkeypatch, 15)
    lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    assert abs(_minutes_from_now(_scheduled_at(aws)) - (lf.SUMMARY_WAIT_MINUTES + 15)) < 1.1
    assert len([k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"]) == 7


def test_meeting_end_without_summaries_counts_the_delay_from_the_end(aws, monkeypatch):
    _set_delay(monkeypatch, 30)
    monkeypatch.setattr(lf, "IS_TRANSCRIPT_SUMMARY_ENABLED", False)
    lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    assert abs(_minutes_from_now(_scheduled_at(aws)) - 30) < 1.1


def test_meeting_end_without_summaries_deletes_immediately_when_asked(aws, monkeypatch):
    _set_delay(monkeypatch, 0)
    monkeypatch.setattr(lf, "IS_TRANSCRIPT_SUMMARY_ENABLED", False)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    assert outcome["action"] == "deleted"


def test_the_summary_moves_the_deletion_earlier(aws, monkeypatch):
    _set_delay(monkeypatch, 15)
    lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)
    assert abs(_minutes_from_now(_scheduled_at(aws)) - 15) < 1.1
    recorded = datetime.fromisoformat(
        _meeting(aws)["TranscriptDeletionScheduledFor"].replace("Z", "+00:00")
    )
    assert abs(_minutes_from_now(recorded) - 15) < 1.1


def test_a_scheduled_deletion_is_never_moved_later(aws, monkeypatch):
    _set_delay(monkeypatch, 15)
    lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    assert outcome["action"] == "unchanged"
    assert abs(_minutes_from_now(_scheduled_at(aws)) - 15) < 1.1


def test_immediately_deletes_on_the_summary_and_sweeps_once_more(aws, monkeypatch):
    _set_delay(monkeypatch, 0)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)
    assert outcome["action"] == "deleted"
    assert abs(_minutes_from_now(_scheduled_at(aws)) - lf.SWEEP_MINUTES) < 1.1


def test_a_scheduled_deletion_runs_even_if_the_setting_was_turned_off(aws, monkeypatch):
    _set_delay(monkeypatch, None)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert outcome["action"] == "deleted"


def test_the_schedule_invokes_this_function_once_and_then_deletes_itself(aws, monkeypatch):
    _set_delay(monkeypatch, 30)
    qualified = SimpleNamespace(invoked_function_arn=FUNCTION_ARN + ":live")
    lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, qualified)
    (definition,) = aws.scheduler.schedules.values()
    assert definition["ActionAfterCompletion"] == "DELETE"
    assert definition["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert definition["Target"]["Arn"] == FUNCTION_ARN
    assert json.loads(definition["Target"]["Input"]) == {"CallId": CALL_ID, "Trigger": "scheduled"}
    assert definition["Target"]["DeadLetterConfig"]["Arn"].endswith(":dlq")


def test_schedule_names_fit_the_scheduler_limits():
    name = lf.schedule_name("x" * 500)
    assert len(name) <= 64
    assert all(c.isalnum() or c in "-_." for c in name)
    assert lf.schedule_name("a") != lf.schedule_name("b")


def test_transcript_file_names_match_the_summary_step():
    assert lf.transcript_file_keys("A b:c-")[0] == "lma-transcripts/A_b_c-TRANSCRIPT.txt"


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"CallId": CALL_ID},
        {"CallId": "", "Trigger": "scheduled"},
        {"CallId": CALL_ID, "Trigger": "x"},
    ],
)
def test_rejects_an_event_without_a_meeting_and_a_known_trigger(event):
    with pytest.raises(ValueError):
        lf.handler(event, CONTEXT)


def test_times_are_written_and_read_in_utc():
    assert lf._iso(datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)) == "2026-11-02T09:00:00.000Z"
    assert lf._parse_iso("2026-11-02T09:00:00.000Z") == datetime(
        2026, 11, 2, 9, 0, tzinfo=timezone.utc
    )
    assert lf._parse_iso("not a time") is None


def test_the_setting_is_read_past_the_cache(monkeypatch):
    """A save on the Configuration page applies to the next meeting to end."""
    calls = []

    class Store:
        def invalidate(self):
            calls.append("invalidate")

    monkeypatch.setattr(lf, "_STORE", Store())
    monkeypatch.setattr(lf, "deletion_delay_minutes", lambda store=None: calls.append("read") or 15)
    assert lf.current_delay() == 15
    assert calls == ["invalidate", "read"]


# ── a rejoined meeting ──────────────────────────────────────────────────────

REOPENED_2 = {"CallId": CALL_ID, "Trigger": "meeting-reopened", "SessionNumber": 2}


def _live_in_session(aws, session=2):
    _meeting(aws).update(Status="STARTED", SessionStartedNumber=session)


def _pending_deletion(aws, monkeypatch, minutes=15):
    _set_delay(monkeypatch, minutes)
    lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    assert aws.scheduler.schedules


def test_a_reopened_meeting_has_its_pending_deletion_cancelled(aws, monkeypatch):
    _pending_deletion(aws, monkeypatch)
    _live_in_session(aws)

    outcome = lf.handler(dict(REOPENED_2), CONTEXT)

    assert outcome == {"action": "cancelled"}
    assert aws.scheduler.schedules == {}
    assert "TranscriptDeletionScheduledFor" not in _meeting(aws)
    assert len([k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"]) == 7


def test_a_cancel_arriving_after_the_session_ended_keeps_the_new_deletion(aws, monkeypatch):
    """The cancel is queued when the session starts, but the session's own END,
    which scheduled the deletion again, was handled first."""
    _live_in_session(aws)
    _meeting(aws)["Status"] = "ENDED"
    _pending_deletion(aws, monkeypatch)
    scheduled = dict(aws.scheduler.schedules)

    outcome = lf.handler(dict(REOPENED_2), CONTEXT)

    assert outcome == {"action": "unchanged"}
    assert aws.scheduler.schedules == scheduled
    assert "TranscriptDeletionScheduledFor" in _meeting(aws)


def test_a_cancel_for_an_earlier_session_changes_nothing(aws, monkeypatch):
    _pending_deletion(aws, monkeypatch)
    _live_in_session(aws, session=3)
    assert lf.handler(dict(REOPENED_2), CONTEXT) == {"action": "unchanged"}
    assert aws.scheduler.schedules


def test_a_reopen_with_the_setting_off_keeps_the_pending_deletion(aws, monkeypatch):
    """Nothing would schedule it again, and participants may have been told."""
    _pending_deletion(aws, monkeypatch)
    _live_in_session(aws)
    _set_delay(monkeypatch, None)

    outcome = lf.handler(dict(REOPENED_2), CONTEXT)

    assert outcome["action"] == "kept"
    assert aws.scheduler.schedules
    assert "TranscriptDeletionScheduledFor" in _meeting(aws)


def test_a_reopen_with_nothing_pending_changes_nothing(aws, monkeypatch):
    _set_delay(monkeypatch, 15)
    _live_in_session(aws)
    assert lf.handler(dict(REOPENED_2), CONTEXT) == {"action": "none"}


def test_a_reopen_after_the_transcript_was_deleted_reports_the_deletion(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    outcome = lf.handler(dict(REOPENED_2), CONTEXT)
    assert outcome["action"] == "deleted"
    assert outcome["transcriptDeletedAt"] == _meeting(aws)["TranscriptDeletedAt"]


def test_a_change_between_the_read_and_the_cancel_keeps_the_schedule(aws, monkeypatch):
    _pending_deletion(aws, monkeypatch)
    _live_in_session(aws)
    real_get = aws.table.get_item

    def read_then_end(**kwargs):
        meeting = real_get(**kwargs)
        _meeting(aws)["Status"] = "ENDED"
        return meeting

    monkeypatch.setattr(aws.table, "get_item", read_then_end)
    assert lf.handler(dict(REOPENED_2), CONTEXT) == {"action": "unchanged"}
    assert aws.scheduler.schedules


def test_a_reopen_of_a_meeting_with_no_record_does_nothing(aws):
    outcome = lf.handler({**REOPENED_2, "CallId": "not-a-meeting"}, CONTEXT)
    assert outcome == {"action": "none"}


# ── a summary written while the meeting is live again ───────────────────────


def _transcript_items(aws) -> int:
    return len([k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"])


def test_a_summary_written_while_the_meeting_is_live_deletes_nothing(aws, monkeypatch):
    """An earlier session's summary landing after a rejoined session started."""
    _set_delay(monkeypatch, 0)
    _live_in_session(aws)

    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)

    assert outcome == {"action": "live"}
    assert _transcript_items(aws) == 7
    assert "TranscriptDeletedAt" not in _meeting(aws)
    assert aws.scheduler.schedules == {}


def test_a_summary_written_while_the_meeting_is_live_schedules_nothing(aws, monkeypatch):
    _set_delay(monkeypatch, 15)
    _live_in_session(aws)

    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)

    assert outcome == {"action": "live"}
    assert aws.scheduler.schedules == {}
    assert "TranscriptDeletionScheduledFor" not in _meeting(aws)


def test_the_rejoined_sessions_own_end_and_summary_still_delete(aws, monkeypatch):
    _set_delay(monkeypatch, 15)
    _live_in_session(aws)
    lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)

    # The rejoined session ends; its summary follows.
    _meeting(aws)["Status"] = "ENDED"
    lf.handler({"CallId": CALL_ID, "Trigger": "meeting-ended"}, CONTEXT)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)

    assert outcome["action"] == "scheduled"
    assert abs(_minutes_from_now(_scheduled_at(aws)) - 15) < 1.1


# ── chat attachments ────────────────────────────────────────────────────────


def _with_attachments(aws):
    name = lf.posixify_filename(CALL_ID)
    for n in range(3):
        aws.table.put(PK=f"att#{CALL_ID}", SK=f"a#000000000{n}-ab", FileName=f"f{n}.png")
    aws.table.put(PK="att#another-meeting", SK="a#0000000000-ab", FileName="kept.png")
    aws.s3.put(f"lma-chat-attachments/{name}/0000000000-ab/f0.png", count=2)
    aws.s3.put(f"lma-chat-attachments/{name}/0000000001-ab/f1.pdf")
    # A meeting whose id begins the same way keeps its files.
    aws.s3.put(f"lma-chat-attachments/{name}0/0000000000-ab/other.png")
    return name


def test_deleting_the_transcript_deletes_the_chat_attachments_and_every_version(aws):
    name = _with_attachments(aws)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert [k for k in aws.table.items if k[0] == f"att#{CALL_ID}"] == []
    assert ("att#another-meeting", "a#0000000000-ab") in aws.table.items
    assert not [k for k in aws.s3.versions if k.startswith(f"lma-chat-attachments/{name}/")]
    assert f"lma-chat-attachments/{name}0/0000000000-ab/other.png" in aws.s3.versions
    # The fixture's three transcript files, and the meeting's two attachment files.
    assert outcome["filesDeleted"] == 5


def test_a_summary_written_while_the_meeting_is_live_keeps_the_chat_attachments(aws, monkeypatch):
    """The live guard covers everything a deletion removes, attachments included."""
    name = _with_attachments(aws)
    _set_delay(monkeypatch, 0)
    _live_in_session(aws)

    assert lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT) == {
        "action": "live"
    }
    assert len([k for k in aws.table.items if k[0] == f"att#{CALL_ID}"]) == 3
    assert [k for k in aws.s3.versions if k.startswith(f"lma-chat-attachments/{name}/")]


def test_an_attachment_file_that_cannot_be_deleted_fails_the_invocation_for_a_retry(aws):
    _with_attachments(aws)
    aws.s3.fail_deletes = True
    with pytest.raises(RuntimeError):
        lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)


# ── notifications that may quote the transcript ─────────────────────────────


def _with_notifications(aws):
    pk = f"nt#{CALL_ID}"
    aws.table.put(PK=pk, SK="n#2026-11-19T10:00:00Z#g1", Category="guidance", Body="quoted")
    aws.table.put(PK=pk, SK="d#guidance#ask_question:c1", Category="guidance")
    aws.table.put(PK=pk, SK="n#2026-11-19T10:01:00Z#s1", Category="status", Body="kept")
    aws.table.put(PK=pk, SK="d#status#k", Category="status")
    aws.table.put(PK=pk, SK="u#user@example.com", Dismissed={"g1"})
    aws.table.put(PK=pk, SK="r#29000000", Count=3)
    aws.table.put(PK=f"gd#{CALL_ID}", SK="g#2026-11-19T10:00:00Z#x", Text="older guidance")
    # The live guidance analyzer's state, whose summary is drawn from the transcript.
    aws.table.put(PK=f"gd#{CALL_ID}", SK="analyzer", RollingSummary="what was said")
    aws.table.put(PK="nt#another-meeting", SK="n#2026-11-19T10:00:00Z#g9", Category="guidance")


def test_deleting_the_transcript_deletes_the_guidance_notifications_only(aws):
    _with_notifications(aws)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    left = sorted(sk for pk, sk in aws.table.items if pk == f"nt#{CALL_ID}")
    assert left == ["d#status#k", "n#2026-11-19T10:01:00Z#s1", "r#29000000", "u#user@example.com"]
    assert [k for k in aws.table.items if k[0] == f"gd#{CALL_ID}"] == []
    assert ("nt#another-meeting", "n#2026-11-19T10:00:00Z#g9") in aws.table.items


def test_the_guidance_categories_are_the_publish_helpers():
    """One list decides what follows the transcript: the helper's, which sets the expiry too."""
    import lma_notifications

    assert lf.TRANSCRIPT_BOUND_CATEGORIES is lma_notifications.TRANSCRIPT_BOUND_CATEGORIES
    assert "guidance" in lf.TRANSCRIPT_BOUND_CATEGORIES


def test_deleting_the_transcript_deletes_every_whiteboard_row(aws):
    # Whiteboards are drawn from the transcript, so they go with it, even one
    # written entirely by hand.
    pk = f"wb#{CALL_ID}"
    aws.table.put(PK=pk, SK="b#wb1", Title="By hand", Panels=[{"Source": "user"}])
    aws.table.put(PK=pk, SK="v#wb1#000001", Title="By hand")
    aws.table.put(PK=pk, SK="index", Boards=1)
    aws.table.put(PK=pk, SK="updater", Notes="what was said")
    aws.table.put(PK="wb#another-meeting", SK="b#wb9", Title="kept")
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert [k for k in aws.table.items if k[0] == pk] == []
    assert ("wb#another-meeting", "b#wb9") in aws.table.items


def test_the_whiteboards_are_deleted_after_the_meeting_records_the_deletion(aws, monkeypatch):
    # The whiteboard resolver refuses a write once the meeting carries
    # TranscriptDeletedAt; sweeping only after it is set leaves no window in
    # which a write could land and outlast the sweep.
    order = []
    record, sweep = lf.record_deletion, lf.delete_whiteboards
    monkeypatch.setattr(lf, "record_deletion", lambda *a: order.append("record") or record(*a))
    monkeypatch.setattr(lf, "delete_whiteboards", lambda c: order.append("whiteboards") or sweep(c))
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert order == ["record", "whiteboards"]


# ── archives prepared for download ──────────────────────────────────────────


def _with_archives(aws):
    name = lf.posixify_filename(CALL_ID)
    folder = f"lma-meeting-archives/{name}/"
    aws.s3.put(f"{folder}{'a' * 32}/status.json", count=2)
    aws.s3.put(f"{folder}{'a' * 32}/meeting.zip")
    aws.s3.put(f"{folder}{'b' * 32}/status.json")
    aws.s3.put(f"{folder}exports/{'c' * 32}/meeting-export.json")
    # A meeting whose id begins the same way keeps its archives.
    aws.s3.put(f"lma-meeting-archives/{name}0/{'d' * 32}/status.json")
    return folder


def test_deleting_the_transcript_deletes_every_version_of_the_meeting_s_archives(aws):
    folder = _with_archives(aws)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert not [k for k in aws.s3.versions if k.startswith(folder)]
    name = lf.posixify_filename(CALL_ID)
    assert f"lma-meeting-archives/{name}0/{'d' * 32}/status.json" in aws.s3.versions
    # The archives are copies, not the meeting's transcript files: the count
    # the meeting page shows is the fixture's three transcript files alone.
    assert outcome["filesDeleted"] == 3


def test_a_summary_written_while_the_meeting_is_live_keeps_the_archives(aws, monkeypatch):
    folder = _with_archives(aws)
    _set_delay(monkeypatch, 0)
    _live_in_session(aws)
    assert lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT) == {
        "action": "live"
    }
    assert [k for k in aws.s3.versions if k.startswith(folder)]


def test_the_archives_are_deleted_after_the_meeting_records_the_deletion(aws, monkeypatch):
    # An archive build reads the record again once its archive is written and
    # removes the archive when TranscriptDeletedAt is set; sweeping only after
    # that is set leaves no archive written in between.
    order = []
    record, sweep = lf.record_deletion, lf.delete_archives
    monkeypatch.setattr(lf, "record_deletion", lambda *a: order.append("record") or record(*a))
    monkeypatch.setattr(lf, "delete_archives", lambda c: order.append("archives") or sweep(c))
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert order == ["record", "archives"]


def test_an_archive_that_cannot_be_deleted_fails_the_invocation_for_a_retry(aws, monkeypatch):
    _with_archives(aws)
    monkeypatch.setattr(lf, "delete_files", lambda call_id: [])
    monkeypatch.setattr(lf, "delete_attachments", lambda call_id: 0)
    aws.s3.fail_deletes = True
    with pytest.raises(RuntimeError, match="download archives"):
        lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)


def test_deleting_the_transcript_deletes_the_files_attached_to_assistant_conversations(aws):
    """Every version of every person's files under the meeting's folder; another meeting's stay."""
    name = lf.posixify_filename(CALL_ID)
    folder = f"lma-assistant-attachments/{name}/"
    aws.s3.put(f"{folder}{'a' * 32}/conversation-1/f1", count=2)
    aws.s3.put(f"{folder}{'b' * 32}/conversation-2/f2")
    kept = f"lma-assistant-attachments/{name}0/{'a' * 32}/conversation-1/kept"
    aws.s3.put(kept)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert not [k for k in aws.s3.versions if k.startswith(folder)]
    assert kept in aws.s3.versions
    # The fixture's three transcript files, and the two attached files.
    assert outcome["filesDeleted"] == 5


# ── the check once more, and the files attached to assistant conversations ──


def _assistant_folder() -> str:
    return f"lma-assistant-attachments/{lf.posixify_filename(CALL_ID)}/"


def _run_schedule(aws, name):
    """Run the named schedule's target as EventBridge Scheduler would, which then deletes it."""
    definition = aws.scheduler.schedules.pop(name)
    return lf.handler(json.loads(definition["Target"]["Input"]), CONTEXT)


def test_a_scheduled_transcript_deletion_schedules_a_sweep_of_its_own(aws):
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert outcome["action"] == "deleted"
    name = lf.sweep_schedule_name(CALL_ID)
    assert name != lf.schedule_name(CALL_ID)
    assert list(aws.scheduler.schedules) == [name]
    assert abs(_minutes_from_now(_scheduled_at(aws)) - lf.SWEEP_MINUTES) < 1.1
    assert json.loads(aws.scheduler.schedules[name]["Target"]["Input"]) == {
        "CallId": CALL_ID,
        "Trigger": "scheduled",
        "Sweep": True,
    }


def test_the_sweep_after_a_scheduled_deletion_removes_an_assistant_attachment_stored_since(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    late = f"{_assistant_folder()}{'a' * 32}/conversation-1/late"
    aws.s3.put(late, count=2)
    _run_schedule(aws, lf.sweep_schedule_name(CALL_ID))
    assert late not in aws.s3.versions


def test_the_sweep_after_an_immediate_deletion_removes_an_assistant_attachment_stored_since(
    aws, monkeypatch
):
    _set_delay(monkeypatch, 0)
    lf.handler({"CallId": CALL_ID, "Trigger": "summary-written"}, CONTEXT)
    late = f"{_assistant_folder()}{'a' * 32}/conversation-1/late"
    aws.s3.put(late)
    _run_schedule(aws, lf.schedule_name(CALL_ID))
    assert late not in aws.s3.versions


def test_the_sweep_schedules_no_other(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    _run_schedule(aws, lf.sweep_schedule_name(CALL_ID))
    assert aws.scheduler.schedules == {}


def test_a_retried_scheduled_deletion_keeps_one_sweep(aws):
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert list(aws.scheduler.schedules) == [lf.sweep_schedule_name(CALL_ID)]


def test_sweep_schedule_names_fit_the_scheduler_limits():
    name = lf.sweep_schedule_name("x" * 500)
    assert len(name) <= 64
    assert all(c.isalnum() or c in "-_." for c in name)
    assert lf.sweep_schedule_name("a") != lf.sweep_schedule_name("b")


def test_the_sweep_runs_after_every_assistant_attachment_upload_link_has_expired():
    """The resolver's upload link lifetime, read from its source, with a minute to spare."""
    source = (FUNCTION_DIR.parent / "chat_attachments_resolver" / "index.py").read_text()
    (seconds,) = re.findall(r"^UPLOAD_LINK_SECONDS = (\d+)$", source, re.MULTILINE)
    assert lf.SWEEP_MINUTES * 60 >= int(seconds) + 60


# ── the scope: what the deletion removes ────────────────────────────────────


def _set_scope(monkeypatch, scope):
    monkeypatch.setattr(lf, "current_scope", lambda: scope)


def _with_drawn_content(aws):
    """A whiteboard, a chat attachment, an assistant attachment and a chat line with links."""
    name = _with_attachments(aws)
    aws.table.put(PK=f"wb#{CALL_ID}", SK="b#wb1", Title="Plan", Panels=[{"Source": "user"}])
    aws.table.put(PK=f"wb#{CALL_ID}", SK="v#wb1#000001", Title="Plan")
    assistant = f"lma-assistant-attachments/{name}/{'a' * 32}/conversation-1/f1"
    aws.s3.put(assistant)
    trs = f"trs#{CALL_ID}"
    aws.table.put(
        PK=trs,
        SK="c#1",
        Channel="MEETING_CHAT",
        Speaker="Ana (chat)",
        StartTime=12.5,
        SegmentId="c1",
        Transcript="Deck: https://example.com/deck and www.example.org",
    )
    aws.table.put(
        PK=trs,
        SK="c#2",
        Channel="MEETING_CHAT",
        Speaker="Ben (chat)",
        StartTime=40,
        SegmentId="c2",
        Transcript="Same deck https://example.com/deck",
    )
    # A partial line is not the chat's final word, so its link is not kept.
    aws.table.put(
        PK=trs,
        SK="c#3",
        Channel="MEETING_CHAT",
        Speaker="Ben (chat)",
        StartTime=41,
        SegmentId="c3",
        IsPartial=True,
        Transcript="https://example.com/draft",
    )
    return name, assistant


def test_the_shipped_scope_deletes_everything_and_records_it(aws, monkeypatch):
    _set_scope(monkeypatch, "everything")
    name, assistant = _with_drawn_content(aws)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert outcome["scope"] == "everything"
    assert _meeting(aws)["TranscriptDeletionScope"] == "everything"
    assert [k for k in aws.table.items if k[0] in (f"wb#{CALL_ID}", f"att#{CALL_ID}")] == []
    assert assistant not in aws.s3.versions
    assert not [k for k in aws.s3.versions if k.startswith(f"lma-chat-attachments/{name}/")]
    assert "ChatLinks" not in _meeting(aws)


def test_the_raw_content_scope_deletes_the_transcript_and_keeps_what_is_drawn_from_it(
    aws, monkeypatch
):
    _set_scope(monkeypatch, "raw_content")
    _with_notifications(aws)
    archives = _with_archives(aws)
    _meeting(aws).update(Checklist=CHECKLIST, ChecklistVersion=3)
    name, assistant = _with_drawn_content(aws)
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    meeting = _meeting(aws)
    assert outcome["scope"] == "raw_content"
    assert meeting["TranscriptDeletionScope"] == "raw_content"
    # Deleted: the segments, chat lines included, the transcript files, live
    # guidance, the archives and the checklist's quotes.
    assert [k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"] == []
    assert [k for k in aws.table.items if k[0] == f"gd#{CALL_ID}"] == []
    assert not [k for k in aws.s3.versions if k.startswith(archives)]
    transcripts = [k for k in aws.s3.versions if k.startswith("lma-transcripts/")]
    assert transcripts == [f"lma-transcripts/{name}-SUMMARY.txt"]
    assert meeting["Checklist"][0]["Evidence"][0]["Quote"] is None
    # Kept: the whiteboards, the chat attachments and the assistant attachments.
    assert (f"wb#{CALL_ID}", "b#wb1") in aws.table.items
    assert (f"wb#{CALL_ID}", "v#wb1#000001") in aws.table.items
    assert len([k for k in aws.table.items if k[0] == f"att#{CALL_ID}"]) == 3
    assert [k for k in aws.s3.versions if k.startswith(f"lma-chat-attachments/{name}/")]
    assert assistant in aws.s3.versions
    # The transcript's three files alone are counted.
    assert outcome["filesDeleted"] == 3


def test_the_raw_content_scope_keeps_the_chat_links_as_data_before_the_lines_go(aws, monkeypatch):
    _set_scope(monkeypatch, "raw_content")
    _with_drawn_content(aws)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert _meeting(aws)["ChatLinks"] == [
        {"Url": "https://example.com/deck", "StartTime": Decimal("12.5"), "SharedBy": "Ana (chat)"},
        {"Url": "https://www.example.org", "StartTime": Decimal("12.5"), "SharedBy": "Ana (chat)"},
    ]


def test_a_failure_to_keep_the_chat_links_still_deletes_the_transcript(aws, monkeypatch):
    _set_scope(monkeypatch, "raw_content")
    _with_drawn_content(aws)
    table = lf._table()

    class RefusesLinks:
        def __getattr__(self, name):
            return getattr(table, name)

        def update_item(self, **kwargs):
            if kwargs.get("UpdateExpression") == "SET #links = :links":
                raise ClientError(
                    {"Error": {"Code": "ValidationException", "Message": "too large"}}, "UpdateItem"
                )
            return table.update_item(**kwargs)

    monkeypatch.setattr(lf, "_table", RefusesLinks)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert [k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"] == []
    assert "ChatLinks" not in _meeting(aws)
    assert _meeting(aws)["TranscriptDeletedAt"]


def test_a_failure_to_read_the_chat_lines_still_deletes_the_transcript(aws, monkeypatch):
    _set_scope(monkeypatch, "raw_content")
    _with_drawn_content(aws)

    def refuse(call_id):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "Query")

    monkeypatch.setattr(lf, "_chat_lines", refuse)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert [k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"] == []
    assert "ChatLinks" not in _meeting(aws)


def test_a_scope_that_cannot_be_read_deletes_nothing_and_fails_the_run(aws, monkeypatch):
    _with_drawn_content(aws)

    def refuse():
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "GetItem")

    monkeypatch.setattr(lf, "current_scope", refuse)
    with pytest.raises(ClientError):
        lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert [k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"]
    assert "TranscriptDeletedAt" not in _meeting(aws)
    assert (f"wb#{CALL_ID}", "b#wb1") in aws.table.items


def test_a_chat_without_links_keeps_no_links(aws, monkeypatch):
    _set_scope(monkeypatch, "raw_content")
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    assert "ChatLinks" not in _meeting(aws)
    assert _meeting(aws)["TranscriptDeletionScope"] == "raw_content"


def test_the_sweep_follows_the_scope_the_first_run_recorded(aws, monkeypatch):
    """A setting changed between the deletion and its sweep does not change what is removed."""
    _set_scope(monkeypatch, "raw_content")
    name, assistant = _with_drawn_content(aws)
    lf.handler({"CallId": CALL_ID, "Trigger": "scheduled"}, CONTEXT)
    _set_scope(monkeypatch, "everything")
    # A chat line written since, with a link of its own, and one already kept.
    aws.table.put(
        PK=f"trs#{CALL_ID}",
        SK="c#9",
        Channel="MEETING_CHAT",
        Speaker="Cy (chat)",
        StartTime=99,
        SegmentId="c9",
        Transcript="https://example.com/deck https://example.com/late",
    )
    outcome = _run_schedule(aws, lf.sweep_schedule_name(CALL_ID))
    assert outcome["scope"] == "raw_content"
    assert (f"wb#{CALL_ID}", "b#wb1") in aws.table.items
    assert assistant in aws.s3.versions
    assert [k for k in aws.table.items if k[0] == f"trs#{CALL_ID}"] == []
    assert [(link["Url"], link.get("SharedBy")) for link in _meeting(aws)["ChatLinks"]] == [
        ("https://example.com/deck", "Ana (chat)"),
        ("https://www.example.org", "Ana (chat)"),
        ("https://example.com/late", "Cy (chat)"),
    ]


def test_a_meeting_deleted_before_scopes_were_recorded_is_swept_with_everything(aws, monkeypatch):
    _set_scope(monkeypatch, "raw_content")
    _with_drawn_content(aws)
    _meeting(aws)["TranscriptDeletedAt"] = "2026-11-02T10:00:00.000Z"
    outcome = lf.handler({"CallId": CALL_ID, "Trigger": "scheduled", "Sweep": True}, CONTEXT)
    assert outcome["scope"] == "everything"
    assert [k for k in aws.table.items if k[0] == f"wb#{CALL_ID}"] == []
    # The record keeps no scope it did not run with: readers take none as everything.
    assert _meeting(aws)["TranscriptDeletionScope"] == "everything"


def test_the_scope_is_read_past_the_cache(monkeypatch):
    seen = []

    class Store:
        def get_section(self, name):
            seen.append(name)
            return SimpleNamespace(values={"transcriptDeletionScope": "raw_content"})

    monkeypatch.setattr(lf, "_fresh_store", Store)
    assert lf.current_scope() == "raw_content"
    assert seen == ["retention"]
