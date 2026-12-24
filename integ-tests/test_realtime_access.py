# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may connect to the realtime WebSocket API, subscribe, and receive what, on a deployed stack.

The realtime WebSocket API (``RealtimeUrl``) is deployed alongside AppSync's
subscriptions. Its messages come from the mutations the REST API serves, so
the writes here go through the REST API. Checked:

* a handshake is refused without a valid ID token of the web UI's app client
  (none, the subprotocol alone, another app client's, an altered one, an
  access token), and a valid one is answered with ``lma-realtime`` alone, so
  the token is never echoed;
* subscribing follows the meeting access rule: the owner, a User it is shared
  with and an Admin may follow the meeting's transcript, a User it is not
  shared with may not; the Participant view admits a Participant it is shared
  with and no one else;
* a transcript segment and a meeting update written through the REST API reach
  exactly the subscriptions allowed to see them, a Participant receives only
  the Participant view's fields and no assistant channel, and a User following
  every meeting's updates receives nothing of a meeting not shared with them;
* taking a User off the meeting's sharing list closes their subscription to it
  (``complete``, reason ``revoked``).

A throwaway Admin, three Users and two Participants are created for the run and
deleted afterwards, with the meeting.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime

import jwt_tampering
import lma_api_http as api
import pytest
import realtime_client as rt
import role_access_probe as rbac
import security_access_probe as sec

pytest.importorskip("pycognito")
pytest.importorskip("websockets")

