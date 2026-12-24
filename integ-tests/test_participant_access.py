# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A Participant's read-only access to the meetings shared with them, on a deployed stack.

See docs/user-based-access-control.md#participant for the behaviour asserted.

Default run (no live meeting needed, a few minutes, self-cleaning). Three
throwaway users are created with a permanent password and no invitation
message, and signed in through SRP as the web UI signs in: a User who owns the
meeting, a Participant on its participant list, and a Participant who is not.
A meeting is created from the START a Virtual Participant started with a
participant list sends, its transcript is seeded through the call data stream
(a spoken line and a meeting chat line), and an owner-only line and owner-only
preparation are written to the meeting directly. Then:

``test_the_meeting_is_shared_with_its_listed_participant``
    Meeting Sharing shares the meeting with the listed Participant from the
    meetings table's stream, and records that share as one it made; the owner
    is not added. Meeting Sharing is on by default; a stack with it off fails here.
``test_the_participant_reads_the_shared_meeting_and_only_the_participant_fields``
    getParticipantMeeting and getParticipantMeetingTranscript answer the listed
    Participant with the view's fields only: no meeting context, checklist,
    labels, sharing list or participant addresses, and no line on the meeting
    assistant's channels.
``test_the_participant_page_is_the_meeting_page_without_the_owners_panels``
    In Chromium (headless, when playwright and its Chromium are installed;
    skipped otherwise), the listed Participant signs in to the web UI and opens
    the meeting's page: it shows the seeded spoken and chat lines on the
    meeting page's tabs (Summary, Transcript, Details) with the Auto-scroll
    and Translate switches, and the meeting assistant panel where the
    deployment has the assistant; it shows none of the owner's panels or
    controls (Share, Download, Whiteboards, meeting context, labels); and every
    GraphQL request it sends over HTTP is a Participant operation, the
    sign-in's read of the Participant's own consents, or the chat's own, none
    refused.
``test_the_participant_follows_the_live_transcript``
    onAddParticipantTranscriptSegment delivers a new line to the listed
    Participant, and refuses a selection of a field outside the view.
``test_a_participant_is_refused_a_meeting_not_shared_with_them``
    The unlisted Participant is refused every view operation for the meeting,
    and both Participants are refused the member operations at the field.
