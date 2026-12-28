# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting deletes the metering records behind its cost estimate.

No AWS: the AppSync client and the GraphQL DSL are replaced before import, and
the table is a fake that pages its query results.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("LMA_API_URL", "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod")
os.environ.setdefault("LCA_CALL_EVENTS_TABLE", "calls")
os.environ.setdefault("S3_BUCKET_NAME", "bucket")
os.environ.setdefault("S3_RECORDINGS_PREFIX", "rec/")
os.environ.setdefault("S3_TRANSCRIPTS_PREFIX", "trs/")

_appsync = types.ModuleType("appsync_utils")
_appsync.AppsyncRequestsGqlClient = lambda **_kwargs: object()
sys.modules.setdefault("appsync_utils", _appsync)
_gql = types.ModuleType("gql")
_gql.gql = lambda text: text
_dsl = types.ModuleType("gql.dsl")
for _name in ("DSLMutation", "DSLQuery", "DSLSchema", "dsl_gql"):
    setattr(_dsl, _name, object)
sys.modules.setdefault("gql", _gql)
sys.modules.setdefault("gql.dsl", _dsl)

_SPEC = importlib.util.spec_from_file_location("meeting_controls_index", HERE / "index.py")
index = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(index)


class FakeTable:
    def __init__(self, keys, page=2):
        self.keys = list(keys)
        self.page = page
        self.deleted = []
        self.queries = []

    def query(self, **kwargs):
        self.queries.append(kwargs)
        start = kwargs.get("ExclusiveStartKey", {}).get("i", 0)
        items = self.keys[start : start + self.page]
        out = {"Items": items}
        if start + self.page < len(self.keys):
            out["LastEvaluatedKey"] = {"i": start + self.page}
        return out

    def delete_item(self, Key):  # noqa: N803
        self.deleted.append(Key)


class MeteringTable(FakeTable):
    """Pages the metering records; answers the read count's partition with its one item."""

    def __init__(self, keys, counter, page=2):
        super().__init__(keys, page)
        self.counter = counter

    def query(self, **kwargs):
        if kwargs["ExpressionAttributeValues"][":pk"].startswith("atr#"):
            self.queries.append(kwargs)
            return {"Items": list(self.counter)}
        return super().query(**kwargs)


def test_every_metering_record_of_the_meeting_is_deleted(monkeypatch) -> None:
    keys = [{"PK": "mtr#m-1", "SK": f"Summary#t#{i}"} for i in range(5)]
    counter = [{"PK": "atr#m-1", "SK": "chat-attachment-reads"}]
    table = MeteringTable(keys, counter)
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.delete_metering_records("m-1") == 6
    assert table.deleted == keys + counter
    assert {q["ExpressionAttributeValues"][":pk"] for q in table.queries} == {"mtr#m-1", "atr#m-1"}
    assert len(table.queries) == 4


class PartitionTable(FakeTable):
    """Answers each query with the keys of the partition it names."""

    def query(self, **kwargs):
        self.queries.append(kwargs)
        pk = kwargs["ExpressionAttributeValues"][":pk"]
        return {"Items": [key for key in self.keys if key["PK"] == pk]}


def test_every_notification_row_of_the_meeting_is_deleted(monkeypatch) -> None:
    rows = [
        {"PK": "nt#m-1", "SK": "n#2026-11-19T10:00:00Z#a"},
        {"PK": "nt#m-1", "SK": "d#guidance#ask_question:c1"},
        {"PK": "nt#m-1", "SK": "r#29000000"},
        {"PK": "nt#m-1", "SK": "u#user@example.com"},
        {"PK": "gd#m-1", "SK": "g#2026-11-19T10:00:00Z#id0"},
        {"PK": "nt#m-2", "SK": "n#2026-11-19T10:00:00Z#b"},
    ]
    table = PartitionTable(rows)
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.delete_meeting_notifications("m-1") == 5
    assert table.deleted == rows[:5]
    assert {q["ExpressionAttributeValues"][":pk"] for q in table.queries} == {"nt#m-1", "gd#m-1"}


