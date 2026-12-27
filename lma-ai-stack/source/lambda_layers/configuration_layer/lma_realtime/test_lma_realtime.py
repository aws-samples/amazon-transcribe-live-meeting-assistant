# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of lma_realtime: filters, subscribe checks, publishing, journal, revocation.

No AWS: the store is a MemoryStore (DynamoStore's requests are checked with a
botocore Stubber) and the sender records what it was given.
"""

from __future__ import annotations

import itertools
import json

import boto3
import pytest
from botocore.stub import Stubber
from lma_api import errors, specs

from lma_realtime import filters, journal, keys, references, subscribe
from lma_realtime.publisher import MAX_FRAME_BYTES, Publisher, coalesce
from lma_realtime.sender import RecordingSender
from lma_realtime.store import DynamoStore, MemoryStore

OWNER = "owner@example.com"
LISTED = "bob@example.com"
OTHER = "alice@example.com"
STRANGER = "carol@example.com"
NOW = 1_800_000_000.0

PLANS = specs.subscription_map()["subscriptions"]


def identity(username: str, *groups: str) -> dict:
    return {"username": username, "groups": list(groups), "sub": f"s-{username}"}


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def subscriber(store, connection, sub_id, field, username, role, args=None, token_exp=NOW + 3600):
    store.put_connection(
        connection, {"Username": username, "Role": role, "TokenExp": token_exp}, now=NOW
    )
    return store.put_subscription(
        connection,
        sub_id,
        field,
        (args or {}).get("CallId"),
        {"Username": username, "Role": role, "Args": args or {}, "TokenExp": token_exp},
        now=NOW,
    )


class Source:
    """The tables changesSince reads referenced items from: (table, key) -> item."""

    def __init__(self) -> None:
        self.items: dict = {}
        self.reads: list = []

    @staticmethod
    def _key(table: str, item: dict) -> dict:
        if table == references.VIRTUAL_PARTICIPANTS:
            return {"id": item["id"]}
        return {"PK": item["PK"], "SK": item["SK"]}

    def put(self, item: dict, table: str = references.EVENT_SOURCING) -> dict:
        # The item itself, so a test changes it in place as a write would.
        self.items[references.key_id(table, self._key(table, item))] = item
        return item

    def delete(self, item: dict, table: str = references.EVENT_SOURCING) -> None:
        self.items.pop(references.key_id(table, self._key(table, item)), None)

    def delete_partition(self, pk: str) -> None:
        for found in [k for k, v in self.items.items() if v.get("PK") == pk]:
            del self.items[found]

    def read(self, table: str, item_keys: list) -> list:
        self.reads.append((table, len(item_keys)))
        found = [self.items.get(references.key_id(table, key)) for key in item_keys]
        return [dict(item) for item in found if item]


def publisher(store, sender=None, clock=None) -> Publisher:
    clock = clock or Clock()
    return Publisher(
        store, sender or RecordingSender(), sequence=keys.SequenceSource("w1", clock), clock=clock
    )


# ── filters ─────────────────────────────────────────────────────────────────

USERNAMES = [
    OWNER,
    LISTED,
    OTHER,
    STRANGER,
    "ob@example.com",
    "bob@example.co",
    f"{OTHER}, {LISTED}",
    f"[{LISTED}",
]
PUBLISHED = [
    f"[{LISTED}]",
    f"[{LISTED}, {OTHER}]",
    f"[{OTHER}, {LISTED}]",
    f"[{OTHER}, {LISTED}, x]",
    "",
    None,
]


@pytest.mark.parametrize("username,published", list(itertools.product(USERNAMES, PUBLISHED)))
def test_family_a_delivers_exactly_what_subscription_js_filtered(username, published) -> None:
    """matches() agrees with the filter subscription.js set (held to AppSync's
    rendering in lma-ai-stack/test), on every name and published value."""
    rules = filters.appsync_filter(identity(username, "User"))
    message = {"CallId": "c1", "Owner": OWNER, "SharedWith": published}
    plan = PLANS["onUpdateCall"]
    sub = {"Username": username, "Role": "User", "Args": {}}
    assert filters.matches(plan, sub, message) == filters.apply_appsync_filter(rules, message)


def test_an_admin_receives_every_meeting_message_but_only_their_own_chat() -> None:
    admin = {"Username": "admin@example.com", "Role": "Admin", "Args": {"CallId": "c1"}}
    assert filters.matches(PLANS["onUpdateCall"], admin, {"CallId": "c1", "Owner": OWNER})
    assert not filters.matches(PLANS["onUpdateCall"], admin, {"CallId": "c2", "Owner": OWNER})
    chat = {"CallId": "c1", "MessageId": "m1", "Requester": OWNER}
    assert not filters.matches(PLANS["onSendChatMessage"], admin, chat)
    mine = {"Username": OWNER, "Role": "User", "Args": {"CallId": "c1"}}
    assert filters.matches(PLANS["onSendChatMessage"], mine, chat)


def test_a_chat_token_reaches_only_the_message_it_belongs_to() -> None:
    sub = {"Username": OWNER, "Role": "User", "Args": {"CallId": "c1", "MessageId": "m1"}}
    assert filters.matches(
        PLANS["onAddChatToken"], sub, {"CallId": "c1", "MessageId": "m1", "Requester": OWNER}
    )
    assert not filters.matches(
        PLANS["onAddChatToken"], sub, {"CallId": "c1", "MessageId": "m2", "Requester": OWNER}
    )


def test_the_participant_transcript_leaves_out_the_assistant_channels() -> None:
    sub = {"Username": LISTED, "Role": "Participant", "Args": {"CallId": "c1"}}
    plan = PLANS["onAddParticipantTranscriptSegment"]
    segment = {"CallId": "c1", "SharedWith": f"[{LISTED}]", "Channel": "CALLER"}
    assert filters.matches(plan, sub, segment)
    assert not filters.matches(plan, sub, {**segment, "Channel": "AGENT_ASSISTANT"})
    assert not filters.matches(plan, sub, {**segment, "SharedWith": f"[{OTHER}]"})
    # A Participant who owns the meeting is still only admitted as an entry.
    owner = {"Username": OWNER, "Role": "Participant", "Args": {"CallId": "c1"}}
    assert not filters.matches(plan, owner, {**segment, "Owner": OWNER})


def test_an_unshare_notice_matches_a_whole_entry_only() -> None:
    plan = PLANS["onUnshareCall"]
    for name, expected in ((LISTED, True), ("ob@example.com", False), ("bob", False)):
        sub = {"Username": name, "Role": "User", "Args": {}}
        assert (
            filters.matches(plan, sub, {"CallId": "c1", "SharedWith": f"[{OTHER}, {LISTED}]"})
            is expected
        )


# ── subscribe ───────────────────────────────────────────────────────────────


def _reader(meeting):
    return lambda call_id: meeting


MEETING = {"PK": "c#c1", "SK": "c#c1", "CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}


def test_a_role_the_field_does_not_name_is_refused() -> None:
    with pytest.raises(errors.ApiError) as raised:
        subscribe.check(
            "onUpdateCall", identity(LISTED, "Participant"), "Participant", {}, _reader(MEETING)
        )
    assert (
        raised.value.body()["errors"][0]["message"]
        == "Not Authorized to access onUpdateCall on type Subscription"
    )


def test_a_required_argument_must_be_given() -> None:
    with pytest.raises(errors.ApiError) as raised:
        subscribe.check(
            "onAddTranscriptSegment", identity(OWNER, "User"), "User", {}, _reader(MEETING)
        )
    assert raised.value.error_type == "ValidationError"


@pytest.mark.parametrize(
    "field,caller,role,meeting,allowed",
    [
        ("onUpdateCall", OWNER, "User", MEETING, True),
        ("onUpdateCall", STRANGER, "User", MEETING, False),
        ("onUpdateCall", STRANGER, "User", None, True),  # not created yet: filtered per message
        ("onSendChatMessage", LISTED, "User", MEETING, True),
        ("onSendChatMessage", STRANGER, "User", MEETING, False),
        ("onSendChatMessage", OWNER, "User", None, False),
        ("onSendChatMessage", "admin@example.com", "Admin", None, True),
        ("onAddChatToken", LISTED, "Participant", MEETING, True),
        ("onAddChatToken", OWNER, "Participant", MEETING, False),
        ("onAddParticipantTranscriptSegment", LISTED, "Participant", MEETING, True),
        ("onAddParticipantTranscriptSegment", STRANGER, "Participant", MEETING, False),
        ("onAddParticipantTranscriptSegment", LISTED, "Participant", None, False),
    ],
)
def test_the_meeting_access_check_when_subscribing(field, caller, role, meeting, allowed) -> None:
    args = {"CallId": "c1", "MessageId": "m1"} if field == "onAddChatToken" else {"CallId": "c1"}
    check = lambda: subscribe.check(field, identity(caller, role), role, args, _reader(meeting))  # noqa: E731
    if allowed:
        assert check()["CallId"] == "c1"
    else:
        with pytest.raises(errors.ApiError) as raised:
            check()
        assert raised.value.status == 403


def test_a_participant_name_holding_a_separator_cannot_open_the_transcript() -> None:
    name = f"{LISTED},x"
    meeting = {**MEETING, "SharedWith": [name]}
    with pytest.raises(errors.ApiError):
        subscribe.check(
            "onAddParticipantTranscriptSegment",
            identity(name, "Participant"),
            "Participant",
            {"CallId": "c1"},
            _reader(meeting),
        )


# ── publishing ──────────────────────────────────────────────────────────────


def test_a_meeting_update_reaches_its_owner_and_entries_and_no_one_else() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k-owner", "s1", "onUpdateCall", OWNER, "User", {"CallId": "c1"})
    subscriber(store, "k-listed", "s1", "onUpdateCall", LISTED, "User")
    subscriber(store, "k-stranger", "s1", "onUpdateCall", STRANGER, "User")
    subscriber(store, "k-admin", "s1", "onUpdateCall", "admin@example.com", "Admin")
    subscriber(store, "k-other-meeting", "s1", "onUpdateCall", OWNER, "User", {"CallId": "c2"})
    result = {
        "PK": "c#c1",
        "SK": "c#c1",
        "CallId": "c1",
        "Owner": OWNER,
        "SharedWith": f"[{LISTED}]",
        "Status": "ENDED",
        "CreatedAt": "x",
        "UpdatedAt": "y",
        "Internal": "never sent",
    }
    report = publisher(store, sender).publish("updateCallStatus", result)
    assert sorted(c for c, _ in sender.sent) == ["k-admin", "k-listed", "k-owner"]
    frame = sender.frames("k-owner")[0]
    assert frame["type"] == "data" and frame["id"] == "s1" and frame["data"]["Status"] == "ENDED"
    assert "Internal" not in frame["data"]
    assert report.journaled >= 1


def test_the_journal_records_the_meeting_and_each_readers_list() -> None:
    store = MemoryStore()
    result = {"CallId": "c1", "Owner": OWNER, "SharedWith": f"[{LISTED}]", "Status": "ENDED"}
    publisher(store).publish("updateCallStatus", result)
    assert store.query(keys.meeting_journal("c1"))
    for user in (OWNER, LISTED):
        assert store.query(keys.list_journal(user)), user
    assert store.query(keys.ADMIN_JOURNAL)
    assert not store.query(keys.list_journal("@admin"))
    assert not store.query(keys.list_journal(STRANGER))


def test_partials_are_coalesced_and_not_journaled() -> None:
    results = [
        {"CallId": "c1", "SegmentId": "a", "IsPartial": True, "Transcript": "he"},
        {"CallId": "c1", "SegmentId": "a", "IsPartial": True, "Transcript": "hel"},
        {"CallId": "c1", "SegmentId": "b", "IsPartial": False, "Transcript": "done"},
        {"CallId": "c1", "SegmentId": "a", "IsPartial": True, "Transcript": "hello"},
    ]
    assert [r["Transcript"] for r in coalesce("addTranscriptSegment", results)] == ["done", "hello"]
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k1", "s1", "onAddTranscriptSegment", OWNER, "User", {"CallId": "c1"})
    segments = [
        {
            **r,
            "Owner": OWNER,
            "SharedWith": "",
            "Channel": "CALLER",
            "PK": "trs#c1",
            "SK": r["SegmentId"],
            "StartTime": 0,
            "EndTime": 1,
            "Status": "STARTED",
            "CreatedAt": "x",
            "UpdatedAt": "y",
        }
        for r in results
    ]
    publisher(store, sender).publish_batch("addTranscriptSegment", segments)
    (frame,) = sender.frames("k1")
    assert [item["data"]["Transcript"] for item in frame["batch"]] == ["done", "hello"]
    journaled = store.query(keys.meeting_journal("c1"))
    assert [json.loads(e["Refs"])["onAddTranscriptSegment"] for e in journaled] == [
        {"row": {"table": "EventSourcingTable", "key": {"PK": "trs#c1", "SK": "s#b"}}}
    ]


def test_chat_tokens_are_not_journaled_until_the_completion_marker() -> None:
    store = MemoryStore()
    publisher(store).publish(
        "addChatToken", {"CallId": "c1", "MessageId": "m1", "Token": "x", "Requester": OWNER}
    )
    assert not [k for k in store.items if k[0].startswith("j#")]


def test_the_completion_marker_is_journaled_for_the_person_who_asked_only() -> None:
    store, clock = MemoryStore(), Clock()
    pub = publisher(store, clock=clock)
    start = {
        user: journal.changes_since(
            store,
            identity(user, "User"),
            "User",
            call_id="c1",
            since=None,
            read_meeting=_reader(MEETING),
            clock=clock,
        )["cursor"]
        for user in (OWNER, LISTED)
    }
    clock.now += 10
    marker = {
        "CallId": "c1",
        "MessageId": "m1",
        "Token": "The whole answer.",
        "IsComplete": True,
        "Sequence": 3,
        "Requester": OWNER,
    }
    pub.publish("addChatToken", {**marker, "Token": "The", "IsComplete": False, "Sequence": 1})
    pub.publish("addChatToken", marker)

    def read(user):
        return journal.changes_since(
            store,
            identity(user, "User"),
            "User",
            call_id="c1",
            since=start[user],
            fields=["onAddChatToken"],
            read_meeting=_reader(MEETING),
            clock=clock,
        )["items"]

    assert [(i["field"], i["data"]["Token"], i["data"]["IsComplete"]) for i in read(OWNER)] == [
        ("onAddChatToken", "The whole answer.", True)
    ]
    # A meeting reader who did not ask gets nothing of someone else's chat.
    assert read(LISTED) == []


def test_the_participant_transcript_carries_only_its_allowed_fields() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(
        store,
        "k1",
        "s1",
        "onAddParticipantTranscriptSegment",
        LISTED,
        "Participant",
        {"CallId": "c1"},
    )
    segment = {
        "CallId": "c1",
        "SegmentId": "a",
        "IsPartial": False,
        "Transcript": "hi",
        "Channel": "CALLER",
        "Owner": OWNER,
        "SharedWith": f"[{LISTED}]",
        "Sentiment": "POSITIVE",
        "PK": "trs#c1",
        "SK": "a",
    }
    publisher(store, sender).publish("addTranscriptSegment", segment)
    (frame,) = sender.frames("k1")
    assert set(frame["data"]) <= set(PLANS["onAddParticipantTranscriptSegment"]["fields"])
    assert "Owner" not in frame["data"] and "Sentiment" not in frame["data"]


def test_a_large_message_is_sent_as_a_stub() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k1", "s1", "onUpdateCall", OWNER, "User", {"CallId": "c1"})
    big = {"CallId": "c1", "Owner": OWNER, "CallSummaryText": "x" * (MAX_FRAME_BYTES + 10)}
    publisher(store, sender).publish("addCallSummaryText", big)
    (frame,) = sender.frames("k1")
    assert frame["type"] == "stub" and frame["ref"] == {"CallId": "c1"}


def test_a_batch_too_large_for_one_frame_is_split_and_only_an_oversized_item_stubbed() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k1", "s1", "onAddTranscriptSegment", OWNER, "User", {"CallId": "c1"})
    third = MAX_FRAME_BYTES // 3
    segments = [
        {
            "CallId": "c1",
            "SegmentId": f"s{i}",
            "IsPartial": False,
            "Owner": OWNER,
            "Channel": "CALLER",
            "Transcript": "x" * (MAX_FRAME_BYTES + 10 if i == 3 else third),
        }
        for i in range(6)
    ]
    publisher(store, sender).publish_batch("addTranscriptSegment", segments)
    frames = sender.frames("k1")
    delivered = []
    for frame in frames:
        assert len(json.dumps(frame).encode()) <= MAX_FRAME_BYTES + 1000
        if frame["type"] == "stub":
            delivered.append(("stub", frame["ref"]["SegmentId"]))
        else:
            for item in frame.get("batch") or [frame]:
                delivered.append(("data", item["data"]["SegmentId"]))
    assert delivered == [
        ("data", "s0"),
        ("data", "s1"),
        ("data", "s2"),
        ("stub", "s3"),
        ("data", "s4"),
        ("data", "s5"),
    ]


def test_results_past_the_budget_are_journaled_and_counted_not_sent() -> None:
    clock = Clock()

    class Slow(MemoryStore):
        def subscriptions(self, field, call_id):
            clock.now += 1  # each lookup takes a second
            return super().subscriptions(field, call_id)

    store, sender = Slow(), RecordingSender()
    subscriber(store, "k1", "s1", "onAddTranscriptSegment", OWNER, "User", {"CallId": "c1"})
    segments = [
        {
            "CallId": f"c{i}",
            "SegmentId": "s",
            "IsPartial": False,
            "Owner": OWNER,
            "Channel": "CALLER",
        }
        for i in (1, 2, 3)
    ]
    report = publisher(store, sender, clock=clock).publish_batch("addTranscriptSegment", segments)
    assert report.over_budget and report.failures >= 1
    assert all(store.query(keys.meeting_journal(f"c{i}")) for i in (1, 2, 3))


def test_an_expired_token_gets_reauth_and_its_connection_is_removed() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k1", "s1", "onUpdateCall", OWNER, "User", token_exp=NOW - 400)
    publisher(store, sender).publish("updateCallStatus", {"CallId": "c1", "Owner": OWNER})
    assert sender.frames("k1") == [{"type": "reauth"}]
    assert store.connection("k1") is None and not store.subscriptions("onUpdateCall", "c1")


def test_a_gone_connection_is_removed() -> None:
    store, sender = MemoryStore(), RecordingSender(gone={"k1"})
    subscriber(store, "k1", "s1", "onUpdateCall", OWNER, "User")
    report = publisher(store, sender).publish("updateCallStatus", {"CallId": "c1", "Owner": OWNER})
    assert report.gone == ["k1"] and store.connection("k1") is None


def test_a_gone_connection_is_logged(caplog) -> None:
    store, sender = MemoryStore(), RecordingSender(gone={"k1"})
    subscriber(store, "k1", "s1", "onUpdateCall", OWNER, "User")
    with caplog.at_level("INFO", logger="lma_realtime.publisher"):
        publisher(store, sender).publish("updateCallStatus", {"CallId": "c1", "Owner": OWNER})
    assert "1 connections had gone" in caplog.text


def test_a_publish_never_raises() -> None:
    class Broken(MemoryStore):
        def subscriptions(self, field, call_id):
            raise RuntimeError("unavailable")

    report = publisher(Broken()).publish("updateCallStatus", {"CallId": "c1", "Owner": OWNER})
    assert report.failures == 1


# ── changesSince ────────────────────────────────────────────────────────────


def _segment(segment_id: str, text: str, **extra) -> dict:
    return {
        "PK": "trs#c1",
        "SK": f"s#{segment_id}",
        "CallId": "c1",
        "SegmentId": segment_id,
        "StartTime": 0,
        "EndTime": 1,
        "Transcript": text,
        "IsPartial": False,
        "Channel": "CALLER",
        "Owner": OWNER,
        "SharedWith": [LISTED],
        "CreatedAt": "x",
        **extra,
    }


def test_changes_since_answers_what_reached_the_caller_after_the_cursor() -> None:
    store, clock, source = MemoryStore(), Clock(), Source()
    pub = publisher(store, clock=clock)
    start = journal.changes_since(
        store,
        identity(LISTED, "User"),
        "User",
        call_id="c1",
        since=None,
        read_meeting=_reader(MEETING),
        clock=clock,
    )
    assert start["items"] == []
    clock.now += 10
    pub.publish(
        "updateCallStatus",
        source.put({**MEETING, "SharedWith": f"[{LISTED}]", "Status": "ENDED"}),
    )
    page = journal.changes_since(
        store,
        identity(LISTED, "User"),
        "User",
        call_id="c1",
        since=start["cursor"],
        fields=["onUpdateCall"],
        read_meeting=_reader(MEETING),
        read_items=source.read,
        clock=clock,
    )
    assert [(i["field"], i["data"]["Status"]) for i in page["items"]] == [("onUpdateCall", "ENDED")]
    assert page["cursor"] > start["cursor"] and page["more"] is False


def test_changes_since_refuses_a_meeting_the_caller_cannot_read() -> None:
    with pytest.raises(errors.ApiError) as raised:
        journal.changes_since(
            MemoryStore(),
            identity(STRANGER, "User"),
            "User",
            call_id="c1",
            since=None,
            read_meeting=_reader(MEETING),
        )
    assert raised.value.status == 403


def test_changes_since_reads_the_callers_own_list() -> None:
    store = MemoryStore()
    pub = publisher(store)
    pub.publish("createCall", {"CallId": "c1", "Owner": OWNER, "SharedWith": f"[{LISTED}]"})
    since = keys.seq_floor(int(NOW * 1000) - 1000)
    mine = journal.changes_since(
        store, identity(STRANGER, "User"), "User", scope="list", since=since, clock=Clock()
    )
    assert mine["items"] == []
    listed = journal.changes_since(
        store, identity(LISTED, "User"), "User", scope="list", since=since, clock=Clock()
    )
    assert [i["field"] for i in listed["items"]] == ["onCreateCall"]


def test_changes_since_pages_through_more_than_a_page_within_the_overlap() -> None:
    """Many entries within five seconds: each page continues after the last one
    read, so the client reaches the end and sees every entry once."""
    store, clock, source = MemoryStore(), Clock(), Source()
    pub = publisher(store, clock=clock)
    start = journal.changes_since(
        store,
        identity(OWNER, "User"),
        "User",
        call_id="c1",
        since=None,
        read_meeting=_reader(MEETING),
        clock=clock,
    )
    for i in range(23):
        pub.publish("addTranscriptSegment", source.put(_segment(f"s{i}", f"S{i}")))
    seen, cursor, pages = [], start["cursor"], 0
    while True:
        page = journal.changes_since(
            store,
            identity(OWNER, "User"),
            "User",
            call_id="c1",
            since=cursor,
            fields=["onAddTranscriptSegment"],
            read_meeting=_reader(MEETING),
            read_items=source.read,
            limit=5,
            clock=clock,
        )
        seen += [item["data"]["Transcript"] for item in page["items"]]
        cursor, pages = page["cursor"], pages + 1
        assert pages < 10, "paging did not advance"
        if not page["more"]:
            break
    assert seen == [f"S{i}" for i in range(23)]


# ── the journal holds references (references.py) ────────────────────────────

SECRET = "words spoken in the meeting"


class Meeting:
    """One meeting's items in a Source, its journal, and changesSince over it."""

    def __init__(self) -> None:
        self.store, self.clock, self.source = MemoryStore(), Clock(), Source()
        self.pub = publisher(self.store, clock=self.clock)
        self.record = self.source.put(
            {**MEETING, "SharedWith": f"[{LISTED}]", "Status": "STARTED", "MeetingContext": SECRET}
        )
        self.since = keys.seq_floor(int(NOW * 1000) - 1000)

    def read(self, user=OWNER, role="User", fields=None, scope=None) -> list:
        groups = ("Admin",) if role == "Admin" else (role,)
        page = journal.changes_since(
            self.store,
            identity(user, *groups),
            role,
            call_id=None if scope else "c1",
            scope=scope,
            since=self.since,
            fields=fields,
            read_meeting=lambda call_id: self.source.items.get(
                references.key_id(
                    references.EVENT_SOURCING, {"PK": f"c#{call_id}", "SK": f"c#{call_id}"}
                )
            ),
            read_items=self.source.read,
            clock=self.clock,
        )
        return page["items"]

    def journal_text(self) -> str:
        return json.dumps([v for k, v in self.store.items.items() if k[0].startswith("j#")])

    def stream(self, *texts: str) -> list:
        segments = [self.source.put(_segment(f"s{i}", text)) for i, text in enumerate(texts)]
        self.pub.publish_batch("addTranscriptSegment", segments)
        return segments


