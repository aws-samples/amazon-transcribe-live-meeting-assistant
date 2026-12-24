# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The live-delivery probe of test_meeting_notifications.py, without a stack.

Drives meeting_notifications_probe._live with a fake realtime WebSocket
(protocol v1), to pin
down when it publishes a second time and what it records about the first.
Run by `make test-integ-plumbing`.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from collections import deque

import meeting_notifications_probe as probe
import pytest


class _FakeSocket:
    """Acks both subscriptions, then delivers each publish to the subscriptions `deliver` names for it."""

    def __init__(self, deliver: list[set[str]], late: dict[int, set[str]] | None = None):
        self.deliver = deliver
        # Publish number -> subscriptions that receive the previous publish just after it.
        self.late = late or {}
        self.queue: deque = deque()
        self.publishes = 0
        self.subscribed: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def send(self, raw: str) -> None:
        message = json.loads(raw)
        if message["action"] == "subscribe":
            self.subscribed[message["id"]] = (message["field"], message["args"])
            self.queue.append({"type": "ack", "id": message["id"], "cursor": "0"})

    async def recv(self) -> str:
        if not self.queue:
            await asyncio.sleep(0.01)
            raise TimeoutError
        return json.dumps(self.queue.popleft())

    def publish(self) -> dict:
        notification_id = f"n-{self.publishes}"
        names = self.deliver[self.publishes] if self.publishes < len(self.deliver) else set()
        late = {name: f"n-{self.publishes - 1}" for name in self.late.get(self.publishes, set())}
        self.publishes += 1
        deliveries = sorted(late.items()) + [(name, notification_id) for name in sorted(names)]
        for name, delivered_id in deliveries:
            item = {"NotificationId": delivered_id, "CallId": "c-1"}
            self.queue.append({"type": "data", "id": name, "seq": delivered_id, "data": item})
        return {"NotificationId": notification_id}


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(probe, "LIVE_WAIT_SECONDS", 0.3)

    def _run(deliver: list[set[str]], late: dict[int, set[str]] | None = None) -> tuple[dict, _FakeSocket]:
        socket = _FakeSocket(deliver, late)
        monkeypatch.setitem(sys.modules, "websockets", types.SimpleNamespace(connect=lambda *_a, **_k: socket))
        seen = asyncio.run(probe._live("wss://example.invalid", "token", "c-1", socket.publish))
        return seen, socket

    return _run


def test_a_publish_both_subscriptions_receive_is_not_repeated(run) -> None:
    seen, socket = run([{"meeting", "every"}])
    assert socket.subscribed == {
        "meeting": ("onMeetingNotification", {"CallId": "c-1"}),
        "every": ("onMeetingNotification", {}),
    }
    assert socket.publishes == 1
    assert seen["published_id"] == "n-0"
    assert "first_attempt" not in seen


def test_a_publish_a_subscription_misses_is_repeated_once_and_the_miss_kept(run) -> None:
    seen, socket = run([{"every"}, {"meeting", "every"}])
    assert socket.publishes == 2
    assert seen["published_id"] == "n-1"
    assert seen["first_attempt"] == {"published_id": "n-0", "missed": ["meeting"], "arrived_late": []}
    assert [item["NotificationId"] for item in seen["received"]["meeting"]] == ["n-1"]


def test_a_first_publish_that_arrives_during_the_second_wait_is_recorded_as_late(run) -> None:
    seen, socket = run([{"every"}, {"meeting", "every"}], late={1: {"meeting"}})
    assert socket.publishes == 2
    assert seen["first_attempt"] == {"published_id": "n-0", "missed": ["meeting"], "arrived_late": ["meeting"]}
    assert [item["NotificationId"] for item in seen["received"]["meeting"]] == ["n-0", "n-1"]


def test_a_second_miss_is_not_repeated_again(run) -> None:
    seen, socket = run([set(), set()])
    assert socket.publishes == 2
    assert seen["first_attempt"] == {"published_id": "n-0", "missed": ["every", "meeting"], "arrived_late": []}
    assert seen["received"] == {"meeting": [], "every": []}


def test_nothing_is_published_without_both_acks(run, monkeypatch) -> None:
    async def no_ack(self, raw: str) -> None:
        return None

    monkeypatch.setattr(_FakeSocket, "send", no_ack)
    sockets: list[_FakeSocket] = []
    original = _FakeSocket.publish
    monkeypatch.setattr(_FakeSocket, "publish", lambda self: sockets.append(self) or original(self))
    # The wait for the acks gives up by raising, which live_delivery reports as an error.
    with pytest.raises(TimeoutError):
        run([{"meeting", "every"}])
    assert sockets == []