def test_deleting_a_meeting_deletes_its_notifications(monkeypatch) -> None:
    deleted = []
    for step in (
        "cleanup_virtual_participants",
        "delete_transcript_items",
        "delete_recordings_transcripts",
        "delete_metering_records",
        "delete_keyframes",
        "delete_consent_evidence",
        "delete_chat_attachments",
        "delete_assistant_attachments",
    ):
        monkeypatch.setattr(index, step, lambda callid: 0)
    monkeypatch.setattr(index, "get_call_details", lambda *a: {"getCall": {}})
    monkeypatch.setattr(index, "delete_audio_recording", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "delete_video_recordings", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "record_recordings_deleted", lambda callid, files: True)
    monkeypatch.setattr(index, "delete_meeting_notifications", deleted.append)
    monkeypatch.setattr(index, "delete_meeting_whiteboards", lambda callid: 0)
    monkeypatch.setattr(index, "delete_meeting_consents", lambda callid, expired=False: {})
    monkeypatch.setattr(index, "release_storage_name", lambda callid: False)
    monkeypatch.setattr(index, "dsl_gql", lambda *a: None)
    monkeypatch.setattr(index, "DSLMutation", lambda *a: None)

    class Schema:
        def __getattr__(self, _name):
            return self

        def __call__(self, *a, **k):
            return self

        def args(self, **_k):
            return self

        def select(self, *a):
            return self

    session = types.SimpleNamespace(execute=lambda *_a: None)
    index.delete_meeting(session, Schema(), "m-1", "cls#x", "ts#x", "owner")
    assert deleted == ["m-1"]


def test_a_meeting_with_no_metering_records_deletes_nothing(monkeypatch) -> None:
    table = FakeTable([])
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.delete_metering_records("m-1") == 0
    assert table.deleted == []


def test_every_whiteboard_row_of_the_meeting_is_deleted(monkeypatch) -> None:
    rows = [
        {"PK": "wb#m-1", "SK": "b#wb1"},
        {"PK": "wb#m-1", "SK": "v#wb1#000001"},
        {"PK": "wb#m-1", "SK": "index"},
        {"PK": "wb#m-1", "SK": "updater"},
        {"PK": "wb#m-2", "SK": "b#wb9"},
    ]
    table = PartitionTable(rows)
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.delete_meeting_whiteboards("m-1") == 4
    assert table.deleted == rows[:4]


def test_deleting_a_meeting_deletes_its_whiteboards(monkeypatch) -> None:
    deleted = []
    for step in (
        "cleanup_virtual_participants",
        "delete_transcript_items",
        "delete_recordings_transcripts",
        "delete_metering_records",
        "delete_keyframes",
        "delete_consent_evidence",
        "delete_chat_attachments",
        "delete_assistant_attachments",
        "delete_meeting_notifications",
        "delete_meeting_consents",
        "release_storage_name",
    ):
        monkeypatch.setattr(index, step, lambda callid: 0)
    monkeypatch.setattr(index, "get_call_details", lambda *a: {"getCall": {}})
    monkeypatch.setattr(index, "delete_audio_recording", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "delete_video_recordings", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "record_recordings_deleted", lambda callid, files: True)
    monkeypatch.setattr(
        index, "delete_meeting_whiteboards", lambda callid: deleted.append(("sweep", callid))
    )
    monkeypatch.setattr(index, "delete_listed_row", lambda *a: False)
    monkeypatch.setattr(index, "dsl_gql", lambda *a: None)
    monkeypatch.setattr(index, "DSLMutation", lambda *a: None)

    class Schema:
        def __getattr__(self, _name):
            return self

        def __call__(self, *a, **k):
            return self

        def args(self, **_k):
            return self

        def select(self, *a):
            return self

    session = types.SimpleNamespace(execute=lambda *_a: deleted.append(("deleteCall", None)))
    index.delete_meeting(session, Schema(), "m-1", "cls#x", "ts#x", "owner")
    # Once beside the other steps, and once more after deleteCall has removed
    # the meeting row, from when no whiteboard write can be committed.
    assert deleted == [("sweep", "m-1"), ("deleteCall", None), ("sweep", "m-1")]


def test_a_failed_second_whiteboard_sweep_does_not_fail_the_deletion(monkeypatch) -> None:
    def refuse(callid):
        raise RuntimeError("throttled")

    monkeypatch.setattr(index, "delete_meeting_whiteboards", refuse)
    assert index.sweep_meeting_whiteboards_again("m-1") is None
