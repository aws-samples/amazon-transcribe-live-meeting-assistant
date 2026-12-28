# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting removes its row in the meetings list.

deleteCall removes the record and the list row the caller names together.
These cover the rest: the keys named must be the meeting's own list row; the
row createCall wrote, named after the meeting's CreatedAt, is removed as well
when the caller worked out another key; and a list row whose record is already
gone can still be deleted, by its owner or an Admin, and by nothing else.

Same setup as test_delete_metering_records.py: no AWS, the AppSync client and
the GraphQL DSL replaced before import.
"""

from __future__ import annotations

from test_delete_metering_records import index

CALL = "m-1"
CREATED = "2026-11-29T13:05:00.000Z"
LIST_PK = "cls#2026-11-29#s#03"
LIST_SK = f"ts#{CREATED}#id#{CALL}"
OWNER = "owner@example.com"


class Table:
    """The meetings table, by key, for get_item and delete_item."""

    def __init__(self, items=()):
        self.items = {(i["PK"], i["SK"]): i for i in items}
        self.deleted = []
        self.reads = []

    def get_item(self, Key, **kwargs):  # noqa: N803 - boto3's names
        self.reads.append(Key)
        item = self.items.get((Key["PK"], Key["SK"]))
        return {"Item": item} if item else {}

    def delete_item(self, Key):  # noqa: N803
        self.deleted.append(Key)
        self.items.pop((Key["PK"], Key["SK"]), None)


def _event(field="deleteMeetings", user=OWNER, groups=None, list_pk=LIST_PK, list_sk=LIST_SK):
    return {
        "identity": {"username": user, "groups": groups},
        "arguments": {"input": {"Calls": [{"CallId": CALL, "ListPK": list_pk, "ListSK": list_sk}]}},
        "info": {"fieldName": field},
    }


def _list_row(owner=OWNER):
    return {"PK": LIST_PK, "SK": LIST_SK, "CallId": CALL, "Owner": owner, "ItemType": "call"}


def _record(owner=OWNER):
    return {"PK": f"c#{CALL}", "SK": f"c#{CALL}", "CallId": CALL, "Owner": owner}


# ── who may delete ─────────────────────────────────────────────────────────


def test_the_owner_of_a_stored_meeting_may_delete_it(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", Table([_record(), _list_row()]))
    assert index.verify_permissions(_event()) is True
    assert index.verify_permissions(_event(user="other@example.com")) is False
    assert index.verify_permissions(_event(user="admin@example.com", groups=["Admin"])) is True


def test_the_owner_a_list_row_names_may_delete_it_when_the_record_is_gone(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", Table([_list_row()]))
    assert index.verify_permissions(_event()) is True


def test_another_user_may_not_delete_a_list_row_whose_record_is_gone(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", Table([_list_row()]))
    assert index.verify_permissions(_event(user="other@example.com")) is False


def test_an_admin_may_delete_a_list_row_whose_record_is_gone(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", Table([_list_row(owner="someone@example.com")]))
    assert index.verify_permissions(_event(user="admin@example.com", groups=["Admin"])) is True


def test_a_meeting_with_no_record_and_no_list_row_is_not_the_callers(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", Table([]))
    assert index.verify_permissions(_event()) is False


def test_a_meeting_with_no_record_cannot_be_shared(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", Table([_list_row()]))
    assert index.verify_permissions(_event(field="shareMeetings")) is False


def test_without_a_record_only_the_meetings_own_list_row_is_read(monkeypatch) -> None:
    table = Table([{**_list_row(), "PK": "cls#2026-11-29#s#04", "SK": "ts#x#id#other"}])
    monkeypatch.setattr(index, "ddbTable", table)
    event = _event(groups=["Admin"], list_pk="cls#2026-11-29#s#04", list_sk="ts#x#id#other")
    assert index.verify_permissions(event) is False
    assert table.reads == [{"PK": f"c#{CALL}", "SK": f"c#{CALL}"}]


# ── which list rows are deleted ────────────────────────────────────────────


def test_a_list_key_that_is_not_the_meetings_own_row_is_refused(monkeypatch) -> None:
    deleted = []
    monkeypatch.setattr(index, "delete_meeting", lambda *args: deleted.append(args))
    for list_pk, list_sk in (
        (f"c#{CALL}", f"c#{CALL}"),
        (LIST_PK, f"ts#{CREATED}#id#another-meeting"),
        (None, None),
    ):
        calls = [{"CallId": CALL, "ListPK": list_pk, "ListSK": list_sk}]
        assert index.delete_meetings(calls, OWNER) == {
            "Result": "Invalid meeting list key provided"
        }
    assert deleted == []


def test_the_row_create_call_wrote_is_deleted_when_the_caller_named_another(monkeypatch) -> None:
    # A CreatedAt with an offset: a client that converts it to UTC first works
    # out the previous day's shard, not the one createCall wrote.
    created = "2026-11-29T01:30:00+02:00"
    own = {"PK": "cls#2026-11-29#s#00", "SK": f"ts#{created}#id#{CALL}"}
    table = Table([own])
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.delete_listed_row(CALL, created, "cls#2026-11-28#s#05", own["SK"]) is True
    assert table.deleted == [own]


def test_nothing_more_is_deleted_when_the_caller_named_the_row_create_call_wrote(
    monkeypatch,
) -> None:
    table = Table([_list_row()])
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.delete_listed_row(CALL, CREATED, LIST_PK, LIST_SK) is False
    assert index.delete_listed_row(CALL, None, LIST_PK, LIST_SK) is False
    assert table.deleted == []


def test_deleting_a_meeting_deletes_the_row_its_created_at_names(monkeypatch) -> None:
    """After deleteCall, delete_meeting removes the row named after the record's CreatedAt."""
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
        "delete_meeting_whiteboards",
        "delete_meeting_consents",
        "release_storage_name",
    ):
        monkeypatch.setattr(index, step, lambda callid: 0)
    created = "2026-11-29T01:30:00+02:00"
    monkeypatch.setattr(
        index, "get_call_details", lambda *a: {"getCall": {"CreatedAt": created, "Owner": OWNER}}
    )
    monkeypatch.setattr(index, "delete_audio_recording", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "delete_video_recordings", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "record_recordings_deleted", lambda callid, files: True)
    monkeypatch.setattr(index, "dsl_gql", lambda *a: None)
    monkeypatch.setattr(index, "DSLMutation", lambda *a: None)
    order = []
    table = Table([{"PK": "cls#2026-11-29#s#00", "SK": f"ts#{created}#id#{CALL}"}])
    table.delete_item = lambda Key: order.append(("delete_item", Key))  # noqa: N803

    class _Field:
        def __getattr__(self, _name):
            return self

        def args(self, **_kwargs):
            return self

        def select(self, *_args):
            return self

    class _Session:
        def execute(self, _query):
            order.append(("deleteCall", None))
            return {}

    monkeypatch.setattr(index, "ddbTable", table)
    index.delete_meeting(
        _Session(), _Field(), CALL, "cls#2026-11-28#s#05", f"ts#{created}#id#{CALL}", OWNER
    )
    assert order == [
        ("deleteCall", None),
        ("delete_item", {"PK": "cls#2026-11-29#s#00", "SK": f"ts#{created}#id#{CALL}"}),
    ]