ACCOUNTS = (
    ("admin", "Admin"),
    ("owner", "User"),
    ("shared", "User"),
    ("stranger", "User"),
    ("participant", "Participant"),
    ("outsider", "Participant"),
)
#: The fields the Participant transcript subscription carries
#: (participantTranscriptSubscription.js's ALLOWED_FIELDS).
PARTICIPANT_FIELDS = {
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
DELIVERY_SECONDS = 15


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    return rbac.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def realtime_url(deployment) -> str:
    url = deployment.outputs.get("RealtimeUrl")
    if not url:
        pytest.fail(
            "the stack has no RealtimeUrl output: it predates the realtime WebSocket API"
        )
    return url


@pytest.fixture(scope="module")
def transports(deployment) -> api.Transports:
    return api.Transports(
        deployment.appsync_url,
        deployment.outputs["ApiBaseUrl"].rstrip("/"),
        deployment.session,
    )


@pytest.fixture(scope="module")
def users(deployment):
    stamp = datetime.now(UTC).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, f"realtime-{stamp}", ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def meeting(deployment, users):
    made = sec.Meeting(deployment, users["owner"])
    try:
        made.create()
        status, body = sec.as_user(
            deployment,
            users["owner"],
            sec.SHARE,
            {
                "calls": made.calls_input(),
                "to": f"{users['shared'].username}, {users['participant'].username}",
            },
        )
        assert status == 200 and not body.get("errors"), sec.error_text(body)
        assert sec.wait_until(
            lambda: users["participant"].username in made.shared_with(),
            sec.SHARE_WAIT_SECONDS,
        ), "the meeting was not shared"
        yield made
    finally:
        made.cleanup()


def _token(users, label: str) -> str:
    return users[label].tokens["id"]


# ── connecting ──────────────────────────────────────────────────────────────


def test_a_handshake_without_a_valid_token_is_refused(
    deployment, realtime_url, users
) -> None:
    genuine = _token(users, "stranger")
    with sec.TemporaryAppClient(deployment) as other:
        other_client = other.sign_in(users["stranger"])["id"]
    offers = {
        "no subprotocol": [],
        "the subprotocol alone": [rt.SUBPROTOCOL],
        "another app client's token": rt.offered(other_client),
        "a changed payload": rt.offered(
            jwt_tampering.with_claims(
                genuine, **{"cognito:groups": ["Admin"], "lma_role": "Admin"}
            )
        ),
        "a changed signature": rt.offered(
            jwt_tampering.with_altered_signature(genuine)
        ),
        "an unsigned token": rt.offered(jwt_tampering.unsigned(genuine)),
        "an access token": rt.offered(users["stranger"].tokens["access"]),
        "a valid token without the lma-realtime subprotocol": [rt.TOKEN_PREFIX + genuine],
    }
    statuses = {
        name: asyncio.run(rt.handshake_status(realtime_url, protocols))
        for name, protocols in offers.items()
    }
    assert all(status in (400, 401, 403) for status in statuses.values()), statuses


def test_a_handshake_is_answered_with_the_subprotocol_and_never_the_token(
    realtime_url, users
) -> None:
    async def scenario():
        connection = await rt.Realtime.open(realtime_url, _token(users, "owner"))
        try:
            pong = await connection.ping()
            return (
                connection.answered_subprotocol,
                connection.response_header("Sec-WebSocket-Protocol"),
                pong,
            )
        finally:
            await connection.close()

    answered, header, pong = asyncio.run(scenario())
    assert answered == rt.SUBPROTOCOL and header == rt.SUBPROTOCOL, (answered, header)
    assert pong == {"type": "pong"}


# ── subscribing ─────────────────────────────────────────────────────────────

SUBSCRIPTIONS = [
    ("owner", "onAddTranscriptSegment", True, "ack"),
    ("shared", "onAddTranscriptSegment", True, "ack"),
    ("admin", "onAddTranscriptSegment", True, "ack"),
    ("stranger", "onAddTranscriptSegment", True, "error"),
    ("participant", "onAddTranscriptSegment", True, "error"),
    ("participant", "onAddParticipantTranscriptSegment", True, "ack"),
    ("outsider", "onAddParticipantTranscriptSegment", True, "error"),
    ("owner", "onAddParticipantTranscriptSegment", True, "error"),
    ("stranger", "onUpdateCall", False, "ack"),
    ("owner", "onSendChatMessage", True, "ack"),
    ("stranger", "onSendChatMessage", True, "error"),
    ("outsider", "onUpdateCall", False, "error"),
]


def test_subscribing_follows_the_meeting_access_rule(
    realtime_url, users, meeting
) -> None:
    async def scenario():
        found = {}
        for index, (label, field, names_meeting, _) in enumerate(SUBSCRIPTIONS):
            connection = await rt.Realtime.open(realtime_url, _token(users, label))
            try:
                args = {"CallId": meeting.call_id} if names_meeting else {}
                found[index] = await connection.subscribe(f"s{index}", field, args)
            finally:
                await connection.close()
        return found

    answers = asyncio.run(scenario())
    wrong = []
    for index, (label, field, _, expected) in enumerate(SUBSCRIPTIONS):
        frame = answers[index] or {}
        if frame.get("type") != expected:
            wrong.append(f"{field} as {label}: expected {expected}, got {frame}")
        elif expected == "error":
            error = (frame.get("errors") or [{}])[0]
            if error.get("errorType") != "Unauthorized" or error.get("message") != (
                f"Not Authorized to access {field} on type Subscription"
            ):
                wrong.append(f"{field} as {label}: refused in other words: {error}")
        elif not frame.get("cursor"):
            wrong.append(f"{field} as {label}: ack without a cursor")
    assert not wrong, "\n".join(wrong)


# ── delivery ────────────────────────────────────────────────────────────────


def _segment(meeting, users, segment_id: str, channel: str, text: str) -> dict:
    """A final segment as the call event processor writes it: with the meeting's
    owner and sharing list, which each message is filtered on."""
    return {
        "input": {
            "CallId": meeting.call_id,
            "Status": "TRANSCRIBING",
            "SegmentId": segment_id,
            "StartTime": 1.0,
            "EndTime": 2.0,
            "Transcript": text,
            "IsPartial": False,
            "Channel": channel,
            "Speaker": "Integ",
            "Sentiment": "NEUTRAL",
            "Owner": users["owner"].username,
            "SharedWith": f"[{users['shared'].username}, {users['participant'].username}]",
        }
    }


def test_writes_through_the_rest_api_reach_exactly_their_readers(
    realtime_url, transports, users, meeting
) -> None:
    stamp = str(int(time.time()))
    spoken, assistant = f"rt-spoken-{stamp}", f"rt-assistant-{stamp}"

    async def scenario():
        plan = {
            "owner": ("onAddTranscriptSegment", True),
            "shared": ("onAddTranscriptSegment", True),
            "admin": ("onAddTranscriptSegment", True),
            "participant": ("onAddParticipantTranscriptSegment", True),
            "stranger": ("onUpdateCall", False),
            "owner-updates": ("onUpdateCall", True),
        }
        connections = {}
        try:
            for name, (field, names_meeting) in plan.items():
                label = name.split("-")[0]
                connection = await rt.Realtime.open(realtime_url, _token(users, label))
                connections[name] = connection
                ack = await connection.subscribe(
                    "s1", field, {"CallId": meeting.call_id} if names_meeting else {}
                )
                assert ack and ack.get("type") == "ack", (name, ack)
            for segment_id, channel in (
                (spoken, "REMOTE"),
                (assistant, "AGENT_ASSISTANT"),
            ):
                status, body = transports.rest_iam(
                    "addTranscriptSegment",
                    _segment(meeting, users, segment_id, channel, f"{channel} line"),
                )
                assert status == 200, (status, body)
            status, body, _ = transports.rest(
                "updateCallLabels",
                {
                    "input": {
                        "CallId": meeting.call_id,
                        "Labels": [{"Key": "integ", "Value": stamp}],
                    }
                },
                _token(users, "owner"),
            )
            assert status == 200, (status, body)
            await asyncio.gather(
                *(c.drain(DELIVERY_SECONDS) for c in connections.values())
            )
            return {name: c.data("s1") for name, c in connections.items()}
        finally:
            await asyncio.gather(
                *(c.close() for c in connections.values()), return_exceptions=True
            )

    delivered = asyncio.run(scenario())

    def segment_ids(name):
        return {m.get("SegmentId") for m in delivered[name] if isinstance(m, dict)}

    for name in ("owner", "shared", "admin"):
        assert {spoken, assistant} <= segment_ids(name), (name, delivered[name])
    participant = [
        m for m in delivered["participant"] if m.get("SegmentId") in (spoken, assistant)
    ]
    assert [m["SegmentId"] for m in participant] == [spoken], delivered["participant"]
    assert set(participant[0]) <= PARTICIPANT_FIELDS, sorted(participant[0])
    updates = [
        m for m in delivered["owner-updates"] if m.get("CallId") == meeting.call_id
    ]
    assert updates and any(
        any(label.get("Value") == stamp for label in (m.get("Labels") or []))
        for m in updates
    ), delivered["owner-updates"]
    leaked = [
        m
        for m in delivered["stranger"]
        if isinstance(m, dict) and m.get("CallId") == meeting.call_id
    ]
    assert not leaked, leaked


def test_taking_a_user_off_the_sharing_list_closes_their_subscription(
    realtime_url, transports, users, meeting
) -> None:
    def share_with(*labels: str) -> None:
        status, body = transports.rest_iam(
            "shareCall",
            {
                "input": {
                    "CallId": meeting.call_id,
                    **meeting.list_keys,
                    "SharedWith": [users[label].username for label in labels],
                    "Owner": users["owner"].username,
                }
            },
        )
        assert status == 200, (status, body)

    async def scenario():
        connection = await rt.Realtime.open(realtime_url, _token(users, "shared"))
        try:
            ack = await connection.subscribe(
                "s1", "onUpdateCall", {"CallId": meeting.call_id}
            )
            assert ack and ack.get("type") == "ack", ack
            share_with("participant")
            return await connection.wait_for(
                lambda f: f.get("id") == "s1" and f.get("type") == "complete",
                DELIVERY_SECONDS,
            )
        finally:
            await connection.close()

    try:
        closed = asyncio.run(scenario())
    finally:
        # The module's meeting is shared as the other tests expect it.
        share_with("shared", "participant")
    assert closed == {"type": "complete", "id": "s1", "reason": "revoked"}, closed
