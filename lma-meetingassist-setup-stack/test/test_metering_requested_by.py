#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's metering records name the signed-in user who asked.

The orchestrator passes ``requested_by`` for a question from the meeting page's
chat or the MCP server; a chat question also carries the ``requester`` its
answer streams to. A request made in the meeting with the wake phrase, and live
guidance research, name nobody, and nothing carries over from one invocation
to the next.
"""

from __future__ import annotations

from datetime import datetime, timezone

import call_metering
import pytest
import strands_meeting_assist_function as handler_module

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _nobody():
    call_metering.set_requested_by(None)
    yield
    call_metering.set_requested_by(None)


@pytest.mark.parametrize(
    "event, expected",
    [
        ({"requested_by": "ann@example.com", "requester": "ann@example.com"}, "ann@example.com"),
        ({"requested_by": "mcp-user"}, "mcp-user"),
        ({"requester": "sam@example.com"}, "sam@example.com"),
        ({"toolScope": "wake_phrase"}, None),
        ({"requested_by": "  "}, None),
        ({"action": "guidance_research", "requested_by": "ann@example.com"}, None),
        ({"action": "warmup"}, None),
    ],
    ids=["chat", "mcp", "chat-without-requested-by", "wake-phrase", "blank", "research", "warmup"],
)
def test_the_person_who_asked_is_read_from_the_request(event, expected):
    assert handler_module.requested_by_of(event) == expected


def test_a_record_names_the_person_set_for_the_invocation(monkeypatch):
    stored = []
    monkeypatch.setenv(call_metering.TABLE_ENV_VAR, "calls")
    monkeypatch.setattr(
        call_metering, "build_item", _capturing(call_metering.build_item, stored)
    )
    monkeypatch.setattr(call_metering, "_client", type("C", (), {"put_item": lambda *a, **k: {}})())
    call_metering.set_requested_by("ann@example.com")
    call_metering.record("call-1", "MeetingAssistant", "bedrock/m", {"requests": 1}, source="t")
    call_metering.set_requested_by(None)
    call_metering.record("call-1", "MeetingAssistant", "bedrock/m", {"requests": 1}, source="t")
    assert [item.get("RequestedBy") for item in stored] == [{"S": "ann@example.com"}, None]


def test_the_handler_sets_the_person_afresh_on_every_invocation(monkeypatch):
    call_metering.set_requested_by("left-over@example.com")
    handler_module.handler({"action": "warmup"}, None)
    assert call_metering._requested_by is None  # pylint: disable=protected-access


def _capturing(build, stored):
    def build_and_keep(*args, **kwargs):
        item = build(*args, expiration_days=1, now=NOW, **kwargs)
        stored.append(item)
        return item

    return build_and_keep
