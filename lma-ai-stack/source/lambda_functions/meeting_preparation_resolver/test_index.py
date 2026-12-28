#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the meeting preparation resolver.

The rules themselves are tested in the configuration layer
(lma_meeting_preparation/test_rules.py). What is tested here is what a caller
depends on: who may write, that a signed-in user's change is theirs and a
status they set is a user's, that the assistant never overwrites it, that a
replace keeps progress, that concurrent checklist writes are both kept, that
quotes are not stored once the transcript is deleted, and the check the
Virtual Participant pipelines run.

No AWS: the module's client is built at import time and replaced here by a
fake that evaluates the condition expressions the resolver writes.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("EVENT_SOURCING_TABLE", "lma-call-events")

HERE = Path(__file__).resolve().parent


def _load():
    """Import this directory's index.py under a name of its own."""
    sys.path.insert(0, str(HERE.parents[1] / "lambda_layers" / "configuration_layer"))
    spec = importlib.util.spec_from_file_location(
        "meeting_preparation_resolver_index", HERE / "index.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load()

CALL_ID = "Planning 2026-11-19"
OWNER = "owner@example.com"
SHARED = "shared@example.com"
OTHER = "other@example.com"
SER = TypeSerializer()
DES = TypeDeserializer()

BACKEND = {
    "userArn": "arn:aws:sts::123456789012:assumed-role/AnalyzerRole/session",
    "accountId": "1",
    "username": "AROAEXAMPLE:session",
}


def user(name: str, *, admin: bool = False) -> Dict[str, Any]:
    return {
        "username": name,
        "claims": {"sub": f"sub-{name}", "cognito:groups": ["Admin"] if admin else []},
    }


def _split(text: str, separator: str) -> list:
    """``text`` split at ``separator`` where it is not inside parentheses."""
    parts, depth, current, i = [], 0, "", 0
    while i < len(text):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
        if depth == 0 and text.startswith(separator, i):
            parts.append(current)
            current, i = "", i + len(separator)
            continue
        current += text[i]
        i += 1
    return parts + [current]


def _dynamo_type(value) -> str:
    if isinstance(value, str):
        return "S"
    if isinstance(value, (set, frozenset)):
        return "SS"
    if isinstance(value, list):
        return "L"
    return "?"


def _condition_holds(expression: str, item: Dict[str, Any], names: Dict, values: Dict) -> bool:
    """The condition forms the resolver writes, evaluated against a plain item."""

    def resolve(token: str):
        token = token.strip()
        if token.startswith("#"):
            return item.get(names[token])
        return DES.deserialize(values[token])

    def evaluate(text: str) -> bool:
        text = text.strip()
        ors = _split(text, " OR ")
        if len(ors) > 1:
            return any(evaluate(part) for part in ors)
        ands = _split(text, " AND ")
        if len(ands) > 1:
            return all(evaluate(part) for part in ands)
        if text.startswith("(") and text.endswith(")"):
            return evaluate(text[1:-1])
        match = re.fullmatch(r"attribute_exists\((\S+)\)", text)
        if match:
            return names.get(match.group(1), match.group(1)) in item
        match = re.fullmatch(r"attribute_not_exists\((\S+)\)", text)
        if match:
            return names[match.group(1)] not in item
        match = re.fullmatch(r"attribute_type\((\S+), (\S+)\)", text)
        if match:
            return names[match.group(1)] in item and _dynamo_type(
                resolve(match.group(1))
            ) == resolve(match.group(2))
        match = re.fullmatch(r"contains\((\S+), (\S+)\)", text)
        if match:
            container = resolve(match.group(1))
            needle = resolve(match.group(2))
            return needle in container if isinstance(container, (list, set, str)) else False
        left, right = text.split(" = ")
        return resolve(left) == resolve(right)

    return evaluate(expression)


class FakeDynamo:
    def __init__(self) -> None:
        self.items: Dict[str, Dict[str, Any]] = {}
        self.before_write = None
        self.updates = []

    def put(self, **attributes) -> None:
        self.items[f"c#{CALL_ID}"] = {
            "PK": f"c#{CALL_ID}",
            "SK": f"c#{CALL_ID}",
            "CallId": CALL_ID,
            **attributes,
        }

    @property
    def row(self) -> Dict[str, Any]:
        return self.items[f"c#{CALL_ID}"]

    @staticmethod
    def _key(kwargs) -> str:
        # Meeting rows by PK; Virtual Participant rows by id, under "vp#".
        if "id" in kwargs["Key"]:
            return f"vp#{kwargs['Key']['id']['S']}"
        return kwargs["Key"]["PK"]["S"]

    def get_item(self, **kwargs):
        item = self.items.get(self._key(kwargs))
        if item is None:
            return {}
        return {"Item": {key: SER.serialize(index._dynamo(value)) for key, value in item.items()}}

    def update_item(self, **kwargs):
        if self.before_write:
            hook, self.before_write = self.before_write, None
            hook()
        key = self._key(kwargs)
        item = self.items.get(key, {})
        names = kwargs["ExpressionAttributeNames"]
        values = kwargs["ExpressionAttributeValues"]
        if not _condition_holds(kwargs["ConditionExpression"], item, names, values):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        self.updates.append(kwargs)
        expression = kwargs["UpdateExpression"]
        if expression.startswith("REMOVE "):
            sets, removes = "", expression[len("REMOVE ") :]
        else:
            sets, _, removes = expression.partition(" REMOVE ")
        for part in filter(None, sets[len("SET ") :].split(", ")):
            name, value = part.split(" = ")
            item[names[name]] = index._plain(DES.deserialize(values[value]))
        for name in filter(None, removes.split(", ")):
            item.pop(names[name], None)
        self.items[key] = item
        return {"Attributes": {k: SER.serialize(index._dynamo(v)) for k, v in item.items()}}


@pytest.fixture
def table(monkeypatch):
    fake = FakeDynamo()
    fake.put(Owner=OWNER, SharedWith=[SHARED])
    monkeypatch.setattr(index, "DYNAMODB", fake)
    return fake


def call(field: str, identity: Dict[str, Any], **data):
    return index.handler(
        {
            "info": {"fieldName": field},
            "identity": identity,
            "arguments": {"input": {"CallId": CALL_ID, **data}},
        },
        None,
    )


ITEMS = [
    {"ItemId": "q1", "Text": "Who owns the budget?", "Kind": "question", "Priority": "must"},
    {"ItemId": "t1", "Text": "Hiring plan", "Kind": "topic"},
]


# ── who may write ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "identity",
    [user(OWNER), user(SHARED), user("admin@example.com", admin=True), BACKEND],
    ids=["owner", "shared", "admin", "backend"],
)
def test_the_owner_a_shared_user_an_admin_and_the_backend_may_write(table, identity):
    row = call("updateCallMeetingContext", identity, MeetingContext="# Goals\nAgree the budget")
    assert row["MeetingContext"] == "# Goals\nAgree the budget"