``test_the_participant_reads_and_downloads_the_shared_meetings_chat_attachments``
    A chat attachment is stored as a Virtual Participant stores one (a file in
    the meeting's attachments folder and the ADD_CHAT_ATTACHMENT event).
    getChatAttachments answers the listed Participant with it, without the
    sharing list or the object key, and with a link that downloads the file;
    reading the one attachment gives a fresh link. The unlisted Participant is
    refused both, and the listed Participant is refused, at the field, the
    operations that store an attachment or archive the meeting's attachments.
``test_a_share_gives_every_transcript_line_the_new_sharing_list``
    Forty more transcript lines are written with the meeting's sharing list,
    then the owner shares the meeting with one more address through
    shareMeetings, on condition of the list read (ExpectedSharedWith): every
    line of the transcript ends with the new list, and the meeting record's
    SharingFanout marker is removed once they do. Forty lines fit in the
    share dialog's own time, so the stream continuing from a saved cursor is
    covered by the unit tests (test_sharing_fanout.py), not here.
``test_a_share_saved_on_a_list_that_has_since_changed_is_refused``
    A shareMeetings save whose ExpectedSharedWith is not the meeting's list is
    refused with errorType SharingListChanged, and the sharing is unchanged.
``test_taking_someone_off_the_list_removes_only_the_share_meeting_sharing_made``
    A share the owner makes by hand stays when the list changes; the listed
    Participant's share goes when they are taken off it.

The attachment test deletes the file it stored. Teardown deletes the users, and
the meeting's record, list row, transcript and attachment items and daily
counts, each by its own key. Needs pycognito, graphql-core and websockets
(requirements.txt).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

import meeting_cleanup
import pytest
import role_access_probe as probe
from live_meeting import read_meeting, wait_for

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

MEETING_RECORD_TIMEOUT_S = 90.0
SHARE_TIMEOUT_S = 120.0
SEGMENT_TIMEOUT_S = 90.0

#: The fields a ParticipantMeeting may hold (participant_view.MEETING_FIELDS).
MEETING_FIELDS = {
    "CallId",
    "CreatedAt",
    "UpdatedAt",
    "Status",
    "TotalConversationDurationMillis",
    "Owner",
    "MeetingPlatform",
    "Agenda",
    "CallSummaryText",
    "SummaryStatus",
    "ActionItems",
    "SpeakerIdentities",
    "OtherParticipantsName",
    "ParticipantNames",
    "Consent",
    "HasAudioRecording",
    "HasVideoRecording",
    "Sessions",
    "TranscriptDeletedAt",
    "RecordingsDeletedAt",
}

GET_MEETING = """
query GetParticipantMeeting($CallId: ID!) {
  getParticipantMeeting(CallId: $CallId) {
    %s
  }
}
""" % "\n    ".join(
    sorted(MEETING_FIELDS - {"ActionItems", "Consent", "Sessions"})
    + [
        "ActionItems { Text }",
        "Consent { Mode Status Replies { ParticipantName } }",
        "Sessions { SessionNumber }",
    ]
)
GET_TRANSCRIPT = """
query GetParticipantMeetingTranscript($CallId: ID!, $nextToken: String) {
  getParticipantMeetingTranscript(CallId: $CallId, nextToken: $nextToken) {
    Segments { SegmentId Channel Speaker Transcript IsPartial }
    nextToken
  }
}
"""
GET_RECORDINGS = """
query GetParticipantMeetingRecordings($CallId: ID!) {
  getParticipantMeetingRecordings(CallId: $CallId) { Kind Url }
}
"""
LIST_MEETINGS = """
query ListParticipantMeetings($nextToken: String) {
  listParticipantMeetings(limit: 100, nextToken: $nextToken) { Meetings { CallId Owner } nextToken }
}
"""
GET_CALL = "query GetCall($CallId: ID!) { getCall(CallId: $CallId) { CallId } }"
GET_SEGMENTS = (
    "query GetTranscriptSegments($callId: ID!) "
    "{ getTranscriptSegments(callId: $callId) { TranscriptSegments { SegmentId } } }"
)
UPDATE_PARTICIPANTS = """
mutation UpdateCallParticipants($input: UpdateCallParticipantsInput!) {
  updateCallParticipants(input: $input) { CallId Participants { email } }
}
"""
SHARE_MEETINGS = """
mutation ShareMeetings($input: ShareMeetingsInput!) {
  shareMeetings(input: $input) { Result SharedWith }
}
"""
SUBSCRIBE = """
subscription OnAddParticipantTranscriptSegment($CallId: ID!) {
  onAddParticipantTranscriptSegment(CallId: $CallId) { %s }
}
"""

OWNER_ONLY_CONTEXT = "integ-test owner-only preparation note"
OWNER_ONLY_ANSWER = "integ-test owner-only assistant answer"


def _data(response: dict, field: str) -> Any:
    assert not response.get("errors"), response.get("errors")
    return (response.get("data") or {})[field]


def _errors(response: dict) -> str:
    return " ".join(e.get("message", "") for e in response.get("errors") or [])


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")


@pytest.fixture(scope="module")
def users(deployment, stamp):
    cognito = deployment.session.client("cognito-idp")
    made: list[probe.RoleUser] = []
    try:
        for label, role in (
            ("owner", "User"),
            ("listed", "Participant"),
            ("unlisted", "Participant"),
        ):
            user = probe.RoleUser(
                role,
                f"integ-participant-{label}-{stamp}@{deployment.email_domain}",
                probe._password(),
            )
            cognito.admin_create_user(
                UserPoolId=deployment.pool_id,
                Username=user.username,
                MessageAction="SUPPRESS",
                UserAttributes=[
                    {"Name": "email", "Value": user.username},
                    {"Name": "email_verified", "Value": "true"},
                ],
            )
            made.append(user)
            cognito.admin_set_user_password(
                UserPoolId=deployment.pool_id,
                Username=user.username,
                Password=user.password,
                Permanent=True,
            )
            if role == "Participant":
                cognito.admin_add_user_to_group(
                    UserPoolId=deployment.pool_id,
                    Username=user.username,
                    GroupName="Participant",
                )
        for user in made:
            probe.sign_in(deployment, user)
        yield dict(zip(("owner", "listed", "unlisted"), made))
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _put(deployment, record: dict) -> None:
    deployment.session.client("kinesis").put_record(
        StreamName=deployment.outputs["CallDataStreamName"],
        Data=json.dumps(record).encode(),
        PartitionKey=record["CallId"],
    )


def _segment(
    call_id: str, segment_id: str, channel: str, speaker: str, text: str, start: float
) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "EventType": "ADD_TRANSCRIPT_SEGMENT",
        "CallId": call_id,
        "Channel": channel,
        "SegmentId": segment_id,
        "StartTime": start,
        "EndTime": start + 1.0,
        "Transcript": text,
        "IsPartial": False,
        "CreatedAt": now,
        "UpdatedAt": now,
        "Sentiment": None,
        "TranscriptEvent": None,
        "Speaker": speaker,
        "AccessToken": "",
        "IdToken": "",
        "RefreshToken": "",
    }


