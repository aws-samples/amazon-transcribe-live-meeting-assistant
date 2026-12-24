#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's control_vp_browser tool.

What has to hold: each action queues one Chrome DevTools MCP command for the
meeting's Virtual Participant in the realtime table (lma_realtime.vp_commands),
an unknown action or a missing URL queues nothing, and a deployment without the
realtime table neither offers the tool nor queues anything.
"""

from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import strands_meeting_assist_function as handler_module  # noqa: E402
import strands_stand_in  # noqa: E402 -- scripts/testing, on the path via conftest.py
from lma_realtime import vp_commands  # noqa: E402
from lma_realtime.store import MemoryStore  # noqa: E402

CALL = "Design review - 2026-12-24"


@pytest.fixture
def queue(monkeypatch):
    strands_stand_in.install(monkeypatch)
    monkeypatch.setattr(handler_module, "LMA_API_CONFIGURED", False)  # no thinking steps
    monkeypatch.setattr(handler_module, "VP_COMMAND_TABLE", "realtime-table")
    store = MemoryStore()
    monkeypatch.setattr(
        handler_module,
        "_queue_vp_command",
        lambda call_id, command: vp_commands.enqueue(store, call_id, command),
    )
    return store


def _queued(store) -> list:
    return [json.loads(item["Command"]) for item in vp_commands.pending(store, CALL)]


def test_open_url_queues_a_new_page_command_for_the_meeting(queue):
    control = handler_module.create_vp_browser_control_tool(call_id=CALL)
    answer = control(action="open_url", url="https://example.com/pricing")
    assert "open https://example.com/pricing in a new tab" in answer
    [command] = _queued(queue)
    assert command["toolName"] == "new_page"
    assert json.loads(command["arguments"]) == {"url": "https://example.com/pricing"}
    assert command["CallId"] == CALL
    assert command["commandId"]


def test_screenshot_queues_a_take_screenshot_command(queue):
    control = handler_module.create_vp_browser_control_tool(call_id=CALL)
    answer = control(action="screenshot")
    [command] = _queued(queue)
    assert command["toolName"] == "take_screenshot"
    # The command is queued, not run: the answer must not claim a screenshot.
    assert "captured" not in answer.lower() and "queued" in answer


@pytest.mark.parametrize("action, url", [("navigate", "https://a"), ("open_url", "")])
def test_an_unusable_request_queues_nothing(queue, action, url):
    control = handler_module.create_vp_browser_control_tool(call_id=CALL)
    control(action=action, url=url)
    assert _queued(queue) == []


def test_without_the_realtime_table_nothing_is_offered_or_queued(queue, monkeypatch):
    monkeypatch.setattr(handler_module, "VP_COMMAND_TABLE", "")
    assert handler_module.vp_browser_control_available() is False
    control = handler_module.create_vp_browser_control_tool(call_id=CALL)
    assert "not available" in control(action="screenshot")
    assert _queued(queue) == []


def test_with_the_realtime_table_and_the_layer_the_tool_is_offered(queue):
    assert handler_module.vp_browser_control_available() is True


def test_a_queue_failure_is_answered_not_raised(queue, monkeypatch):
    def fail(_call_id, _command):
        raise RuntimeError("throttled")

    monkeypatch.setattr(handler_module, "_queue_vp_command", fail)
    control = handler_module.create_vp_browser_control_tool(call_id=CALL)
    assert control(action="screenshot").startswith("Error controlling Virtual Participant browser")
