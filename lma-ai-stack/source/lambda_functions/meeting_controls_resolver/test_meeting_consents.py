# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting removes what consent given in advance keeps for it, and nothing else.

The meeting's consents to it and its requests to be added go, with each
request's pointer under the person's address; a person's consents for an
organizer's meetings or for every meeting, the names they go by in meetings and
their daily request count are kept, with the deleted meeting taken off the
meetings their consents counted in. Deleting a meeting also asks the transcript
deletion function to remove its knowledge base entries once its files are gone.

No AWS: the table is an in-memory fake that evaluates the boto3 conditions the
module builds, two items a page; the AppSync client and the GraphQL DSL are
replaced before import, as in test_delete_metering_records.py.
"""

from __future__ import annotations

import json
import types

import meeting_consents
import pytest
from boto3.dynamodb.conditions import And, AttributeBase, AttributeExists, BeginsWith, Equals
from test_delete_metering_records import index

CALL = "Weekly sync - 2026-12-01"
VP = "vp-1"


def _holds(condition, item) -> bool:
    if isinstance(condition, And):
        return all(_holds(part, item) for part in condition.get_expression()["values"])
    if isinstance(condition, AttributeExists):
        return condition.get_expression()["values"][0].name in item
    attribute, value = condition.get_expression()["values"]
    assert isinstance(attribute, AttributeBase)
    found = item.get(attribute.name)
    if isinstance(condition, Equals):
        return found == value
    if isinstance(condition, BeginsWith):
        return isinstance(found, str) and found.startswith(value)
    raise AssertionError(f"unexpected condition {condition!r}")


class FakeTable:
    PAGE = 2

    def __init__(self, items):
        self.items = {(i["PK"], i["SK"]): dict(i) for i in items}
        self.index_queries = 0

    def query(self, KeyConditionExpression, ExclusiveStartKey=None, **kwargs):  # noqa: N803
        if kwargs.get("IndexName"):
            assert kwargs["IndexName"] == "TypeDateIndex"
            self.index_queries += 1
        matches = sorted(
            (k for k, item in self.items.items() if _holds(KeyConditionExpression, item)),
        )
        if ExclusiveStartKey:
            matches = [k for k in matches if k > (ExclusiveStartKey["PK"], ExclusiveStartKey["SK"])]
        page = matches[: self.PAGE]
        found = [dict(self.items[k]) for k in page]
        if kwargs.get("FilterExpression") is not None:
            found = [i for i in found if _holds(kwargs["FilterExpression"], i)]
        response = {"Items": found}
        if len(matches) > self.PAGE:
            response["LastEvaluatedKey"] = {"PK": page[-1][0], "SK": page[-1][1]}
        return response

    def delete_item(self, Key):  # noqa: N803
        self.items.pop((Key["PK"], Key["SK"]), None)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames, **_):  # noqa: N803
        assert UpdateExpression == "REMOVE AppliedAt.#c"
        item = self.items[(Key["PK"], Key["SK"])]
        item["AppliedAt"].pop(ExpressionAttributeNames["#c"], None)

    def keys(self):
        return set(self.items)


def consent(address, consent_id, scope, **fields):
    return {
        "PK": f"pmc#{address}",
        "SK": f"ac#{consent_id}",
        "ItemType": "advance_consent",
        "Scope": scope,
        **fields,
    }


@pytest.fixture
def table():
    return FakeTable(
        [
            # On the meeting's list: a consent to it, one to another meeting,
            # a standing consent the meeting counted, and their names.
            consent("ann@example.com", "1", "meeting", CallId=CALL),
            consent("ann@example.com", "2", "meeting", CallId="Another meeting"),
            consent(
                "ann@example.com",
                "3",
                "organizer",
                AppliedAt={CALL: "2026-12-01T10:00:00Z", "Another meeting": "x"},
            ),
            {"PK": "pmc#ann@example.com", "SK": "account-names", "DisplayName": "Ann"},
            # Given from the Virtual Participant's link before it created the meeting.
            consent("bob@example.com", "4", "meeting", VirtualParticipantId=VP),
            consent("bob@example.com", "5", "deployment"),
            # Taken off the list since: found through TypeDateIndex by CallId.
            consent("cy@example.com", "6", "meeting", CallId=CALL),
            # Requests to be added, under the meeting and under the Virtual
            # Participant, each with its pointer; and another meeting's.
            {"PK": f"pmr#c#{CALL}", "SK": "dee@example.com", "Name": "Dee"},
            {"PK": "pmc#dee@example.com", "SK": f"pmr#c#{CALL}", "RequestKey": f"pmr#c#{CALL}"},
            {"PK": f"pmr#vp#{VP}", "SK": "eve@example.com", "Name": "Eve"},
            {"PK": "pmc#eve@example.com", "SK": f"pmr#vp#{VP}", "RequestKey": f"pmr#vp#{VP}"},
            {"PK": "pmr#c#Another meeting", "SK": "dee@example.com"},
            {
                "PK": "pmc#dee@example.com",
                "SK": "pmr#c#Another meeting",
                "RequestKey": "pmr#c#Another meeting",
            },
            # Dee's own standing consent is kept.
            consent("dee@example.com", "7", "deployment"),
            # Off the list, but the meeting's consent record says it counted this one.
            consent("gus@example.com", "9", "deployment", AppliedAt={CALL: "t"}),
            # The meeting's own record and another meeting's with an id that extends it.
            {"PK": f"c#{CALL}", "SK": f"c#{CALL}"},
            consent("fay@example.com", "8", "meeting", CallId=f"{CALL}0"),
        ]
    )


MEETING = {
    "Participants": [{"name": "Ann", "email": "Ann@Example.com"}],
    "Consent": {
        "Events": [
            {"EventId": "e1", "Source": "pre_meeting", "PreMeeting": {"ConsentId": "9"}},
            {"EventId": "e2", "Source": "chat"},
        ]
    },
}
VPS = [{"id": VP, "CallId": CALL, "participants": [{"name": "Bob", "email": "bob@example.com"}]}]


def test_the_meetings_consents_and_requests_go_and_the_persons_own_are_kept(table) -> None:
    counts = meeting_consents.delete_meeting_consents(table, CALL, MEETING, VPS)
    assert counts == {"requests": 2, "consents": 3, "standingConsentsUntied": 2}
    assert table.keys() == {
        ("pmc#gus@example.com", "ac#9"),
        ("pmc#ann@example.com", "ac#2"),
        ("pmc#ann@example.com", "ac#3"),
        ("pmc#ann@example.com", "account-names"),
        ("pmc#bob@example.com", "ac#5"),
        ("pmr#c#Another meeting", "dee@example.com"),
        ("pmc#dee@example.com", "pmr#c#Another meeting"),
        ("pmc#dee@example.com", "ac#7"),
        (f"c#{CALL}", f"c#{CALL}"),
        ("pmc#fay@example.com", "ac#8"),
    }
    # The standing consent no longer names the deleted meeting among those it counted in.
    assert table.items[("pmc#ann@example.com", "ac#3")]["AppliedAt"] == {"Another meeting": "x"}
    # Found through the meeting's consent record alone.
    assert table.items[("pmc#gus@example.com", "ac#9")]["AppliedAt"] == {}


def test_an_expired_meeting_without_its_list_still_loses_the_consents_naming_it(table) -> None:
    # The record, and so its participant list, has gone; the Virtual
    # Participant's record too. TypeDateIndex and the requests still find them.
    counts = meeting_consents.delete_meeting_consents(table, CALL, None, [])
    assert ("pmc#ann@example.com", "ac#1") not in table.items
    assert ("pmc#cy@example.com", "ac#6") not in table.items
    assert (f"pmr#c#{CALL}", "dee@example.com") not in table.items
    assert ("pmc#dee@example.com", f"pmr#c#{CALL}") not in table.items
    # Ann was found through her consent, so her standing consent is untied too;
    # Gus, whom only the expired record named, keeps the meeting in AppliedAt
    # until his consent expires (docs/privacy-and-data-handling.md).
    assert counts["standingConsentsUntied"] == 1
    assert table.items[("pmc#gus@example.com", "ac#9")]["AppliedAt"] == {CALL: "t"}
    assert table.index_queries >= 1


def test_running_it_again_changes_nothing_more(table) -> None:
    meeting_consents.delete_meeting_consents(table, CALL, MEETING, VPS)
    after = {key: dict(item) for key, item in table.items.items()}
    counts = meeting_consents.delete_meeting_consents(table, CALL, MEETING, VPS)
    assert counts == {"requests": 0, "consents": 0, "standingConsentsUntied": 0}
    assert table.items == after


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"Events": [{"PreMeeting": {"ConsentId": "a"}}, {"PreMeeting": {}}, "x"]}, {"a"}),
        ('{"Events": [{"PreMeeting": {"ConsentId": "b"}}]}', {"b"}),
        ("not json", set()),
        ({"Events": None}, set()),
        (None, set()),
    ],
)
def test_the_consents_a_meeting_counted_are_read_from_its_record(record, expected) -> None:
    assert meeting_consents.counted_consent_ids({"Consent": record}) == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"Scope": "meeting", "CallId": CALL}, True),
        ({"Scope": "meeting", "CallId": f"{CALL}0"}, False),
        ({"Scope": "meeting", "VirtualParticipantId": VP}, True),
        ({"Scope": "meeting", "VirtualParticipantId": "vp-2"}, False),
        # A Virtual Participant's consent that names another meeting is that meeting's.
        ({"Scope": "meeting", "VirtualParticipantId": VP, "CallId": "Other"}, False),
        ({"Scope": "organizer", "CallId": CALL}, False),
        ({"Scope": "deployment"}, False),
    ],
)
def test_which_consents_are_the_meetings(fields, expected) -> None:
    assert meeting_consents.is_for_meeting(fields, CALL, {VP}) is expected


# ── in the meeting's deletion ───────────────────────────────────────────────


class _Field:
    def __getattr__(self, _name):
        return self

    def args(self, **_kwargs):
        return self

    def select(self, *_args):
        return self


def _deletion(monkeypatch, order):
    """delete_meeting with every step recorded in ``order``."""
    for step in (
        "cleanup_virtual_participants",
        "delete_transcript_items",
        "delete_metering_records",
        "delete_keyframes",
        "delete_consent_evidence",
        "delete_chat_attachments",
        "delete_assistant_attachments",
        "delete_meeting_notifications",
        "delete_meeting_whiteboards",
        "release_storage_name",
    ):
        monkeypatch.setattr(index, step, lambda callid, step=step: order.append(step) or 0)
    monkeypatch.setattr(
        index, "delete_recordings_transcripts", lambda callid: order.append("files") or 0
    )
    monkeypatch.setattr(
        index, "delete_meeting_consents", lambda callid: order.append("consents") or {}
    )
    monkeypatch.setattr(index, "get_call_details", lambda *a: {"getCall": {}})
    monkeypatch.setattr(index, "delete_audio_recording", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "delete_video_recordings", lambda callid, url, _earlier: 0)
    monkeypatch.setattr(index, "record_recordings_deleted", lambda callid, files: True)
    monkeypatch.setattr(index, "delete_listed_row", lambda *a: False)
    monkeypatch.setattr(index, "dsl_gql", lambda *a: None)
    monkeypatch.setattr(index, "DSLMutation", lambda *a: None)
    session = types.SimpleNamespace(execute=lambda *_a: order.append("deleteCall"))
    return lambda: index.delete_meeting(session, _Field(), CALL, "cls#x", "x", "owner")


class FakeLambda:
    def __init__(self, fail=False):
        self.invoked = []
        self.fail = fail

    def invoke(self, **kwargs):
        if self.fail:
            raise RuntimeError("throttled")
        self.invoked.append(kwargs)


def test_consents_go_first_and_the_knowledge_base_is_asked_after_the_files(monkeypatch) -> None:
    order = []
    run = _deletion(monkeypatch, order)
    fake = FakeLambda()
    monkeypatch.setattr(index, "lambda_client", fake)
    monkeypatch.setattr(index, "TRANSCRIPT_KB_ID", "KB12345678")
    monkeypatch.setattr(index, "TRANSCRIPT_DELETION_FUNCTION_ARN", "arn:aws:lambda:::function:td")
    real = index.request_knowledge_base_removal
    monkeypatch.setattr(
        index, "request_knowledge_base_removal", lambda callid: order.append("kb") or real(callid)
    )
    run()
    # Before the Virtual Participants' records go, whose lists name people.
    assert order[0] == "consents"
    assert order.index("kb") > order.index("files")
    assert order.index("kb") < order.index("deleteCall")
    (call,) = fake.invoked
    assert call["FunctionName"] == "arn:aws:lambda:::function:td"
    assert call["InvocationType"] == "Event"
    assert json.loads(call["Payload"]) == {"CallId": CALL, "Trigger": "meeting-deleted"}


def test_a_deployment_without_the_knowledge_base_asks_nothing(monkeypatch) -> None:
    fake = FakeLambda()
    monkeypatch.setattr(index, "lambda_client", fake)
    monkeypatch.setattr(index, "TRANSCRIPT_KB_ID", "")
    monkeypatch.setattr(index, "TRANSCRIPT_DELETION_FUNCTION_ARN", "arn:aws:lambda:::function:td")
    assert index.request_knowledge_base_removal(CALL) is False
    assert fake.invoked == []


def test_a_request_that_cannot_be_made_keeps_the_meeting_record(monkeypatch) -> None:
    order = []
    run = _deletion(monkeypatch, order)
    monkeypatch.setattr(index, "lambda_client", FakeLambda(fail=True))
    monkeypatch.setattr(index, "TRANSCRIPT_KB_ID", "KB12345678")
    monkeypatch.setattr(index, "TRANSCRIPT_DELETION_FUNCTION_ARN", "arn:aws:lambda:::function:td")
    with pytest.raises(RuntimeError, match="throttled"):
        run()
    # Deleting it again asks again.
    assert "deleteCall" not in order


def test_consents_that_cannot_be_removed_keep_the_meeting(monkeypatch) -> None:
    order = []
    run = _deletion(monkeypatch, order)

    def refuse(callid):
        raise RuntimeError("could not read")

    monkeypatch.setattr(index, "delete_meeting_consents", refuse)
    with pytest.raises(RuntimeError, match="could not read"):
        run()
    assert order == []


def test_the_wrapper_reads_the_record_unless_it_expired(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(index, "_read_meeting", lambda callid: MEETING)
    monkeypatch.setattr(index, "VP_TABLE_NAME", None)
    monkeypatch.setattr(
        index.meeting_consents,
        "delete_meeting_consents",
        lambda table, callid, meeting, vps: seen.append((callid, meeting, vps)) or {},
    )
    index.delete_meeting_consents(CALL)
    index.delete_meeting_consents(CALL, expired=True)
    assert seen == [(CALL, MEETING, []), (CALL, None, [])]


# ── one read for a batch ────────────────────────────────────────────────────


def test_a_batch_reads_the_index_and_the_virtual_participants_once(table) -> None:
    scans = []

    def read_vps():
        scans.append(1)
        return [*VPS, {"id": "vp-9", "CallId": "Another meeting"}, {"id": "vp-0"}]

    lookups = meeting_consents.BatchLookups(table, read_vps)
    first = meeting_consents.delete_meeting_consents(
        table, CALL, MEETING, lookups.vps(CALL), lookups.givers(CALL)
    )
    reads = table.index_queries
    assert lookups.vps("Another meeting") == [{"id": "vp-9", "CallId": "Another meeting"}]
    assert lookups.givers("Another meeting") == {"ann@example.com"}
    assert lookups.vps("No such meeting") == [] and lookups.givers("No such meeting") == set()
    # The second meeting's lookups read nothing more.
    assert scans == [1]
    assert table.index_queries == reads
    # And the batch's answer is the one a single deletion gets.
    assert first == {"requests": 2, "consents": 3, "standingConsentsUntied": 2}


def test_expired_records_of_one_batch_share_their_lookups(monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(index, "_read_meeting", lambda call_id: None)
    monkeypatch.setattr(index, "delete_consent_evidence", lambda call_id: 0)
    monkeypatch.setattr(
        index,
        "delete_meeting_consents",
        lambda call_id, expired=False, lookups=None: seen.append((call_id, expired, lookups)),
    )
    ttl = {"type": "Service", "principalId": "dynamodb.amazonaws.com"}
    records = [
        {
            "eventName": "REMOVE",
            "userIdentity": ttl,
            "dynamodb": {"Keys": {"PK": {"S": f"c#{c}"}, "SK": {"S": f"c#{c}"}}},
        }
        for c in ("m1", "m2")
    ]
    assert index.handle_expired_meetings(records) == []
    assert [(c, e) for c, e, _ in seen] == [("m1", True), ("m2", True)]
    assert seen[0][2] is seen[1][2] is not None