@pytest.fixture(scope="module")
def meeting(deployment, users, stamp):
    """A meeting owned by the User, listing the listed Participant, with a seeded transcript."""
    session = deployment.session
    ddb = session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    call_id = f"integ-test-participant-access-{stamp}"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    owner = users["owner"].username
    meeting_cleanup.track(call_id)
    _put(
        deployment,
        {
            "EventType": "START",
            "CallId": call_id,
            "CustomerPhoneNumber": "Integ Test Participant Access",
            "SystemPhoneNumber": "LMA Integ Test",
            "AgentId": owner,
            "CreatedAt": created_at,
            "AccessToken": "",
            "IdToken": "",
            "RefreshToken": "",
            "Participants": [
                {"name": "Integ Owner", "email": owner},
                {"name": "Integ Listed", "email": users["listed"].username},
            ],
            "ParticipantsUpdatedBy": owner,
            "ParticipantsUpdatedAt": created_at,
        },
    )
    seeded = {"speech": f"speech-{uuid.uuid4()}", "chat": f"chat-{uuid.uuid4()}"}
    try:
        found = wait_for(
            lambda: read_meeting(ddb, table, call_id),
            timeout=MEETING_RECORD_TIMEOUT_S,
            interval=3.0,
        )
        assert found, (
            f"the START for {call_id} did not create a meeting within {MEETING_RECORD_TIMEOUT_S:.0f}s"
        )
        # Owner-only material the view must never return.
        pk = {"S": f"c#{call_id}"}
        ddb.update_item(
            TableName=table,
            Key={"PK": pk, "SK": pk},
            UpdateExpression="SET MeetingContext = :c, Labels = :l",
            ExpressionAttributeValues={
                ":c": {"S": OWNER_ONLY_CONTEXT},
                ":l": {
                    "L": [
                        {
                            "M": {
                                "Key": {"S": "engagement"},
                                "Value": {"S": "integ-owner-only"},
                            }
                        }
                    ]
                },
            },
        )
        _put(
            deployment,
            _segment(
                call_id,
                seeded["speech"],
                "REMOTE",
                "Integ Speaker",
                "integ spoken line",
                1.0,
            ),
        )
        _put(
            deployment,
            _segment(
                call_id,
                seeded["chat"],
                "MEETING_CHAT",
                "Integ Listed",
                "integ chat line",
                2.0,
            ),
        )
        # A meeting assistant answer, as the event processor stores one: owner-only.
        ddb.put_item(
            TableName=table,
            Item={
                "PK": {"S": f"trs#{call_id}"},
                "SK": {"S": f"ts#{created_at}#id#integ-answer"},
                "CallId": {"S": call_id},
                "SegmentId": {"S": "integ-answer"},
                "Channel": {"S": "CHAT_ASSISTANT"},
                "Transcript": {"S": OWNER_ONLY_ANSWER},
                "Speaker": {"S": "Meeting Assistant"},
                "IsPartial": {"BOOL": False},
                "StartTime": {"N": "3"},
                "EndTime": {"N": "4"},
                "Owner": {"S": owner},
                "SharedWith": {"S": f"[{users['listed'].username}]"},
                "ExpiresAfter": {"N": str(int(time.time()) + 3600)},
            },
        )
        yield call_id, created_at, seeded
    finally:
        meeting_cleanup.delete_meeting(
            deployment.stack_name, call_id, session=session, created_at=created_at
        )


def _shared_with(deployment, call_id: str) -> tuple[list, list]:
    record = (
        read_meeting(
            deployment.session.client("dynamodb"),
            deployment.ai_resources["EventSourcingTable"],
            call_id,
        )
        or {}
    )
    shared = record.get("SharedWith") or []
    if isinstance(shared, str):
        shared = [s.strip() for s in shared.strip("[]").split(",") if s.strip()]
    return list(shared), list(record.get("AutoSharedWith") or [])


@pytest.fixture(scope="module")
def shared(deployment, users, meeting):
    """The meeting's sharing once Meeting Sharing, on by default, has shared it with the listed Participant."""
    call_id, _created, _seeded = meeting
    listed = users["listed"].username
    result = wait_for(
        lambda: (
            listed in _shared_with(deployment, call_id)[0]
            and _shared_with(deployment, call_id)
        ),
        timeout=SHARE_TIMEOUT_S,
        interval=4.0,
    )
    assert result, (
        f"the meeting was not shared with its listed participant within {SHARE_TIMEOUT_S:.0f}s; "
        "is Meeting Sharing › Share meetings with their listed participants on?"
    )
    return result


def test_the_meeting_is_shared_with_its_listed_participant(shared, users) -> None:
    shared_with, auto_shared = shared
    assert users["listed"].username in shared_with
    assert users["listed"].username in auto_shared
    assert users["owner"].username not in shared_with
    assert users["unlisted"].username not in shared_with