def _texts(items: list) -> list:
    return [i["data"].get("Transcript") for i in items if "data" in i]


def test_every_journaled_field_has_a_reference_rule() -> None:
    for name, plan in PLANS.items():
        if plan.get("journal"):
            assert references.kind(name) in (references.ROW, references.STUB, references.INLINE), (
                name
            )
    assert references.kind("onUpdateCall") == "row"
    assert references.kind("onMeetingWhiteboard") == "stub"
    assert references.kind("onAddChatToken") == "inline"
    assert references.kind("onSendChatMessage") is None


def test_the_journal_holds_no_transcript_text_or_meeting_content() -> None:
    meeting = Meeting()
    meeting.stream(SECRET)
    meeting.pub.publish("updateCallSummaryText", {**meeting.record, "CallSummaryText": SECRET})
    meeting.pub.publish(
        "addVideoKeyframe",
        meeting.source.put(
            {"PK": "kf#c1", "SK": "f#f1", "CallId": "c1", "FrameId": "f1", "SlideText": SECRET}
        ),
    )
    meeting.pub.publish(
        "updateMeetingWhiteboard",
        {"CallId": "c1", "WhiteboardId": "w1", "Owner": OWNER, "Panels": [{"Content": SECRET}]},
    )
    meeting.pub.publish(
        "updateVirtualParticipant",
        {"id": "vp1", "Owner": OWNER, "meetingName": SECRET, "CallId": "c1"},
    )
    assert meeting.store.query(keys.meeting_journal("c1"))
    assert SECRET not in meeting.journal_text()
    # Read back from the items, as they are.
    assert _texts(meeting.read(fields=["onAddTranscriptSegment"])) == [SECRET]