def test_anyone_else_is_refused(table):
    with pytest.raises(index.ForbiddenError):
        call("updateCallLabels", user(OTHER), Labels=[{"Key": "k", "Value": "v"}])
    assert "Labels" not in table.row


def test_a_meeting_shared_as_text_is_written_by_its_listed_users(table):
    table.put(Owner=OWNER, SharedWith=f"[a@example.com, {SHARED}]")
    assert call("updateCallAudience", user(SHARED), Audience="external")["Audience"] == "external"
    with pytest.raises(index.ForbiddenError):
        call("updateCallAudience", user("a@example.co"), Audience="internal")


def test_a_user_unshared_between_the_read_and_the_write_is_refused(table):
    table.before_write = lambda: table.row.update(SharedWith=[])
    with pytest.raises(index.ForbiddenError):
        call("updateCallMeetingContext", user(SHARED), MeetingContext="notes")
    assert "MeetingContext" not in table.row


def test_a_list_turned_into_text_between_the_read_and_the_write_is_judged_whole(table):
    # Re-shared as a String holding the caller as part of a longer name: the
    # write's condition compares whole elements of a List or set only.
    table.before_write = lambda: table.row.update(SharedWith=f"x{SHARED}")
    with pytest.raises(index.ForbiddenError):
        call("updateCallMeetingContext", user(SHARED), MeetingContext="notes")
    assert "MeetingContext" not in table.row