def test_the_participant_reads_the_shared_meeting_and_only_the_participant_fields(
    deployment, users, meeting, shared
) -> None:
    call_id, _created, seeded = meeting
    listed = users["listed"]
    view = _data(
        probe.call(deployment, listed, GET_MEETING, {"CallId": call_id}),
        "getParticipantMeeting",
    )
    assert view["CallId"] == call_id
    assert view["Owner"] == users["owner"].username
    assert set(view) <= MEETING_FIELDS
    assert sorted(view["ParticipantNames"]) == ["Integ Listed", "Integ Owner"]
    text = json.dumps(view)
    for hidden in (
        OWNER_ONLY_CONTEXT,
        "integ-owner-only",
        users["listed"].username,
        users["unlisted"].username,
    ):
        assert hidden not in text, hidden

    # A field outside the view is not in its type. AppSync refused the document;
    # the REST API takes no selection set and projects the answer onto the
    # type, so the field comes back empty. Either way its value never arrives.
    asked = probe.call(
        deployment,
        listed,
        "query Q($CallId: ID!) { getParticipantMeeting(CallId: $CallId) { MeetingContext } }",
        {"CallId": call_id},
    )
    if not asked.get("errors"):
        assert (asked.get("data") or {}).get("getParticipantMeeting", {}).get(
            "MeetingContext"
        ) is None, asked
    assert OWNER_ONLY_CONTEXT not in json.dumps(asked), asked

    def lines():
        page = _data(
            probe.call(deployment, listed, GET_TRANSCRIPT, {"CallId": call_id}),
            "getParticipantMeetingTranscript",
        )
        return page["Segments"]

    got = wait_for(
        lambda: {s["SegmentId"] for s in lines()} >= set(seeded.values()) and lines(),
        timeout=SEGMENT_TIMEOUT_S,
        interval=3.0,
    )
    assert got, "the seeded transcript lines did not reach the Participant view"
    assert {s["Channel"] for s in got} <= {"REMOTE", "LOCAL", "MEETING_CHAT"}
    assert OWNER_ONLY_ANSWER not in json.dumps(got)

    assert (
        _data(
            probe.call(deployment, listed, GET_RECORDINGS, {"CallId": call_id}),
            "getParticipantMeetingRecordings",
        )
        == []
    )

    listed_ids = []
    token = None
    for _ in range(20):
        page = _data(
            probe.call(deployment, listed, LIST_MEETINGS, {"nextToken": token}),
            "listParticipantMeetings",
        )
        listed_ids += [m["CallId"] for m in page["Meetings"]]
        token = page.get("nextToken")
        if call_id in listed_ids or not token:
            break
    assert call_id in listed_ids


def _realtime_url(deployment) -> str | None:
    """The realtime WebSocket API's URL (``RealtimeUrl``), which the page subscribes on."""
    return deployment.realtime_url or None


#: The fields the Participant transcript subscription carries
#: (participantTranscriptSubscription.js's ALLOWED_FIELDS).
PARTICIPANT_VIEW_FIELDS = {
    "CallId",
    "SegmentId",
    "StartTime",
    "EndTime",
    "Transcript",
    "IsPartial",
    "Channel",
    "Speaker",
    "LanguageCode",
    "CreatedAt",
}


async def _subscribe(
    url: str, token: str, query: str, variables: dict, on_ready, until=None
) -> list:
    """Frames of one subscription on the realtime WebSocket API: the ``ack`` or
    ``error`` answering it, then the first message ``until(message)`` accepts
    (any message when ``until`` is None)."""
    import lma_api_http  # pylint: disable=import-outside-toplevel
    import websockets  # pylint: disable=import-outside-toplevel
    from realtime_client import offered  # pylint: disable=import-outside-toplevel

    root = lma_api_http._root(query, variables)  # pylint: disable=protected-access
    received: list = []
    async with websockets.connect(
        f"{url}?client=ui", subprotocols=offered(token), open_timeout=20
    ) as ws:
        await ws.send(
            json.dumps(
                {
                    "action": "subscribe",
                    "id": "1",
                    "field": root.name,
                    "args": root.arguments,
                }
            )
        )
        while True:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
            if message.get("id") == "1" and message.get("type") in ("ack", "error"):
                received.append(message)
                break
        if received[-1].get("type") == "error":
            return received
        on_ready()
        deadline = time.monotonic() + SEGMENT_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            except asyncio.TimeoutError:
                continue
            if message.get("type") != "data":
                continue
            items = (
                [i.get("data") for i in message["batch"]]
                if "batch" in message
                else [message.get("data")]
            )
            wanted = [
                item
                for item in items
                if isinstance(item, dict) and (until is None or until(item))
            ]
            if wanted:
                received.append({"type": "data", "data": wanted[0]})
                break
    return received