def test_a_segment_deleted_by_the_transcript_deletion_is_not_answered() -> None:
    """transcript_deletion removes every item under ``trs#<CallId>`` and stamps
    the meeting; changesSince with a cursor from before answers none of it."""
    meeting = Meeting()
    meeting.stream("first line", "second line")
    assert _texts(meeting.read()) == ["first line", "second line"]
    meeting.source.delete_partition("trs#c1")
    meeting.record["TranscriptDeletedAt"] = "2027-01-15T08:00:00Z"
    assert _texts(meeting.read()) == []
    assert _texts(meeting.read(user=LISTED)) == []
    assert _texts(meeting.read(user=LISTED, role="Participant")) == []


def test_a_segment_deleted_on_its_own_is_not_answered() -> None:
    """deleteTranscriptSegment removes one row: that line alone is left out."""
    meeting = Meeting()
    first, _ = meeting.stream("kept", "removed")
    meeting.source.delete(_segment("s1", ""))
    assert _texts(meeting.read()) == [first["Transcript"]]


def test_a_deleted_meeting_is_refused_and_leaves_nothing_in_the_lists() -> None:
    """deleteCall and deleteMeetings remove the meeting's record and partitions:
    its journal is refused, and the lists' entries for it answer no content."""
    meeting = Meeting()
    meeting.stream(SECRET)
    meeting.pub.publish("updateCallStatus", {**meeting.record, "Status": "ENDED"})
    listed = [i for i in meeting.read(user=LISTED, scope="list") if i["field"] == "onUpdateCall"]
    assert listed and listed[0]["data"]["MeetingContext"] == SECRET
    for pk in ("c#c1", "trs#c1"):
        meeting.source.delete_partition(pk)
    meeting.pub.publish("deleteCall", {"CallId": "c1", "Owner": OWNER, "SharedWith": f"[{LISTED}]"})
    with pytest.raises(errors.ApiError):
        meeting.read()
    for user, role in ((OWNER, "User"), (LISTED, "User"), ("admin@example.com", "Admin")):
        items = meeting.read(user=user, role=role, scope="list")
        assert [i["field"] for i in items] == ["onDeleteCall"], (user, items)
        assert SECRET not in json.dumps(items)


