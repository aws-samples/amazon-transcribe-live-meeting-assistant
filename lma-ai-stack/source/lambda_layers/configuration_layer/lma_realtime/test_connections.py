# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of lma_realtime.connections: the WebSocket API's routes.

No AWS: the store is a MemoryStore and the sender records the frames.
"""

from __future__ import annotations

import json

import pytest

from lma_realtime import connections, keys
from lma_realtime.connections import Connections
from lma_realtime.publisher import Publisher
from lma_realtime.sender import RecordingSender
from lma_realtime.store import MemoryStore

NOW = 1_800_000_000.0
OWNER = "owner@example.com"
LISTED = "listed@example.com"
STRANGER = "stranger@example.com"
MEETING = {"PK": "c#m1", "SK": "c#m1", "CallId": "m1", "Owner": OWNER, "SharedWith": [LISTED]}


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def setup(meetings=None):
    store, sender, clock = MemoryStore(), RecordingSender(), Clock()
    table = {"m1": MEETING, **(meetings or {})}
    return Connections(store, sender, table.get, clock=clock), store, sender, clock


def connect_event(connection="k1", username=OWNER, role="User", protocols=None, exp=NOW + 3600):
    offered = protocols if protocols is not None else "lma-realtime, lma-realtime.id-token.x.y.z"
    return {
        "requestContext": {
            "routeKey": "$connect",
            "connectionId": connection,
            "authorizer": {
                "username": username,
                "sub": f"sub-{username}",
                "role": role,
                "groups": role,
                "exp": exp,
                "iat": NOW - 10,
            },
            "identity": {"sourceIp": "192.0.2.1"},
        },
        "headers": {"Sec-WebSocket-Protocol": offered},
    }


def frame_event(body, connection="k1", route="subscribe") -> dict:
    return {
        "requestContext": {"routeKey": route, "connectionId": connection},
        "body": body if isinstance(body, str) else json.dumps(body),
    }


def connected(handler, connection="k1", **kwargs) -> None:
    answer = handler.handle(connect_event(connection, **kwargs))
    assert answer["statusCode"] == 200


def test_connecting_answers_the_subprotocol_without_the_token() -> None:
    handler, store, _, _ = setup()
    answer = handler.handle(connect_event())
    assert answer == {"statusCode": 200, "headers": {"Sec-WebSocket-Protocol": "lma-realtime"}}
    stored = store.connection("k1")
    assert stored["Username"] == OWNER and stored["Role"] == "User"
    assert stored["TokenExp"] == NOW + 3600 and stored["GSI1PK"] == f"u#{OWNER}"
    assert "x.y.z" not in json.dumps(stored)


def test_a_handshake_without_the_lma_subprotocol_is_refused() -> None:
    handler, store, _, _ = setup()
    assert handler.handle(connect_event(protocols="graphql-ws"))["statusCode"] == 400
    assert store.connection("k1") is None


@pytest.mark.parametrize(
    "authorizer",
    [{}, {"username": OWNER, "role": "User"}, {"username": OWNER, "sub": "s", "role": "Guest"}],
)
def test_a_connect_without_a_verified_caller_is_refused(authorizer) -> None:
    handler, store, _, _ = setup()
    event = connect_event()
    event["requestContext"]["authorizer"] = authorizer
    assert handler.handle(event)["statusCode"] == 403
    assert store.connection("k1") is None


def test_the_token_is_read_from_the_offered_subprotocols() -> None:
    offered = connections.offered_subprotocols(
        {"sec-websocket-protocol": "lma-realtime, lma-realtime.id-token.aaa.bbb.ccc"}
    )
    assert offered == ["lma-realtime", "lma-realtime.id-token.aaa.bbb.ccc"]
    assert connections.token_from_subprotocols(offered) == "aaa.bbb.ccc"
    assert connections.token_from_subprotocols(["lma-realtime"]) is None


def test_subscribing_to_a_readable_meeting_is_acknowledged_with_a_cursor() -> None:
    handler, store, sender, _ = setup()
    connected(handler)
    handler.handle(
        frame_event(
            {"action": "subscribe", "id": "s1", "field": "onUpdateCall", "args": {"CallId": "m1"}}
        )
    )
    [frame] = sender.frames("k1")
    assert frame["type"] == "ack" and frame["id"] == "s1"
    assert frame["cursor"] == keys.seq_floor(int(NOW * 1000))
    assert [s[:2] for s in store.subscriptions_of("k1")] == [("onUpdateCall", "m1")]


def test_the_cursor_is_the_meetings_journal_head() -> None:
    handler, store, sender, _ = setup()
    store.put_journal(keys.meeting_journal("m1"), "1800000000000-abcdef-000001", {}, now=NOW)
    connected(handler)
    handler.handle(
        frame_event(
            {
                "action": "subscribe",
                "id": "s1",
                "field": "onAddTranscriptSegment",
                "args": {"CallId": "m1"},
            }
        )
    )
    assert sender.frames("k1")[0]["cursor"] == "1800000000000-abcdef-000001"


def test_subscribing_to_a_meeting_the_caller_cannot_read_is_refused_in_appsyncs_words() -> None:
    handler, store, sender, _ = setup()
    connected(handler, username=STRANGER)
    handler.handle(
        frame_event(
            {
                "action": "subscribe",
                "id": "s1",
                "field": "onAddTranscriptSegment",
                "args": {"CallId": "m1"},
            }
        )
    )
    [frame] = sender.frames("k1")
    assert frame["type"] == "error" and frame["id"] == "s1"
    assert frame["errors"][0]["errorType"] == "Unauthorized"
    assert frame["errors"][0]["message"] == (
        "Not Authorized to access onAddTranscriptSegment on type Subscription"
    )
    assert store.subscriptions_of("k1") == []


def test_a_participant_cannot_open_a_users_subscription() -> None:
    handler, _, sender, _ = setup()
    connected(handler, username=LISTED, role="Participant")
    handler.handle(
        frame_event(
            {"action": "subscribe", "id": "s1", "field": "onUpdateCall", "args": {"CallId": "m1"}}
        )
    )
    assert sender.frames("k1")[0]["errors"][0]["errorType"] == "Unauthorized"


def test_the_identity_is_the_stored_connections_not_the_frames() -> None:
    handler, _, sender, _ = setup()
    connected(handler, username=STRANGER)
    handler.handle(
        frame_event(
            {
                "action": "subscribe",
                "id": "s1",
                "field": "onAddTranscriptSegment",
                "args": {"CallId": "m1"},
                "identity": {"username": OWNER, "groups": ["Admin"]},
                "username": OWNER,
            }
        )
    )
    assert sender.frames("k1")[0]["type"] == "error"


def test_a_frame_on_a_connection_this_api_did_not_store_closes_it() -> None:
    handler, _, sender, _ = setup()
    handler.handle(frame_event({"action": "ping"}, connection="unknown"))
    assert sender.closed == ["unknown"] and sender.sent == []


def test_a_connection_whose_token_expired_is_sent_reauth_and_closed() -> None:
    handler, store, sender, clock = setup()
    connected(handler, exp=NOW + 60)
    clock.now = NOW + 60 + connections.TOKEN_GRACE_SECONDS + 1
    handler.handle(frame_event({"action": "ping"}))
    assert sender.frames("k1") == [{"type": "reauth"}]
    assert sender.closed == ["k1"] and store.connection("k1") is None


def test_ping_is_answered_with_pong() -> None:
    handler, _, sender, _ = setup()
    connected(handler)
    handler.handle(frame_event({"action": "ping"}, route="ping"))
    assert sender.frames("k1") == [{"type": "pong"}]


@pytest.mark.parametrize(
    "body",
    ["not json", "[1, 2]", json.dumps({"action": "subscribe", "id": "x" * 17_000})],
)
def test_a_malformed_or_oversized_frame_is_answered_with_an_error(body) -> None:
    handler, store, sender, _ = setup()
    connected(handler)
    handler.handle(frame_event(body, route="$default"))
    [frame] = sender.frames("k1")
    assert frame["type"] == "error" and frame["errors"][0]["errorType"] == "BadRequest"
    assert store.subscriptions_of("k1") == []


def test_an_unknown_action_is_answered_with_an_error() -> None:
    handler, _, sender, _ = setup()
    connected(handler)
    handler.handle(frame_event({"action": "publish", "id": "s1"}, route="$default"))
    assert sender.frames("k1")[0]["errors"][0]["message"] == "Unknown action"


@pytest.mark.parametrize("subscription_id", ["", "has space", "x" * 65, "a#b", None])
def test_a_subscription_id_outside_the_key_alphabet_is_refused(subscription_id) -> None:
    handler, store, sender, _ = setup()
    connected(handler)
    handler.handle(
        frame_event({"action": "subscribe", "id": subscription_id, "field": "onCreateCall"})
    )
    assert sender.frames("k1")[0]["type"] == "error"
    assert store.subscriptions_of("k1") == []


def test_an_id_already_open_on_the_connection_is_refused() -> None:
    handler, _, sender, _ = setup()
    connected(handler)
    for _ in range(2):
        handler.handle(frame_event({"action": "subscribe", "id": "s1", "field": "onCreateCall"}))
    assert [f["type"] for f in sender.frames("k1")] == ["ack", "error"]


def test_a_connection_holds_at_most_fifty_subscriptions() -> None:
    handler, store, sender, _ = setup()
    connected(handler)
    for number in range(connections.MAX_SUBSCRIPTIONS + 1):
        handler.handle(
            frame_event({"action": "subscribe", "id": f"s{number}", "field": "onCreateCall"})
        )
    frames = sender.frames("k1")
    assert [f["type"] for f in frames].count("ack") == connections.MAX_SUBSCRIPTIONS
    assert frames[-1]["errors"][0]["errorType"] == "LimitExceeded"


def test_unsubscribing_removes_the_subscription() -> None:
    handler, store, sender, _ = setup()
    connected(handler)
    handler.handle(frame_event({"action": "subscribe", "id": "s1", "field": "onCreateCall"}))
    handler.handle(frame_event({"action": "unsubscribe", "id": "s1"}, route="unsubscribe"))
    assert sender.frames("k1")[-1] == {"type": "complete", "id": "s1", "reason": "unsubscribed"}
    assert store.subscriptions_of("k1") == []
    handler.handle(frame_event({"action": "unsubscribe", "id": "s1"}, route="unsubscribe"))
    assert sender.frames("k1")[-1]["errors"][0]["errorType"] == "NotFound"


def test_disconnecting_deletes_the_connection_and_its_subscriptions() -> None:
    handler, store, _, _ = setup()
    connected(handler)
    handler.handle(
        frame_event(
            {"action": "subscribe", "id": "s1", "field": "onUpdateCall", "args": {"CallId": "m1"}}
        )
    )
    handler.handle({"requestContext": {"routeKey": "$disconnect", "connectionId": "k1"}})
    assert store.connection("k1") is None
    assert store.subscriptions("onUpdateCall", "m1") == []


def test_a_subscription_opened_here_receives_what_the_publisher_sends() -> None:
    handler, store, sender, _ = setup()
    connected(handler, connection="owner")
    connected(handler, connection="stranger", username=STRANGER)
    for connection in ("owner", "stranger"):
        handler.handle(
            frame_event(
                {"action": "subscribe", "id": "s1", "field": "onUpdateCall"}, connection=connection
            )
        )
    Publisher(store, sender, clock=Clock()).publish(
        "updateCallStatus", {**MEETING, "Status": "ENDED", "SharedWith": f"[{LISTED}]"}
    )
    data = [f for f in sender.frames("owner") if f["type"] == "data"]
    assert data and data[0]["data"]["Status"] == "ENDED"
    assert [f["type"] for f in sender.frames("stranger")] == ["ack"]


def test_the_participant_transcript_subscription_needs_a_listed_participant() -> None:
    handler, _, sender, _ = setup()
    connected(handler, connection="p", username=LISTED, role="Participant")
    connected(handler, connection="u", username=OWNER, role="User")
    for connection in ("p", "u"):
        handler.handle(
            frame_event(
                {
                    "action": "subscribe",
                    "id": "s1",
                    "field": "onAddParticipantTranscriptSegment",
                    "args": {"CallId": "m1"},
                },
                connection=connection,
            )
        )
    assert sender.frames("p")[0]["type"] == "ack"
    assert sender.frames("u")[0]["type"] == "error"


@pytest.mark.parametrize("field", ["onUpdateCall", "onSendChatMessage"])
def test_a_subscription_argument_over_the_key_bound_is_refused_before_any_read(field) -> None:
    reads = []

    def read(call_id):
        reads.append(call_id)
        return None

    store, sender = MemoryStore(), RecordingSender()
    handler = Connections(store, sender, read, clock=Clock())
    connected(handler)
    handler.handle(
        frame_event(
            {"action": "subscribe", "id": "s1", "field": field, "args": {"CallId": "x" * 1000}}
        )
    )
    frame = sender.frames("k1")[0]
    assert frame["type"] == "error" and frame["id"] == "s1"
    assert frame["errors"][0]["errorType"] == "ValidationError"
    assert reads == [] and store.subscriptions_of("k1") == []


def test_a_subscription_argument_at_the_bound_is_accepted() -> None:
    from lma_realtime.subscribe import MAX_ARGUMENT_BYTES

    handler, _, sender, _ = setup()
    connected(handler)
    call_id = "x" * MAX_ARGUMENT_BYTES
    handler.handle(
        frame_event(
            {
                "action": "subscribe",
                "id": "s1",
                "field": "onUpdateCall",
                "args": {"CallId": call_id},
            }
        )
    )
    assert sender.frames("k1")[0]["type"] == "ack"


def test_a_failure_while_subscribing_is_answered_with_an_error_frame() -> None:
    def read(_call_id):
        raise RuntimeError("table unavailable")

    store, sender = MemoryStore(), RecordingSender()
    handler = Connections(store, sender, read, clock=Clock())
    connected(handler)
    handler.handle(
        frame_event(
            {
                "action": "subscribe",
                "id": "s1",
                "field": "onSendChatMessage",
                "args": {"CallId": "m1"},
            }
        )
    )
    frame = sender.frames("k1")[0]
    assert frame == {
        "type": "error",
        "id": "s1",
        "errors": [
            {"message": "The subscription could not be opened", "errorType": "InternalError"}
        ],
    }
    assert store.subscriptions_of("k1") == []


def test_every_key_built_from_an_argument_at_the_bound_fits_dynamodb() -> None:
    """DynamoDB caps a partition key at 2,048 bytes and a sort key at 1,024."""
    from lma_api import specs

    from lma_realtime.subscribe import MAX_ARGUMENT_BYTES

    call_id = "é" * (MAX_ARGUMENT_BYTES // 2)  # two bytes each
    assert len(call_id.encode("utf-8")) == MAX_ARGUMENT_BYTES
    subscription_id = "i" * 64
    connection_id = "c" * 128
    longest = max(specs.subscription_map()["subscriptions"], key=len)
    built = [
        {"PK": f"c#{call_id}", "SK": f"c#{call_id}"},  # the meeting row
        keys.subscription(longest, call_id, connection_id, subscription_id),
        keys.back_reference(connection_id, longest, call_id, subscription_id),
        {"PK": keys.meeting_journal(call_id), "SK": "0" * 40},
    ]
    for key in built:
        assert len(key["PK"].encode("utf-8")) <= 2048, key["PK"][:40]
        assert len(key["SK"].encode("utf-8")) <= 1024, key["SK"][:40]