def test_a_missing_meeting_is_refused_to_a_user_and_named_to_the_backend(table):
    table.items.clear()
    with pytest.raises(index.ForbiddenError):
        call("updateCallAudience", user(OWNER), Audience="internal")
    with pytest.raises(index.BadRequestError, match="no meeting"):
        call("updateCallAudience", BACKEND, Audience="internal")


def test_a_caller_with_no_identity_is_refused(table):
    with pytest.raises(index.ForbiddenError):
        call("updateCallAudience", {}, Audience="internal")


# ── context, labels, audience ───────────────────────────────────────────────


def test_a_user_s_context_change_is_attributed_to_them(table):
    row = call(
        "updateCallMeetingContext", user(SHARED), MeetingContext="ctx", UpdatedBy="someone else"
    )
    assert row["MeetingContextUpdatedBy"] == SHARED
    assert row["MeetingContextUpdatedAt"].endswith("Z")


def test_the_backend_names_who_it_acts_for(table):
    row = call(
        "updateCallMeetingContext", BACKEND, MeetingContext="ctx", UpdatedBy="assistant client"
    )
    assert row["MeetingContextUpdatedBy"] == "assistant client"
    assert (
        call("updateCallMeetingContext", BACKEND, MeetingContext="ctx")["MeetingContextUpdatedBy"]
        == "LMA"
    )


def test_an_over_long_updated_by_is_refused_with_its_limit(table):
    row = call("updateCallMeetingContext", BACKEND, MeetingContext="ctx", UpdatedBy="a" * 128)
    assert row["MeetingContextUpdatedBy"] == "a" * 128
    with pytest.raises(index.BadRequestError, match="UpdatedBy is longer than 128"):
        call("updateCallMeetingContext", BACKEND, MeetingContext="other", UpdatedBy="a" * 129)
    assert table.row["MeetingContext"] == "ctx"


def test_an_over_long_context_is_refused_with_its_limit(table):
    with pytest.raises(index.BadRequestError, match="longer than 20000"):
        call("updateCallMeetingContext", user(OWNER), MeetingContext="x" * 20001)


def test_labels_are_replaced_and_cleared_to_an_empty_list(table):
    call("updateCallLabels", user(OWNER), Labels=[{"Key": "project", "Value": "website-relaunch"}])
    assert table.row["Labels"] == [{"Key": "project", "Value": "website-relaunch"}]
    row = call("updateCallLabels", user(OWNER), Labels=[])
    assert row["Labels"] == []
    assert row["MeetingMetadataUpdatedAt"]


def test_an_invalid_label_is_refused(table):
    with pytest.raises(index.BadRequestError, match="label Key"):
        call("updateCallLabels", user(OWNER), Labels=[{"Key": "Project", "Value": "x"}])


def test_the_audience_is_set_and_cleared(table):
    call("updateCallAudience", user(OWNER), Audience="internal")
    assert table.row["Audience"] == "internal"
    row = call("updateCallAudience", user(OWNER), Audience=None)
    assert "Audience" not in row and row["MeetingMetadataUpdatedAt"]
    with pytest.raises(index.BadRequestError, match="internal, external"):
        call("updateCallAudience", user(OWNER), Audience="public")


# ── the checklist ───────────────────────────────────────────────────────────


def test_a_checklist_is_set_with_every_item_open(table):
    row = call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    assert [item["Status"] for item in row["Checklist"]] == ["open", "open"]
    assert row["Checklist"][1]["Priority"] == "should"
    assert row["ChecklistVersion"] == 1 and row["ChecklistUpdatedAt"]