def test_an_item_past_its_retention_is_not_answered_before_dynamodb_removes_it() -> None:
    meeting = Meeting()
    meeting.stream("expired line", "current line")
    meeting.source.items[
        references.key_id(references.EVENT_SOURCING, {"PK": "trs#c1", "SK": "s#s0"})
    ]["ExpiresAfter"] = int(NOW) - 1
    assert _texts(meeting.read()) == ["current line"]


def test_an_entry_past_its_own_expiry_is_not_answered() -> None:
    meeting = Meeting()
    meeting.stream("a line")
    for key, item in list(meeting.store.items.items()):
        if key[0].startswith("j#"):
            meeting.store.items[key] = {**item, "ExpiresAt": int(NOW) - 1}
    assert meeting.read() == []


def test_the_answer_marker_is_kept_briefly_and_not_after_the_transcript_is_deleted() -> None:
    meeting = Meeting()
    marker = {
        "CallId": "c1",
        "MessageId": "m1",
        "Token": SECRET,
        "IsComplete": True,
        "Sequence": 3,
        "Requester": OWNER,
    }
    meeting.pub.publish("addChatToken", marker)
    (entry,) = meeting.store.query(keys.meeting_journal("c1"))
    assert entry["ExpiresAt"] == int(NOW) + keys.CHAT_ANSWER_TTL_SECONDS
    assert [i["data"]["Token"] for i in meeting.read(fields=["onAddChatToken"])] == [SECRET]
    # Past its fifteen minutes, whether or not DynamoDB has removed it.
    meeting.clock.now += keys.CHAT_ANSWER_TTL_SECONDS
    assert meeting.read(fields=["onAddChatToken"]) == []
    meeting.clock.now = NOW + 60
    assert meeting.read(fields=["onAddChatToken"])
    # The transcript deleted after the answer: not answered.
    meeting.record["TranscriptDeletionLastRunAt"] = "2027-01-15T08:01:00.000Z"
    assert meeting.read(fields=["onAddChatToken"]) == []


