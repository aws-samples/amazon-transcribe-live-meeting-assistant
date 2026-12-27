# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The realtime catch-up journal returns current data only, on a deployed stack.

The realtime journal (``RealtimeTable``) records, for 24 hours, which items
changed in each meeting and in each user's lists; ``changesSince`` reads the
items from their tables when it answers (docs/api-and-realtime.md, "What the
journal holds"). This module streams one short meeting as Stream Audio does and
then, with a cursor from before the meeting started:

* reads the meeting's journal and finds its transcript lines (the control:
  what follows would pass vacuously without it);
* checks that the journal table itself holds no transcript text;
* deletes the transcript the way the Retention section's scheduled deletion
  does (the transcript deletion function, with a schedule's input) and finds
  no transcript line, partial or final, in the meeting's journal;
* deletes the meeting the way the meetings list does (``deleteMeetings``) and
  finds the meeting's journal refused, and nothing of the meeting in the user's
  list journal but the identifier-only fields (created, deleted, shared).

Needs the Cognito test user (``cognito_test_user``) and pycognito and
websockets; about a minute, with 20 seconds of Amazon Transcribe. The meeting
is deleted at the end whatever happened.
"""

from __future__ import annotations

import json
import time

import pytest

import cognito_test_user
import meeting_cleanup

pytest.importorskip("pycognito")
pytest.importorskip("websockets")

SEGMENT_FIELDS = ["onAddTranscriptSegment"]
#: The list fields the journal keeps as published: identifiers and user names.
IDENTIFIER_FIELDS = {"onCreateCall", "onDeleteCall", "onShareMeetings", "onUnshareCall"}
IDENTIFIER_KEYS = {"CallId", "Owner", "SharedWith", "Calls", "Result"}
SEGMENT_TIMEOUT_SECONDS = 90
CHANGES_TIMEOUT_SECONDS = 30


@pytest.fixture(scope="module")
def stack(client):
    if not cognito_test_user.available(client.region):
        pytest.fail(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    from meeting_consent_probe import Stack

    found = Stack.find(client.stack_name, client.region)
    if "TranscriptDeletionFunction" not in found.ai_resources:
        pytest.fail(f"{client.stack_name} has no transcript deletion function")
    if not found.outputs.get("RealtimeUrl"):
        pytest.fail(f"{client.stack_name} has no realtime API (no RealtimeUrl output)")
    return found


@pytest.fixture(scope="module")
def user(stack):
    from meeting_consent_probe import tokens_for_test_user

    username, tokens = tokens_for_test_user(stack)
    return {"username": username, "token": tokens["id"], "tokens": tokens}


def _api(stack) -> str:
    url = str(stack.outputs.get("ApiBaseUrl") or "").rstrip("/")
    assert url, f"{stack.name} has no ApiBaseUrl output"
    return url


def _changes(stack, user, *, since: str, call_id: str | None = None, fields=None) -> tuple:
    """Every item after ``since`` (all pages), as (status, items)."""
    import realtime_client as rt

    items, cursor = [], since
    for _ in range(20):
        status, body = rt.changes_since(
            _api(stack),
            user["token"],
            call_id=call_id,
            scope=None if call_id else "list",
            since=cursor,
            fields=fields,
        )
        if status != 200:
            return status, body
        items += rt.changes(body)
        cursor = body.get("cursor") or cursor
        if not body.get("more"):
            break
    return 200, items


def _realtime_table(stack) -> str:
    """The AI stack's ``RealtimeTableName`` output."""
    cfn = stack.session.client("cloudformation")
    ai_stack = cfn.describe_stack_resource(StackName=stack.name, LogicalResourceId="AISTACK")[
        "StackResourceDetail"
    ]["PhysicalResourceId"]
    outputs = cfn.describe_stacks(StackName=ai_stack)["Stacks"][0].get("Outputs", [])
    name = next((o["OutputValue"] for o in outputs if o["OutputKey"] == "RealtimeTableName"), None)
    assert name, f"{ai_stack} has no RealtimeTableName output"
    return name


def _journal_items(stack, call_id: str) -> list:
    ddb = stack.session.client("dynamodb")
    kwargs = {
        "TableName": _realtime_table(stack),
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": {"S": f"j#m#{call_id}"}},
        "ConsistentRead": True,
    }
    found = []
    while True:
        page = ddb.query(**kwargs)
        found += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return found
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _lines(items: list, call_id: str) -> list:
    return [
        i["data"].get("Transcript")
        for i in items
        if i.get("field") in ("onAddTranscriptSegment", "onAddParticipantTranscriptSegment")
        and isinstance(i.get("data"), dict)
        and i["data"].get("CallId") == call_id
    ]


@pytest.fixture(scope="module")
def meeting(stack, user):
    """One streamed meeting with its transcript, and a cursor from before it."""
    from meeting_consent_probe import segments, stream_meeting, wait_for

    since = f"{int((time.time() - 5) * 1000):013d}-"
    session = stream_meeting(
        stack, user["tokens"], user["username"], label="jref", consent=None, seconds=20
    )
    call_id = session.call_id
    meeting_cleanup.track(call_id)
    try:
        finals = wait_for(
            lambda: [
                s
                for s in segments(stack, call_id)
                if not s.get("IsPartial") and s.get("Transcript")
            ],
            SEGMENT_TIMEOUT_SECONDS,
            3,
        )
        assert finals, (
            f"{call_id}: no final transcript segment {SEGMENT_TIMEOUT_SECONDS}s after streaming"
        )
        yield {"call_id": call_id, "since": since, "finals": finals}
    finally:
        meeting_cleanup.delete_meeting(
            stack.name, call_id, region=stack.region, session=stack.session
        )


@pytest.fixture(scope="module")
def before(stack, user, meeting):
    """The meeting's journal read before anything was deleted."""
    from meeting_consent_probe import wait_for

    def lines():
        status, items = _changes(
            stack, user, since=meeting["since"], call_id=meeting["call_id"], fields=SEGMENT_FIELDS
        )
        assert status == 200, (status, items)
        return _lines(items, meeting["call_id"]) or None

    found = wait_for(lines, CHANGES_TIMEOUT_SECONDS, 3)
    assert found, (
        f"{meeting['call_id']}: changesSince answered no transcript line before the deletion"
    )
    return found


@pytest.fixture(scope="module")
def transcript_deleted(stack, user, meeting, before):
    """The transcript deleted as a scheduled deletion deletes it (the sweep's input,
    which schedules nothing more)."""
    from test_transcript_deletion import _ai_physical_id

    function = _ai_physical_id(stack, "TranscriptDeletionFunction")
    answer = stack.session.client("lambda").invoke(
        FunctionName=function,
        Payload=json.dumps(
            {"CallId": meeting["call_id"], "Trigger": "scheduled", "Sweep": True}
        ).encode("utf-8"),
    )
    assert "FunctionError" not in answer, answer["Payload"].read()
    return True


def test_changes_since_answers_the_streamed_transcript(before, meeting) -> None:
    spoken = {s["Transcript"] for s in meeting["finals"]}
    assert set(before) & spoken, (before, sorted(spoken))


def test_the_journal_table_holds_no_transcript_text(stack, meeting, before) -> None:
    stored = json.dumps(_journal_items(stack, meeting["call_id"]))
    assert stored != "[]", "the meeting has no journal entries"
    held = [
        s["Transcript"]
        for s in meeting["finals"]
        if len(s["Transcript"]) > 12 and s["Transcript"] in stored
    ]
    assert held == [], f"journal entries hold transcript text: {held[:2]}"


def test_no_transcript_is_answered_after_the_transcript_is_deleted(
    stack, user, meeting, transcript_deleted
) -> None:
    status, items = _changes(stack, user, since=meeting["since"], call_id=meeting["call_id"])
    assert status == 200, (status, items)
    assert _lines(items, meeting["call_id"]) == []
    spoken = [s["Transcript"] for s in meeting["finals"] if len(s["Transcript"]) > 12]
    answered = json.dumps(items)
    assert not [line for line in spoken if line in answered], (
        "a deleted transcript line was answered"
    )


def test_nothing_of_a_deleted_meeting_is_answered(stack, user, meeting, transcript_deleted) -> None:
    call_id = meeting["call_id"]
    status, listed = _changes(stack, user, since=meeting["since"])
    assert status == 200, (status, listed)
    assert [i for i in listed if (i.get("data") or {}).get("CallId") == call_id], (
        f"{call_id} is not in the list journal before it is deleted"
    )
    assert meeting_cleanup.delete_meeting(
        stack.name, call_id, region=stack.region, session=stack.session, strict=True
    )
    status, body = _changes(stack, user, since=meeting["since"], call_id=call_id)
    assert status in (401, 403), (status, body)
    status, listed = _changes(stack, user, since=meeting["since"])
    assert status == 200, (status, listed)
    named = [i for i in listed if call_id in json.dumps(i.get("data") or i.get("stub") or {})]
    # Only the identifier-only fields may still name it (docs/api-and-realtime.md,
    # "What the journal holds"), and with identifiers and user names alone.
    content = [i for i in named if i.get("field") not in IDENTIFIER_FIELDS]
    assert content == [], f"the list journal still answers {call_id}: {content[:2]}"
    for item in named:
        extra = set(item.get("data") or {}) - IDENTIFIER_KEYS
        assert not extra, f"{item['field']} carries {sorted(extra)}"