#: What a Participant's page may ask the API over HTTP: the Participant view,
#: the meeting's chat attachments and the meeting assistant chat (subscriptions
#: go over the WebSocket, or are polled with changesSince), and the read of their own consents with which the
#: sign-in decides whether to open My consents first (SignInLanding.jsx).
PARTICIPANT_PAGE_OPERATIONS = {
    "listMyAdvanceConsents",
    "listParticipantMeetings",
    "getParticipantMeeting",
    "getParticipantMeetingTranscript",
    "getParticipantMeetingRecordings",
    # The chat attachments under their chat lines and in the summary's chat
    # section (lma-ai-stack/source/ui/src/hooks/use-chat-attachments.js).
    "getChatAttachments",
    "sendChatMessage",
    # The page asks whether voice enrollment is offered, to show its link
    # (lma-ai-stack/source/ui/src/hooks/use-voice-enrollment-offered.js).
    "voiceEnrollmentTerms",
    # Live updates read over HTTP: the catch-up after a reconnect, and every
    # read when the page polls instead of holding a WebSocket.
    "changesSince",
}


def test_the_participant_page_is_the_meeting_page_without_the_owners_panels(
    deployment, users, meeting, shared
) -> None:
    pytest.importorskip("playwright.sync_api")
    from participant_page_probe import read_shared_meeting_page

    call_id, _created, _seeded = meeting
    url = deployment.outputs.get("ApplicationCloudfrontEndpoint")
    assert url, "the stack has no ApplicationCloudfrontEndpoint output"
    listed = users["listed"]
    try:
        run = read_shared_meeting_page(
            url,
            listed.username,
            listed.password,
            call_id,
            lines=["integ spoken line", "integ chat line"],
        )
    except Exception as err:
        # Only a missing browser is a skip; anything else fails the test.
        if "Executable doesn't exist" in str(err):
            pytest.skip(
                "playwright's Chromium is not installed (python -m playwright install chromium)"
            )
        raise
    print(
        f"participant page: tabs {run.tabs}, operations {sorted(set(run.operations))}, errors {run.errors}"
    )
    assert not run.errors, run.errors
    assert run.lines_shown == ["integ spoken line", "integ chat line"]
    assert run.tabs == ["Summary", "Transcript", "Details"]
    assert "Auto-scroll" in run.switches
    assert run.breadcrumbs[:2] == ["Home", "Shared meetings"]
    if "Assistant" in run.buttons:
        assert run.assistant_panel, (
            "the Assistant button is shown but the assistant panel is not"
        )
    for owner_only in (
        "Share",
        "Download",
        "Diagnose",
        "Name speakers",
        "Edit labels and audience",
    ):
        assert owner_only not in run.buttons, owner_only
    # The Participant page translates the transcript as the owner's does
    # (docs/user-based-access-control.md).
    assert "Translate" in run.switches
    for hidden in (
        OWNER_ONLY_CONTEXT,
        "integ-owner-only",
        OWNER_ONLY_ANSWER,
        "Whiteboards",
    ):
        assert hidden not in run.text, hidden
    assert set(run.operations) <= PARTICIPANT_PAGE_OPERATIONS, sorted(
        set(run.operations)
    )
    assert "getParticipantMeeting" in run.operations
    assert not run.refused, run.refused


def test_the_participant_follows_the_live_transcript(
    deployment, users, meeting, shared
) -> None:
    """A line written while a shared Participant follows the meeting reaches them
    over the realtime WebSocket API, carrying the Participant view's fields only;
    a Participant the meeting is not shared with is refused the subscription."""
    pytest.importorskip("websockets")
    call_id, _created, _seeded = meeting
    url = _realtime_url(deployment)
    if not url:
        pytest.fail(
            "the stack has no RealtimeUrl output: it predates the realtime WebSocket API"
        )
    live_id = f"live-{uuid.uuid4()}"
    received = asyncio.run(
        _subscribe(
            url,
            users["listed"].tokens["id"],
            SUBSCRIBE % "CallId SegmentId Transcript Channel Speaker IsPartial",
            {"CallId": call_id},
            lambda: (
                time.sleep(2),
                _put(
                    deployment,
                    _segment(
                        call_id,
                        live_id,
                        "REMOTE",
                        "Integ Speaker",
                        "integ live line",
                        5.0,
                    ),
                ),
            ),
            until=lambda item: item.get("SegmentId") == live_id,
        )
    )
    assert received[0].get("type") == "ack", received
    data = [m for m in received if m.get("type") == "data"]
    assert data, "no live line reached the Participant"
    segment = data[0]["data"]
    assert segment["SegmentId"] == live_id
    assert segment["Transcript"] == "integ live line"
    # The message is projected onto the Participant view, whatever the subscriber asks.
    beyond = set(segment) - PARTICIPANT_VIEW_FIELDS
    assert not beyond, (
        f"the Participant received fields beyond their view: {sorted(beyond)}"
    )

    # A Participant the meeting is not shared with is refused it.
    outsider = asyncio.run(
        _subscribe(
            url,
            users["unlisted"].tokens["id"],
            SUBSCRIBE % "SegmentId",
            {"CallId": call_id},
            lambda: None,
        )
    )
    assert outsider[-1].get("type") == "error", outsider