def test_an_item_named_by_several_entries_is_answered_once_as_it_is_now() -> None:
    meeting = Meeting()
    for status in ("STARTED", "TRANSCRIBING", "ENDED"):
        meeting.record["Status"] = status
        meeting.pub.publish("updateCallStatus", dict(meeting.record))
    items = meeting.read(fields=["onUpdateCall"])
    assert [i["data"]["Status"] for i in items] == ["ENDED"]
    assert items[0]["seq"] == meeting.store.last(keys.meeting_journal("c1"))["SK"]
    assert meeting.source.reads == [("EventSourcingTable", 1)]


def test_a_list_answers_meetings_as_they_are_shared_now() -> None:
    meeting = Meeting()
    meeting.pub.publish("updateCallStatus", dict(meeting.record))
    assert meeting.read(user=LISTED, scope="list")
    meeting.record["SharedWith"] = ""
    assert meeting.read(user=LISTED, scope="list") == []
    assert meeting.read(user=OWNER, scope="list")


def test_without_its_tables_changes_since_answers_no_referenced_item() -> None:
    meeting = Meeting()
    meeting.stream("a line")
    page = journal.changes_since(
        meeting.store,
        identity(OWNER, "User"),
        "User",
        call_id="c1",
        since=meeting.since,
        read_meeting=_reader(MEETING),
        clock=meeting.clock,
    )
    assert page["items"] == [] and page["cursor"] > meeting.since