def test_a_replace_keeps_progress_and_a_reset_clears_it(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    call("updateCallChecklistItem", user(SHARED), ItemId="q1", Status="covered", Note="Dana")
    row = call("updateCallChecklist", user(OWNER), Checklist=[ITEMS[1], ITEMS[0]])
    q1 = row["Checklist"][1]
    assert (q1["ItemId"], q1["Status"], q1["StatusSource"], q1["Note"]) == (
        "q1",
        "covered",
        "user",
        "Dana",
    )
    row = call("updateCallChecklist", user(OWNER), Checklist=ITEMS, ResetStatuses=True)
    assert row["Checklist"][0]["Status"] == "open" and row["Checklist"][0]["Note"] is None


def test_a_signed_in_user_s_status_is_a_user_s_whatever_the_request_says(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    row = call(
        "updateCallChecklistItem",
        user(OWNER),
        ItemId="q1",
        Status="partial",
        StatusSource="assistant",
    )
    assert row["Checklist"][0]["StatusSource"] == "user"
    assert row["Checklist"][0]["UpdatedBy"] == OWNER


def test_the_assistant_never_overwrites_a_status_a_user_set(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    call("updateCallChecklistItem", user(OWNER), ItemId="q1", Status="deferred")
    with pytest.raises(index.StatusSetByUserError):
        call(
            "updateCallChecklistItem",
            BACKEND,
            ItemId="q1",
            Status="covered",
            StatusSource="assistant",
        )
    assert table.row["Checklist"][0]["Status"] == "deferred"
    # A backend role acting for a user (an MCP client, say) is a user.
    row = call(
        "updateCallChecklistItem", BACKEND, ItemId="q1", Status="covered", StatusSource="user"
    )
    assert row["Checklist"][0]["Status"] == "covered"


def test_an_assistant_replace_that_would_undo_a_user_s_status_is_refused(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    call("updateCallChecklistItem", user(OWNER), ItemId="q1", Status="deferred")
    before = [dict(item) for item in table.row["Checklist"]]
    for change in (
        {"Checklist": ITEMS, "ResetStatuses": True},
        {"Checklist": [ITEMS[1]]},
        {"Checklist": [{**ITEMS[0], "Text": "Reworded"}, ITEMS[1]]},
    ):
        with pytest.raises(index.StatusSetByUserError):
            call("updateCallChecklist", BACKEND, StatusSource="assistant", **change)
    assert table.row["Checklist"] == before, "nothing was written"
    # Items no user set may still be changed, and the user's item is kept.
    row = call(
        "updateCallChecklist",
        BACKEND,
        StatusSource="assistant",
        Checklist=[ITEMS[0], {"ItemId": "n1", "Text": "New", "Kind": "topic"}],
    )
    assert [item["ItemId"] for item in row["Checklist"]] == ["q1", "n1"]
    assert row["Checklist"][0]["Status"] == "deferred"


def test_a_user_and_a_backend_acting_for_one_keep_full_control_of_a_replace(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    call("updateCallChecklistItem", user(OWNER), ItemId="q1", Status="deferred")
    row = call(
        "updateCallChecklist", BACKEND, StatusSource="user", Checklist=ITEMS, ResetStatuses=True
    )
    assert row["Checklist"][0]["Status"] == "open"
    call("updateCallChecklistItem", user(OWNER), ItemId="q1", Status="covered")
    # A signed-in user's replace is a user's whatever the request says.
    row = call("updateCallChecklist", user(SHARED), StatusSource="assistant", Checklist=[ITEMS[1]])
    assert [item["ItemId"] for item in row["Checklist"]] == ["t1"]


def test_a_backend_replace_must_name_its_source(table):
    with pytest.raises(index.BadRequestError, match="StatusSource"):
        call("updateCallChecklist", BACKEND, Checklist=ITEMS)


def test_the_assistant_sets_a_status_with_evidence(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    row = call(
        "updateCallChecklistItem",
        BACKEND,
        ItemId="t1",
        Status="partial",
        StatusSource="assistant",
        AddEvidence=[{"SegmentId": "seg-9", "StartTime": 125.5, "Quote": "we hire two"}],
    )
    item = row["Checklist"][1]
    assert item["StatusSource"] == "assistant"
    assert item["Evidence"] == [{"SegmentId": "seg-9", "StartTime": 125.5, "Quote": "we hire two"}]
    assert item["UpdatedBy"] == "LMA"


def test_a_backend_item_update_must_name_its_source(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    with pytest.raises(index.BadRequestError, match="StatusSource"):
        call("updateCallChecklistItem", BACKEND, ItemId="q1", Status="covered")


def test_no_quote_is_stored_once_the_transcript_is_deleted(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)
    table.row["TranscriptDeletedAt"] = "2026-11-19T12:00:00Z"
    row = call(
        "updateCallChecklistItem",
        BACKEND,
        ItemId="q1",
        StatusSource="assistant",
        AddEvidence=[{"SegmentId": "s", "StartTime": 3, "Quote": "transcript words"}],
    )
    assert row["Checklist"][0]["Evidence"] == [{"SegmentId": "s", "StartTime": 3, "Quote": None}]


def test_a_checklist_changed_between_the_read_and_the_write_is_read_again(table):
    call("updateCallChecklist", user(OWNER), Checklist=ITEMS)

    def concurrent():
        items = [dict(item) for item in table.row["Checklist"]]
        items[1].update(Status="covered", StatusSource="assistant")
        table.row.update(Checklist=items, ChecklistVersion=table.row["ChecklistVersion"] + 1)

    table.before_write = concurrent
    row = call("updateCallChecklistItem", user(OWNER), ItemId="q1", Status="covered")
    assert [item["Status"] for item in row["Checklist"]] == ["covered", "covered"]
    assert row["ChecklistVersion"] == 3


def test_an_invalid_checklist_is_refused_with_the_rule(table):
    with pytest.raises(index.BadRequestError, match="at most 100 items"):
        call(
            "updateCallChecklist",
            user(OWNER),
            Checklist=[{**ITEMS[0], "ItemId": f"i{i}"} for i in range(101)],
        )
    with pytest.raises(index.BadRequestError, match="no item"):
        call("updateCallChecklistItem", user(OWNER), ItemId="missing", Status="covered")


def test_an_unknown_field_is_refused(table):
    with pytest.raises(index.BadRequestError, match="unsupported"):
        call("deleteCall", user(OWNER))


# ── the participant list ────────────────────────────────────────────────────

PEOPLE = [
    {"name": " Ana  Lima ", "email": "ana@example.com"},
    {"name": "", "email": "ANA@example.com"},
    {"email": "bo@example.org"},
]


@pytest.mark.parametrize(
    "identity",
    [user(OWNER), user("admin@example.com", admin=True), BACKEND],
    ids=["owner", "admin", "backend"],
)
def test_the_owner_an_admin_and_the_backend_may_set_the_participants(table, identity):
    row = call("updateCallParticipants", identity, Participants=PEOPLE)
    assert row["Participants"] == [
        {"name": "Ana Lima", "email": "ana@example.com"},
        {"name": "", "email": "bo@example.org"},
    ]
    assert row["ParticipantsUpdatedAt"].endswith("Z")


def test_a_shared_user_may_not_change_the_participants(table):
    with pytest.raises(index.ForbiddenError, match="owner or an Admin"):
        call("updateCallParticipants", user(SHARED), Participants=PEOPLE)
    with pytest.raises(index.ForbiddenError):
        call("updateCallParticipants", user(OTHER), Participants=PEOPLE)
    assert "Participants" not in table.row


def test_a_meeting_re_owned_between_the_read_and_the_write_keeps_its_participants(table):
    table.before_write = lambda: table.row.update(Owner=OTHER)
    with pytest.raises(index.ForbiddenError):
        call("updateCallParticipants", user(OWNER), Participants=PEOPLE)
    assert "Participants" not in table.row


def test_the_participants_are_cleared_to_an_empty_list_and_attributed(table):
    call("updateCallParticipants", user(OWNER), Participants=PEOPLE)
    row = call("updateCallParticipants", user(OWNER), Participants=[])
    assert row["Participants"] == []
    assert row["ParticipantsUpdatedBy"] == OWNER


def test_an_invalid_participant_is_refused_and_nothing_is_written(table):
    with pytest.raises(index.BadRequestError, match="not an email address"):
        call("updateCallParticipants", user(OWNER), Participants=[{"email": "nobody"}])
    assert "Participants" not in table.row


@pytest.mark.parametrize("status", ["STARTED", "TRANSCRIBING", "ENDED"])
def test_the_owner_changes_the_list_of_a_meeting_in_progress_or_ended(table, status):
    table.row.update(Status=status)
    row = call("updateCallParticipants", user(OWNER), Participants=PEOPLE)
    assert [p["email"] for p in row["Participants"]] == ["ana@example.com", "bo@example.org"]


# ── a Virtual Participant's list ────────────────────────────────────────────

VP_ID = "6f1c2c8e-2a52-4c1b-9d55-0c7d1c0f9a10"


@pytest.fixture
def vp(table, monkeypatch):
    """A Virtual Participant of OWNER's that has not created its meeting yet."""
    monkeypatch.setattr(index, "VIRTUAL_PARTICIPANT_TABLE", "lma-virtual-participants")
    table.items[f"vp#{VP_ID}"] = {"id": VP_ID, "Owner": OWNER, "status": "JOINING"}
    return table.items[f"vp#{VP_ID}"]


def call_vp(identity: Dict[str, Any], **data):
    return index.handler(
        {
            "info": {"fieldName": "updateCallParticipants"},
            "identity": identity,
            "arguments": {"input": {"VirtualParticipantId": VP_ID, **data}},
        },
        None,
    )


@pytest.mark.parametrize(
    "identity",
    [user(OWNER), user("admin@example.com", admin=True), BACKEND],
    ids=["owner", "admin", "backend"],
)
def test_a_vp_without_a_meeting_has_its_own_list_changed(table, vp, identity):
    table.items.pop(f"c#{CALL_ID}")
    assert call_vp(identity, Participants=PEOPLE) is None
    assert [p["email"] for p in vp["participants"]] == ["ana@example.com", "bo@example.org"]


def test_a_vp_that_set_its_call_id_before_its_meeting_exists_has_its_own_list_changed(table, vp):
    table.items.pop(f"c#{CALL_ID}")
    vp["CallId"] = CALL_ID
    assert call_vp(user(OWNER), Participants=PEOPLE) is None
    assert len(vp["participants"]) == 2


def test_a_vp_whose_meeting_exists_changes_the_meeting_s_list_only(table, vp):
    vp["CallId"] = CALL_ID
    row = call_vp(user(OWNER), Participants=PEOPLE)
    assert row["CallId"] == CALL_ID
    assert [p["email"] for p in table.row["Participants"]] == ["ana@example.com", "bo@example.org"]
    assert table.row["ParticipantsUpdatedBy"] == OWNER
    assert "participants" not in vp


def test_a_meeting_created_while_the_vp_s_list_is_written_gets_the_list_too(table, vp):
    meeting = table.items.pop(f"c#{CALL_ID}")

    def meeting_created():
        table.items[f"c#{CALL_ID}"] = meeting
        vp["CallId"] = CALL_ID

    table.before_write = meeting_created
    row = call_vp(user(OWNER), Participants=PEOPLE)
    assert row["CallId"] == CALL_ID
    assert len(table.row["Participants"]) == 2
    assert len(vp["participants"]) == 2


def test_a_linked_meeting_with_another_owner_is_not_followed(table, vp):
    vp["CallId"] = CALL_ID
    table.row.update(Owner=OTHER)
    assert call_vp(user(OWNER), Participants=PEOPLE) is None
    assert "Participants" not in table.row
    assert len(vp["participants"]) == 2


@pytest.mark.parametrize("with_meeting", [False, True], ids=["no-meeting", "meeting"])
def test_only_the_vp_s_owner_or_an_admin_changes_its_list(table, vp, with_meeting):
    if with_meeting:
        vp["CallId"] = CALL_ID
    else:
        table.items.pop(f"c#{CALL_ID}")
    for identity in (user(SHARED), user(OTHER)):
        with pytest.raises(index.ForbiddenError):
            call_vp(identity, Participants=PEOPLE)
    assert "participants" not in vp
    assert with_meeting is False or "Participants" not in table.row


def test_a_vp_re_owned_between_the_read_and_the_write_keeps_its_list(table, vp):
    table.items.pop(f"c#{CALL_ID}")
    table.before_write = lambda: vp.update(Owner=OTHER)
    with pytest.raises(index.ForbiddenError):
        call_vp(user(OWNER), Participants=PEOPLE)
    assert "participants" not in vp


def test_a_missing_vp_is_refused_to_a_user_and_named_to_the_backend(table, vp):
    table.items.pop(f"vp#{VP_ID}")
    with pytest.raises(index.ForbiddenError):
        call_vp(user(OWNER), Participants=PEOPLE)
    with pytest.raises(index.BadRequestError, match="no Virtual Participant"):
        call_vp(BACKEND, Participants=PEOPLE)


def test_the_list_names_exactly_one_meeting(table, vp):
    with pytest.raises(index.BadRequestError, match="exactly one"):
        call("updateCallParticipants", user(OWNER), VirtualParticipantId=VP_ID, Participants=[])
    with pytest.raises(index.BadRequestError, match="exactly one"):
        index.handler(
            {
                "info": {"fieldName": "updateCallParticipants"},
                "identity": user(OWNER),
                "arguments": {"input": {"Participants": []}},
            },
            None,
        )


# ── the Virtual Participant pipelines ───────────────────────────────────────


def validate(present, **data):
    return index.handler(
        {
            "info": {"fieldName": "validateMeetingPreparation"},
            "arguments": {"input": data, "present": present},
        },
        None,
    )


def test_the_vp_check_normalizes_the_four_inputs():
    out = validate(
        ["labels", "audience", "meetingContext", "checklist"],
        labels=[{"Key": "project", "Value": "acme"}],
        audience="external",
        meetingContext="Goals",
        checklist=ITEMS,
    )
    assert out["present"] == ["labels", "audience", "meetingContext", "checklist"]
    assert out["labels"] == [{"Key": "project", "Value": "acme"}]
    assert out["audience"] == "external" and out["meetingContext"] == "Goals"
    assert out["checklist"][1] == {
        "ItemId": "t1",
        "Text": "Hiring plan",
        "Kind": "topic",
        "Priority": "should",
    }


def test_the_vp_check_reports_an_empty_input_as_one_to_remove():
    out = validate(
        ["labels", "audience", "meetingContext", "checklist"],
        labels=[],
        audience="",
        meetingContext="",
        checklist=[],
    )
    assert out == {
        "present": ["labels", "audience", "meetingContext", "checklist"],
        "labels": None,
        "audience": None,
        "meetingContext": None,
        "checklist": None,
    }


def test_the_vp_check_leaves_out_what_was_not_sent():
    assert validate([], audience="external") == {"present": []}


def test_the_vp_check_refuses_an_invalid_input():
    with pytest.raises(index.BadRequestError, match="Kind must be one of"):
        validate(["checklist"], checklist=[{"ItemId": "a", "Text": "x", "Kind": "idea"}])


def test_the_vp_check_takes_the_participant_list():
    out = validate(["participants"], participants=PEOPLE)
    assert out == {
        "present": ["participants"],
        "participants": [
            {"name": "Ana Lima", "email": "ana@example.com"},
            {"name": "", "email": "bo@example.org"},
        ],
    }
    assert validate(["participants"], participants=[]) == {
        "present": ["participants"],
        "participants": None,
    }
    with pytest.raises(index.BadRequestError, match="Participant 1"):
        validate(["participants"], participants=[{"name": "x", "email": "x"}])


# ── the summary profile ─────────────────────────────────────────────────────

PROFILES = {
    "discovery-session": {"label": "Discovery session", "structuredActionItems": True},
    "stand-up": {"label": "Stand-up", "description": "Daily"},
}


@pytest.fixture
def profiles(monkeypatch):
    monkeypatch.setattr(index, "summary_profiles_section", lambda: dict(PROFILES))


@pytest.mark.parametrize(
    "identity",
    [user(OWNER), user(SHARED), user("admin@example.com", admin=True), BACKEND],
    ids=["owner", "shared", "admin", "backend"],
)
def test_the_summary_profile_is_set_by_whoever_may_change_the_meeting(table, profiles, identity):
    row = call("updateCallSummaryProfile", identity, SummaryProfile="discovery-session")
    assert row["SummaryProfile"] == "discovery-session"
    assert table.row["SummaryProfile"] == "discovery-session"


def test_anyone_else_may_not_set_the_summary_profile(table, profiles):
    with pytest.raises(index.ForbiddenError):
        call("updateCallSummaryProfile", user("other@example.com"), SummaryProfile="stand-up")
    assert "SummaryProfile" not in table.row


@pytest.mark.parametrize("cleared", [None, "", "default"])
def test_the_default_clears_the_summary_profile(table, profiles, cleared):
    table.put(Owner=OWNER, SharedWith=[SHARED], SummaryProfile="stand-up")
    call("updateCallSummaryProfile", user(OWNER), SummaryProfile=cleared)
    assert "SummaryProfile" not in table.row


def test_a_profile_the_configuration_does_not_hold_is_refused_with_the_ones_it_does(
    table, profiles
):
    with pytest.raises(index.BadRequestError, match="default, discovery-session, stand-up"):
        call("updateCallSummaryProfile", user(OWNER), SummaryProfile="retro")
    with pytest.raises(index.BadRequestError, match="lower-case"):
        call("updateCallSummaryProfile", user(OWNER), SummaryProfile="Retro Session")
    assert not table.updates


@pytest.mark.parametrize("profile", ["retro", "Retro Session", "stand-up"])
def test_a_caller_who_may_not_change_the_meeting_is_refused_whatever_profile_is_named(
    table, profiles, profile
):
    with pytest.raises(index.ForbiddenError):
        call("updateCallSummaryProfile", user("other@example.com"), SummaryProfile=profile)
    assert not table.updates


def test_a_meeting_that_does_not_exist_is_refused_before_the_profile_name_is_checked(
    table, profiles, monkeypatch
):
    monkeypatch.setattr(index, "read_meeting", lambda _call_id: None)
    with pytest.raises(index.ForbiddenError):
        call("updateCallSummaryProfile", user(OWNER), SummaryProfile="retro")


def test_the_summary_profiles_are_listed_for_any_signed_in_user(profiles):
    listed = index.handler(
        {"info": {"fieldName": "listSummaryProfiles"}, "identity": user("anyone@example.com")},
        None,
    )
    assert [entry["Name"] for entry in listed] == ["default", "discovery-session", "stand-up"]
    assert listed[1] == {
        "Name": "discovery-session",
        "Label": "Discovery session",
        "Description": "",
        "StructuredActionItems": True,
    }
    with pytest.raises(index.ForbiddenError):
        index.handler({"info": {"fieldName": "listSummaryProfiles"}, "identity": {}}, None)


def test_the_vp_check_takes_the_summary_profile(profiles):
    assert validate(["summaryProfile"], summaryProfile="stand-up") == {
        "present": ["summaryProfile"],
        "summaryProfile": "stand-up",
    }
    assert validate(["summaryProfile"], summaryProfile="default")["summaryProfile"] is None
    with pytest.raises(index.BadRequestError, match="no summary profile"):
        validate(["summaryProfile"], summaryProfile="retro")


# ── Record Virtual Participant meeting video ────────────────────────────────


class FakeStore:
    def __init__(self, values=None, error=None):
        self.values, self.error, self.sections = values or {}, error, []

    def get_section(self, name):
        self.sections.append(name)
        if self.error:
            raise self.error

        class Resolved:  # pylint: disable=too-few-public-methods
            values = self.values

        return Resolved()


def video_recording(monkeypatch, store, field="virtualParticipantVideoRecording", identity=None):
    monkeypatch.setattr(index, "_CONFIG_STORE", store)
    return index.handler({"info": {"fieldName": field}, "identity": identity or {}}, None)


@pytest.mark.parametrize("saved, answer", [(False, False), (True, True), (None, True)])
def test_the_vp_pipeline_reads_record_vp_meeting_video(monkeypatch, saved, answer):
    store = FakeStore({} if saved is None else {"recordVpMeetingVideo": saved})
    assert video_recording(monkeypatch, store) is answer
    assert store.sections == ["recording"]


def test_a_setting_that_cannot_be_read_answers_none_rather_than_refusing(monkeypatch):
    assert video_recording(monkeypatch, FakeStore(error=RuntimeError("AccessDenied"))) is None


def test_the_form_reads_the_setting_as_any_signed_in_user(monkeypatch):
    store = FakeStore({"recordVpMeetingVideo": False})
    field = "getVirtualParticipantVideoRecording"
    assert video_recording(monkeypatch, store, field, user("anyone@example.com")) is False
    with pytest.raises(index.ForbiddenError):
        video_recording(monkeypatch, store, field, {})