def test_a_participant_is_refused_a_meeting_not_shared_with_them(
    deployment, users, meeting, shared
) -> None:
    call_id, _created, _seeded = meeting
    unlisted = users["unlisted"]
    for document, field in (
        (GET_MEETING, "getParticipantMeeting"),
        (GET_TRANSCRIPT, "getParticipantMeetingTranscript"),
        (GET_RECORDINGS, "getParticipantMeetingRecordings"),
    ):
        response = probe.call(deployment, unlisted, document, {"CallId": call_id})
        assert "Unauthorized" in _errors(response), (field, response)
        assert not (response.get("data") or {}).get(field), (field, response)
    listed_meetings = _data(
        probe.call(deployment, unlisted, LIST_MEETINGS, {}), "listParticipantMeetings"
    )
    assert call_id not in [m["CallId"] for m in listed_meetings["Meetings"]]
    # The member operations refuse both Participants at the field, shared or not.
    for user in (users["listed"], unlisted):
        for document, variables, operation in (
            (GET_CALL, {"CallId": call_id}, "Query.getCall"),
            (GET_SEGMENTS, {"callId": call_id}, "Query.getTranscriptSegments"),
            (
                UPDATE_PARTICIPANTS,
                {"input": {"CallId": call_id, "Participants": []}},
                "Mutation.updateCallParticipants",
            ),
        ):
            assert probe.refused_at_field(
                probe.call(deployment, user, document, variables), operation
            ), (
                user.username,
                operation,
            )
    # And the owner is refused the Participant view at the field.
    owner_call = probe.call(
        deployment, users["owner"], GET_MEETING, {"CallId": call_id}
    )
    assert probe.refused_at_field(owner_call, "Query.getParticipantMeeting"), owner_call


GET_ATTACHMENTS = """
query GetChatAttachments($callId: ID!, $attachmentId: ID) {
  getChatAttachments(callId: $callId, attachmentId: $attachmentId) {
    ChatAttachments { AttachmentId SegmentId FileName Status Title DownloadUrl PreviewUrl SharedWith S3Key }
  }
}
"""
ADD_ATTACHMENT = """
mutation AddChatAttachment($input: AddChatAttachmentInput!) {
  addChatAttachment(input: $input) { AttachmentId }
}
"""
PREPARE_ATTACHMENTS_ARCHIVE = """
mutation PrepareMeetingArchive($CallId: ID!) {
  prepareMeetingArchive(CallId: $CallId, Contents: CHAT_ATTACHMENTS) { ArchiveId }
}
"""
GET_ARCHIVE = """
query GetMeetingArchive($CallId: ID!, $ArchiveId: ID!) {
  getMeetingArchive(CallId: $CallId, ArchiveId: $ArchiveId) { Status }
}
"""
ATTACHMENT_NAME = "integ-participant-notes.md"
ATTACHMENT_BODY = b"# Integ participant notes\n\n- one\n- two\n"
ATTACHMENT_TIMEOUT_S = 60.0


def _attachment_folder(call_id: str) -> str:
    """The meeting's attachments folder, named as chat-attachments.ts names it."""
    name = re.sub(
        r"_+$", "", re.sub(r"^_+", "", re.sub(r"[^a-zA-Z0-9_.]", "_", call_id))
    )
    return f"lma-chat-attachments/{name}/"


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 - a link the stack signed
        return response.read()