def test_an_entry_written_before_references_is_read_from_its_item() -> None:
    """An entry of the earlier format carries the message: its keys are used and
    its content is not, so a deleted item is not answered from it either."""
    meeting = Meeting()
    seq = f"{int(NOW * 1000):013d}-old000-000001"
    meeting.store.put_journal(
        keys.meeting_journal("c1"),
        seq,
        {
            "Fields": ["onAddTranscriptSegment"],
            "Owner": OWNER,
            "SharedWith": f"[{LISTED}]",
            "Payload": json.dumps(
                {
                    "onAddTranscriptSegment": {
                        "CallId": "c1",
                        "SegmentId": "s0",
                        "Transcript": SECRET,
                    }
                }
            ),
        },
        now=NOW,
    )
    assert _texts(meeting.read()) == []
    meeting.source.put(_segment("s0", "as stored"))
    assert _texts(meeting.read()) == ["as stored"]


def test_a_virtual_participant_is_answered_without_its_meeting_password() -> None:
    meeting = Meeting()
    vp = {"id": "vp1", "Owner": OWNER, "status": "JOINING", "meetingPassword": "pw"}
    meeting.source.put(vp, references.VIRTUAL_PARTICIPANTS)
    meeting.pub.publish(
        "updateVirtualParticipant", {k: v for k, v in vp.items() if k != "meetingPassword"}
    )
    (item,) = meeting.read(scope="list")
    assert item["field"] == "onUpdateVirtualParticipant"
    assert item["data"]["status"] == "JOINING" and "meetingPassword" not in item["data"]
    assert item["data"]["hasMeetingPassword"] is True
    meeting.source.delete(vp, references.VIRTUAL_PARTICIPANTS)
    assert meeting.read(scope="list") == []


def test_a_notification_is_read_by_the_key_its_write_used() -> None:
    meeting = Meeting()
    created = "2027-01-15T08:00:00.000Z"
    row = meeting.source.put(
        {
            "PK": "nt#c1",
            "SK": f"n#{created}#n1",
            "CallId": "c1",
            "NotificationId": "n1",
            "Category": "guidance",
            "Title": SECRET,
            "CreatedAt": created,
            "Revision": 1,
        }
    )
    published = {k: v for k, v in row.items() if k not in ("PK", "SK")}
    meeting.pub.publish("publishMeetingNotification", {**published, "Owner": OWNER})
    (item,) = meeting.read(fields=["onMeetingNotification"])
    assert item["data"]["Title"] == SECRET and item["data"]["Created"] is True
    assert item["data"]["Owner"] == OWNER
    # The transcript deletion removes the transcript-bound categories.
    meeting.source.delete(row)
    assert meeting.read(fields=["onMeetingNotification"]) == []


def test_a_whiteboard_is_a_stub_and_its_deletion_a_marker_without_content() -> None:
    meeting = Meeting()
    board = {"CallId": "c1", "WhiteboardId": "w1", "Owner": OWNER, "Panels": [{"Content": SECRET}]}
    meeting.pub.publish("updateMeetingWhiteboard", board)
    meeting.pub.publish("deleteMeetingWhiteboard", {**board, "Deleted": True})
    items = meeting.read(fields=["onMeetingWhiteboard"])
    assert [("stub" in i, "data" in i) for i in items] == [(True, False), (False, True)]
    assert items[0]["stub"] == {"CallId": "c1", "WhiteboardId": "w1"}
    assert items[1]["data"] == {
        "CallId": "c1",
        "WhiteboardId": "w1",
        "Deleted": True,
        "Owner": OWNER,
    }
    assert SECRET not in json.dumps(items)


def test_an_item_too_large_for_the_answer_is_named_as_a_stub() -> None:
    meeting = Meeting()
    meeting.record["CallSummaryText"] = "x" * (journal.MAX_ITEM_BYTES + 10)
    meeting.pub.publish("updateCallSummaryText", dict(meeting.record))
    (item,) = meeting.read(fields=["onUpdateCall"])
    assert "data" not in item and item["stub"] == {"CallId": "c1"}


def test_an_answer_over_its_size_stops_at_an_entry_and_the_next_page_continues(
    monkeypatch,
) -> None:
    monkeypatch.setattr(journal, "PAGE_BYTES", 10_000)
    meeting = Meeting()
    texts = [f"{i:02d}" + "y" * 3_000 for i in range(12)]
    for i, text in enumerate(texts):
        meeting.pub.publish("addTranscriptSegment", meeting.source.put(_segment(f"s{i}", text)))
    seen, cursor, pages = [], meeting.since, 0
    while True:
        page = journal.changes_since(
            meeting.store,
            identity(OWNER, "User"),
            "User",
            call_id="c1",
            since=cursor,
            read_meeting=_reader(MEETING),
            read_items=meeting.source.read,
            clock=meeting.clock,
        )
        assert len(json.dumps(page["items"])) <= 10_000 + 4_000
        seen += _texts(page["items"])
        cursor, pages = page["cursor"], pages + 1
        assert pages < 20
        if not page["more"]:
            break
    assert seen == texts and pages > 1


def test_a_stub_named_by_several_entries_is_answered_once() -> None:
    meeting = Meeting()
    board = {"CallId": "c1", "WhiteboardId": "w1", "Owner": OWNER}
    for version in range(3):
        meeting.pub.publish("updateMeetingWhiteboard", {**board, "Version": version})
    items = meeting.read(fields=["onMeetingWhiteboard"])
    assert [i["stub"] for i in items] == [{"CallId": "c1", "WhiteboardId": "w1"}]


def test_a_listed_notification_follows_its_meetings_sharing_now() -> None:
    meeting = Meeting()
    created = "2027-01-15T08:00:00.000Z"
    row = meeting.source.put(
        {
            "PK": "nt#c1",
            "SK": f"n#{created}#n1",
            "CallId": "c1",
            "NotificationId": "n1",
            "Category": "system",
            "CreatedAt": created,
            "Revision": 1,
        }
    )
    published = {k: v for k, v in row.items() if k not in ("PK", "SK")}
    meeting.pub.publish(
        "publishMeetingNotification", {**published, "Owner": OWNER, "SharedWith": f"[{LISTED}]"}
    )
    assert [i["field"] for i in meeting.read(user=LISTED, scope="list")] == [
        "onMeetingNotification"
    ]
    meeting.record["SharedWith"] = ""
    assert meeting.read(user=LISTED, scope="list") == []
    assert meeting.read(user=OWNER, scope="list")
    meeting.source.delete_partition("c#c1")
    assert meeting.read(user=OWNER, scope="list") == []


def test_a_slow_connection_does_not_hold_the_write_past_its_budget() -> None:
    import threading
    import time as real_time

    release = threading.Event()

    class Slow(RecordingSender):
        def post(self, connection_id, data):
            if connection_id == "k-slow":
                release.wait(5)
            super().post(connection_id, data)

    store, sender = MemoryStore(), Slow()
    for i in range(40):
        subscriber(store, f"k{i}", "s1", "onUpdateCall", OWNER, "User")
    subscriber(store, "k-slow", "s1", "onUpdateCall", OWNER, "User")
    pub = Publisher(
        store, sender, sequence=keys.SequenceSource("w1"), workers=1, budget_seconds=0.2
    )
    began = real_time.monotonic()
    report = pub.publish("updateCallStatus", {"CallId": "c1", "Owner": OWNER})
    elapsed = real_time.monotonic() - began
    release.set()
    assert elapsed < 2, elapsed
    assert report.over_budget


def test_a_send_still_running_at_the_budget_is_counted_and_logged(caplog) -> None:
    import threading

    release = threading.Event()

    class Slow(RecordingSender):
        def post(self, connection_id, data):
            release.wait(5)
            super().post(connection_id, data)

    store, sender = MemoryStore(), Slow()
    subscriber(
        store, "k1", "s1", "onAddChatToken", OWNER, "User", {"CallId": "c1", "MessageId": "m1"}
    )
    pub = Publisher(
        store, sender, sequence=keys.SequenceSource("w1"), workers=1, budget_seconds=0.1
    )
    try:
        with caplog.at_level("WARNING", logger="lma_realtime.publisher"):
            report = pub.publish(
                "addChatToken",
                {"CallId": "c1", "MessageId": "m1", "Token": "x", "Requester": OWNER},
            )
    finally:
        release.set()
    assert report.late == 1 and report.failures == 0
    assert "1 sends still running at the time budget" in caplog.text


# ── revocation ──────────────────────────────────────────────────────────────


def test_unsharing_closes_the_subscriptions_it_no_longer_allows() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k-listed", "s1", "onSendChatMessage", LISTED, "User", {"CallId": "c1"})
    subscriber(store, "k-owner", "s1", "onSendChatMessage", OWNER, "User", {"CallId": "c1"})
    closed = publisher(store, sender).revoke_meeting("c1", {**MEETING, "SharedWith": []})
    assert [c[1] for c in closed] == ["k-listed"]
    assert sender.frames("k-listed") == [{"type": "complete", "id": "s1", "reason": "revoked"}]
    assert not sender.frames("k-owner")


def test_revocation_closes_exactly_the_subscription_it_judged() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k1", "s1", "onSendChatMessage", LISTED, "User", {"CallId": "c1"})
    store.put_subscription(
        "k1",
        "s2",
        "onSendChatMessage",
        "c2",
        {"Username": LISTED, "Role": "User", "Args": {"CallId": "c2"}, "TokenExp": NOW + 3600},
        now=NOW,
    )
    publisher(store, sender).revoke_meeting("c2", {**MEETING, "CallId": "c2", "SharedWith": []})
    assert [s[2] for s in store.subscriptions_of("k1")] == ["s1"]


def test_a_subscription_id_is_open_once_per_connection() -> None:
    store = MemoryStore()
    subscriber(store, "k1", "s1", "onUpdateCall", OWNER, "User", {"CallId": "c1"})
    with pytest.raises(ValueError):
        store.put_subscription("k1", "s1", "onUpdateCall", "c2", {}, now=NOW)


def test_deleting_a_meeting_completes_every_subscription_to_it() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k-owner", "s1", "onUpdateCall", OWNER, "User", {"CallId": "c1"})
    publisher(store, sender).revoke_meeting("c1", None)
    assert sender.frames("k-owner") == [{"type": "complete", "id": "s1", "reason": "deleted"}]