def test_the_participant_reads_and_downloads_the_shared_meetings_chat_attachments(
    deployment, users, meeting, shared
) -> None:
    call_id, _created, seeded = meeting
    assert deployment.recordings_bucket, "the Cognito stack names no S3BucketName"
    s3 = deployment.session.client("s3")
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    attachment_id = f"0000002000-{uuid.uuid4().hex[:8]}"
    folder = _attachment_folder(call_id)
    key = f"{folder}{attachment_id}/{ATTACHMENT_NAME}"
    try:
        s3.put_object(
            Bucket=deployment.recordings_bucket,
            Key=key,
            Body=ATTACHMENT_BODY,
            ContentType="text/markdown",
            ContentDisposition="attachment",
        )
        now = datetime.now(timezone.utc).isoformat()
        _put(
            deployment,
            {
                "EventType": "ADD_CHAT_ATTACHMENT",
                "CallId": call_id,
                "AttachmentId": attachment_id,
                "SegmentId": seeded["chat"],
                "Timestamp": 2.0,
                "FileName": ATTACHMENT_NAME,
                "Platform": "zoom",
                "Kind": "DOCUMENT",
                "Status": "STORED",
                "ContentType": "text/markdown",
                "Size": len(ATTACHMENT_BODY),
                "S3Key": key,
                "Summarize": False,
                "CreatedAt": now,
                "AccessToken": "",
                "IdToken": "",
                "RefreshToken": "",
            },
        )
        stored = wait_for(
            lambda: ddb.get_item(
                TableName=table,
                Key={"PK": {"S": f"att#{call_id}"}, "SK": {"S": f"a#{attachment_id}"}},
                ConsistentRead=True,
            ).get("Item"),
            timeout=ATTACHMENT_TIMEOUT_S,
            interval=3.0,
        )
        assert stored, (
            f"the attachment was not stored within {ATTACHMENT_TIMEOUT_S:.0f}s"
        )

        listed = users["listed"]
        page = _data(
            probe.call(deployment, listed, GET_ATTACHMENTS, {"callId": call_id}),
            "getChatAttachments",
        )
        found = [
            a for a in page["ChatAttachments"] if a["AttachmentId"] == attachment_id
        ]
        assert len(found) == 1, page
        attachment = found[0]
        assert attachment["FileName"] == ATTACHMENT_NAME
        assert attachment["SegmentId"] == seeded["chat"]
        assert attachment["Status"] == "STORED"
        assert attachment["SharedWith"] is None and attachment["S3Key"] is None, (
            attachment
        )
        assert _download(attachment["DownloadUrl"]) == ATTACHMENT_BODY
        one = _data(
            probe.call(
                deployment,
                listed,
                GET_ATTACHMENTS,
                {"callId": call_id, "attachmentId": attachment_id},
            ),
            "getChatAttachments",
        )["ChatAttachments"]
        assert [a["AttachmentId"] for a in one] == [attachment_id]
        assert _download(one[0]["DownloadUrl"]) == ATTACHMENT_BODY

        unlisted = users["unlisted"]
        for variables in (
            {"callId": call_id},
            {"callId": call_id, "attachmentId": attachment_id},
        ):
            refused = probe.call(deployment, unlisted, GET_ATTACHMENTS, variables)
            assert "Unauthorized" in _errors(refused), refused
            assert not (refused.get("data") or {}).get("getChatAttachments"), refused

        for document, variables, operation in (
            (
                ADD_ATTACHMENT,
                {
                    "input": {
                        "CallId": call_id,
                        "AttachmentId": "0000009000-integ",
                        "SegmentId": seeded["chat"],
                        "Timestamp": 9.0,
                        "Kind": "DOCUMENT",
                        "FileName": "never-stored.txt",
                        "Status": "NOT_STORED",
                    }
                },
                "Mutation.addChatAttachment",
            ),
            (
                PREPARE_ATTACHMENTS_ARCHIVE,
                {"CallId": call_id},
                "Mutation.prepareMeetingArchive",
            ),
            (
                GET_ARCHIVE,
                {"CallId": call_id, "ArchiveId": "integ"},
                "Query.getMeetingArchive",
            ),
        ):
            for user in (listed, unlisted):
                response = probe.call(deployment, user, document, variables)
                assert probe.refused_at_field(response, operation), (
                    user.username,
                    operation,
                    response,
                )
    finally:
        paginator = s3.get_paginator("list_object_versions")
        for listing in paginator.paginate(
            Bucket=deployment.recordings_bucket, Prefix=folder
        ):
            for version in listing.get("Versions", []) + listing.get(
                "DeleteMarkers", []
            ):
                s3.delete_object(
                    Bucket=deployment.recordings_bucket,
                    Key=version["Key"],
                    VersionId=version["VersionId"],
                )


FANOUT_SEGMENTS = 40


def _entries(value: Any) -> list:
    if isinstance(value, str):
        return [s.strip() for s in value.strip("[]").split(",") if s.strip()]
    return [s for s in (value or []) if isinstance(s, str)]


def _share_call(call_id: str, created_at: str, expected: Any = None) -> dict:
    shard = f"{int(created_at[11:13]) // 4:02d}"
    call = {
        "CallId": call_id,
        "ListPK": f"cls#{created_at[:10]}#s#{shard}",
        "ListSK": f"ts#{created_at}#id#{call_id}",
    }
    if expected is not None:
        call["ExpectedSharedWith"] = expected
    return call