def test_closing_several_meetings_is_one_delivery_and_forgets_gone_connections() -> None:
    store, sender = MemoryStore(), RecordingSender(gone={"k2"})
    subscriber(store, "k1", "s1", "onSendChatMessage", LISTED, "User", {"CallId": "c1"})
    subscriber(store, "k2", "s1", "onSendChatMessage", LISTED, "User", {"CallId": "c2"})
    closed = publisher(store, sender).revoke_meetings([("c1", None), ("c2", None)])
    assert sorted(c[1] for c in closed) == ["k1", "k2"]
    assert sender.frames("k1") == [{"type": "complete", "id": "s1", "reason": "deleted"}]
    assert store.connection("k2") is None


def test_a_failure_with_one_meeting_does_not_stop_the_others(monkeypatch) -> None:
    class Flaky(MemoryStore):
        def query(self, pk, **kwargs):
            if "m#c1" in pk:
                raise RuntimeError("unavailable")
            return super().query(pk, **kwargs)

    counted = []
    monkeypatch.setattr(
        Publisher, "_metric", staticmethod(lambda failures, sink=None: counted.append(failures))
    )
    store, sender = Flaky(), RecordingSender()
    subscriber(store, "k2", "s1", "onSendChatMessage", LISTED, "User", {"CallId": "c2"})
    closed = publisher(store, sender).revoke_meetings([("c1", None), ("c2", None)])
    assert [c[1] for c in closed] == ["k2"] and sender.frames("k2")
    assert counted and counted[-1] >= 1


def test_a_subscription_that_cannot_be_deleted_has_its_connection_closed() -> None:
    class Stuck(MemoryStore):
        def delete_subscription_of(self, *args):
            raise RuntimeError("unavailable")

    store, sender = Stuck(), RecordingSender()
    subscriber(store, "k1", "s1", "onSendChatMessage", LISTED, "User", {"CallId": "c1"})
    closed = publisher(store, sender).revoke_meetings([("c1", {**MEETING, "SharedWith": []})])
    assert closed == [] and sender.closed == ["k1"]
    assert not sender.frames("k1")


def test_a_subscription_is_not_stored_without_its_back_reference() -> None:
    class Failing(MemoryStore):
        def put(self, item):
            if item["PK"].startswith("s#"):
                raise RuntimeError("unavailable")
            super().put(item)

    store = Failing()
    with pytest.raises(RuntimeError):
        store.put_subscription("k1", "s1", "onUpdateCall", "c1", {}, now=NOW)
    assert not [k for k in store.items if k[0].startswith("c#k1")]


def test_the_failure_metric_uses_the_stacks_namespace(monkeypatch) -> None:
    lines = []
    monkeypatch.delenv("METRIC_NAMESPACE", raising=False)
    Publisher._metric(2, sink=lines.append)
    assert lines == []
    monkeypatch.setenv("METRIC_NAMESPACE", "LMA-Stack")
    Publisher._metric(2, sink=lines.append)
    record = json.loads(lines[0])
    assert record["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "LMA-Stack"
    assert record["RealtimePublishFailures"] == 2


def test_revoking_a_user_closes_their_connections_and_records_it() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k1", "s1", "onUpdateCall", LISTED, "User")
    subscriber(store, "k2", "s1", "onUpdateCall", OWNER, "User")
    assert publisher(store, sender).revoke_user(LISTED) == ["k1"]
    assert sender.closed == ["k1"] and store.revoked_after(LISTED) == int(NOW)
    assert store.connection("k2") is not None


# ── keys and the DynamoDB store ─────────────────────────────────────────────


def test_sequence_numbers_sort_in_time_order() -> None:
    clock = Clock()
    source = keys.SequenceSource("w1", clock)
    first = source.next()
    clock.now += 0.001
    assert source.next() > first
    assert keys.seq_millis(first) == int(NOW * 1000)
    assert keys.seq_floor(int(NOW * 1000)) < first


def test_a_call_id_holding_a_hash_round_trips_through_the_back_reference() -> None:
    store = MemoryStore()
    subscriber(store, "k1", "s1", "onUpdateCall", OWNER, "User", {"CallId": "a#b#c"})
    assert store.subscriptions_of("k1") == [("onUpdateCall", "a#b#c", "s1")]
    assert store.delete_subscription("k1", "s1") and not store.subscriptions(
        "onUpdateCall", "a#b#c"
    )


def test_a_meeting_named_star_is_not_the_scope_of_subscriptions_naming_none() -> None:
    store, sender = MemoryStore(), RecordingSender()
    subscriber(store, "k-any", "s1", "onUpdateCall", LISTED, "User")
    subscriber(store, "k-star", "s1", "onUpdateCall", LISTED, "User", {"CallId": "*"})
    assert len(store.subscriptions("onUpdateCall", "*")) == 2
    closed = publisher(store, sender).revoke_meeting("*", None)
    assert [c[1] for c in closed] == ["k-star"]
    assert store.subscriptions("onUpdateCall", None)
    assert store.subscriptions_of("k-star") == []


def test_the_dynamodb_store_reads_subscriptions_by_partition() -> None:
    client = boto3.client("dynamodb", region_name="us-east-1")
    stub = Stubber(client)
    for pk in ("s#onUpdateCall#*", "s#onUpdateCall#m#c1"):
        stub.add_response(
            "query",
            {
                "Items": [
                    {
                        "PK": {"S": pk},
                        "SK": {"S": "k1#s1"},
                        "ConnId": {"S": "k1"},
                        "TokenExp": {"N": "5"},
                    }
                ]
            },
            {
                "TableName": "rt",
                "KeyConditionExpression": "PK = :pk",
                "ExpressionAttributeValues": {":pk": {"S": pk}},
            },
        )
    with stub:
        found = DynamoStore(client, "rt").subscriptions("onUpdateCall", "c1")
    assert [item["PK"] for item in found] == ["s#onUpdateCall#*", "s#onUpdateCall#m#c1"]
    assert found[0]["TokenExp"] == 5