def _transcript_lists(deployment, call_id: str) -> dict:
    """The sharing list of every item under the meeting's transcript partition, by SK."""
    from boto3.dynamodb.types import TypeDeserializer

    ddb = deployment.session.client("dynamodb")
    deserializer = TypeDeserializer()
    out: dict = {}
    kwargs = {
        "TableName": deployment.ai_resources["EventSourcingTable"],
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": {"S": f"trs#{call_id}"}},
        "ProjectionExpression": "SK, SharedWith",
        "ConsistentRead": True,
    }
    while True:
        page = ddb.query(**kwargs)
        for item in page.get("Items", []):
            shared = item.get("SharedWith")
            out[item["SK"]["S"]] = _entries(
                deserializer.deserialize(shared) if shared else None
            )
        if not page.get("LastEvaluatedKey"):
            return out
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def test_a_share_gives_every_transcript_line_the_new_sharing_list(
    deployment, users, meeting, shared
) -> None:
    """The share dialog's save reaches every transcript line, and finishes (no SharingFanout left)."""
    call_id, created_at, _seeded = meeting
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    current, _auto = _shared_with(deployment, call_id)
    # Lines written before the share, with the sharing list they were written with.
    for i in range(FANOUT_SEGMENTS):
        ddb.put_item(
            TableName=table,
            Item={
                "PK": {"S": f"trs#{call_id}"},
                "SK": {"S": f"ts#{created_at}#id#integ-fanout-{i:03d}"},
                "CallId": {"S": call_id},
                "SegmentId": {"S": f"integ-fanout-{i:03d}"},
                "Channel": {"S": "REMOTE"},
                "Transcript": {"S": f"integ fan-out line {i}"},
                "Speaker": {"S": "Integ Speaker"},
                "IsPartial": {"BOOL": False},
                "StartTime": {"N": str(10 + i)},
                "EndTime": {"N": str(11 + i)},
                "Owner": {"S": users["owner"].username},
                "SharedWith": {"L": [{"S": a} for a in current]},
                "ExpiresAfter": {"N": str(int(time.time()) + 3600)},
            },
        )
    added = f"integ-participant-fanout-{uuid.uuid4().hex[:8]}@example.invalid"
    wanted = current + [added]
    share = probe.call(
        deployment,
        users["owner"],
        SHARE_MEETINGS,
        {
            "input": {
                "Calls": [_share_call(call_id, created_at, expected=current)],
                "MeetingRecipients": ",".join(wanted),
            }
        },
    )
    assert _data(share, "shareMeetings")["Result"] == "Meetings shared successfully", (
        share
    )

    def finished():
        record = read_meeting(ddb, table, call_id) or {}
        lists = _transcript_lists(deployment, call_id)
        done = "SharingFanout" not in record and all(added in v for v in lists.values())
        return done and lists

    lists = wait_for(finished, timeout=SHARE_TIMEOUT_S, interval=3.0)
    assert lists, (
        f"not every transcript line had the new sharing list within {SHARE_TIMEOUT_S:.0f}s: "
        f"{_transcript_lists(deployment, call_id)}"
    )
    assert len(lists) >= FANOUT_SEGMENTS
    assert all(sorted(v) == sorted(wanted) for v in lists.values()), lists
    assert sorted(_shared_with(deployment, call_id)[0]) == sorted(wanted)


def test_a_share_saved_on_a_list_that_has_since_changed_is_refused(
    deployment, users, meeting, shared
) -> None:
    """A save with ExpectedSharedWith that no longer holds changes nothing, and says so."""
    call_id, created_at, _seeded = meeting
    before, auto_before = _shared_with(deployment, call_id)
    stale = [a for a in before if a != users["listed"].username]
    response = probe.call(
        deployment,
        users["owner"],
        SHARE_MEETINGS,
        {
            "input": {
                "Calls": [_share_call(call_id, created_at, expected=stale)],
                "MeetingRecipients": ",".join(stale),
            }
        },
    )
    errors = response.get("errors") or []
    assert [e.get("errorType") for e in errors] == ["SharingListChanged"], response
    assert "sharing list changed" in _errors(response), response
    assert _shared_with(deployment, call_id) == (before, auto_before)


def test_taking_someone_off_the_list_removes_only_the_share_meeting_sharing_made(
    deployment, users, meeting, shared
) -> None:
    call_id, created_at, _seeded = meeting
    owner = users["owner"]
    listed = users["listed"].username
    by_hand = f"integ-participant-byhand-{uuid.uuid4().hex[:8]}@example.invalid"
    shard = f"{int(created_at[11:13]) // 4:02d}"
    share = probe.call(
        deployment,
        owner,
        SHARE_MEETINGS,
        {
            "input": {
                "Calls": [
                    {
                        "CallId": call_id,
                        "ListPK": f"cls#{created_at[:10]}#s#{shard}",
                        "ListSK": f"ts#{created_at}#id#{call_id}",
                    }
                ],
                "MeetingRecipients": f"{listed},{by_hand}",
            }
        },
    )
    assert not share.get("errors"), share
    _data(
        probe.call(
            deployment,
            owner,
            UPDATE_PARTICIPANTS,
            {
                "input": {
                    "CallId": call_id,
                    "Participants": [{"name": "Integ Owner", "email": owner.username}],
                }
            },
        ),
        "updateCallParticipants",
    )
    after = wait_for(
        lambda: (
            listed not in _shared_with(deployment, call_id)[0]
            and _shared_with(deployment, call_id)
        ),
        timeout=SHARE_TIMEOUT_S,
        interval=4.0,
    )
    assert after, "the share of the Participant taken off the list was not removed"
    shared_with, auto_shared = after
    assert by_hand in shared_with
    assert listed not in auto_shared
    refused = probe.call(deployment, users["listed"], GET_MEETING, {"CallId": call_id})
    assert "Unauthorized" in _errors(refused), refused
