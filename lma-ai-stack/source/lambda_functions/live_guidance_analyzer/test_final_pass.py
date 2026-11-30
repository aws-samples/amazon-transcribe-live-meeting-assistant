# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The final pass at a meeting's end, on the recorded meeting.

When a meeting ends, one more run reads what no run read (its last minutes) and
the meeting as a whole. Each test asserts one thing the people running the
meeting rely on: its cards are marked as raised after the meeting and live
runs' cards never are; it repeats no card raised before; it is told the meeting
has ended and offered no time check; it is a run like any other, under the run
cap, the item rate and the meeting's switch; and it makes no model call when
there is nothing for it to read.
"""

from __future__ import annotations

import pytest
from test_index import (
    CALL_ID,
    RECORDED,
    answer,
    ask,
    automatic,
    index,
    later,
    name_of,
    pure,
)
from test_index import world as base_world  # noqa: F401 -- the fixture, used through world

END = {"CallId": CALL_ID, "Trigger": "meeting-ended"}


@pytest.fixture
def world(base_world):  # noqa: F811 - the fixture of test_index, under its own name here
    return base_world


def ended(state):
    state["dynamo"].meeting["Status"] = "ENDED"
    return index.handler(END, None)


def owner_gap(segment="S1", **fields):
    entry = {
        "type": "action_missing_owner",
        "subject": "integration session",
        "segments": [segment],
        "title": "Nobody owns scheduling the integration session",
        "body": "The meeting agreed to schedule it, and named nobody to.",
        "severity": "suggestion",
        "confidence": 0.9,
    }
    entry.update(fields)
    return entry


def time_check(**fields):
    entry = {
        "type": "time_check",
        "subject": "time",
        "itemId": "q-budget-owner",
        "segments": ["S1"],
        "title": "Time is nearly up",
        "body": "The budget owner is still open.",
        "confidence": 0.9,
    }
    entry.update(fields)
    return entry


def last_minutes(state, segments=4):
    """The meeting's last few segments, after the last run: fewer than a run needs."""
    later(state, segments=segments)
    assert automatic()["ran"] is False


def guidance_published(state):
    return [p for p in state["published"] if p.get("expires_at") is None]


def test_the_final_pass_reads_the_last_minutes_and_marks_its_cards(world):
    state = world(answers=[answer(), answer(guidance=[owner_gap("S4")])])
    automatic()
    last_minutes(state)
    result = ended(state)
    assert result["ran"] is True and result["final"]["published"] == 1
    (card,) = guidance_published(state)
    assert card["type"] == "action_missing_owner"
    assert card["refs"][-1] == pure.AFTER_MEETING_REF
    content = state["bedrock"].calls[-1]["messages"][0]["content"]
    prepared, current = content[0], content[-1]
    # It reads only the segments no run read, and is told the meeting is over,
    # in the part of the request that changes between runs.
    assert "S4 [" in current["text"] and "S5 [" not in current["text"]
    assert "<meeting_ended>" in current["text"] and "The meeting has ended, at" in current["text"]
    assert "<meeting_ended>" not in prepared["text"]
    # It counts as a run.
    assert state["dynamo"].state["RunCount"] == 2


def test_a_live_runs_cards_are_never_marked_as_after_the_meeting(world):
    state = world(answers=[answer(guidance=[owner_gap(name_of("seg-24"))])])
    automatic()
    (card,) = guidance_published(state)
    assert pure.AFTER_MEETING_REF not in card["refs"]


def test_the_final_pass_repeats_no_card_raised_during_the_meeting(world):
    reworded = ask(segments=["S1"], title="Before you go: who signs off on the budget?")
    state = world(answers=[answer(guidance=[ask()]), answer(guidance=[reworded, owner_gap()])])
    automatic()
    last_minutes(state)
    result = ended(state)
    # The question was raised during the meeting: it is neither raised again nor updated.
    assert [p["type"] for p in guidance_published(state)] == [
        "ask_question",
        "action_missing_owner",
    ]
    assert result["final"]["published"] == 1


def test_the_final_pass_gives_no_time_check(world):
    state = world(answers=[answer(), answer(guidance=[time_check()])])
    automatic()
    last_minutes(state)
    ended(state)
    assert guidance_published(state) == []


def test_the_final_pass_keeps_to_the_runs_per_meeting(world):
    state = world(answers=[answer(guidance=[owner_gap()])], settings={"maxRunsPerMeeting": 1})
    automatic()
    last_minutes(state)
    result = ended(state)
    assert result["ran"] is False and len(state["bedrock"].calls) == 1


def test_the_final_pass_keeps_to_the_items_per_ten_minutes(world):
    state = world(
        answers=[answer(guidance=[ask()]), answer(guidance=[owner_gap()])],
        settings={"maxItemsPer10Min": 1},
    )
    automatic()
    last_minutes(state)
    ended(state)
    assert [p["type"] for p in guidance_published(state)] == ["ask_question"]


def test_with_guidance_off_for_the_meeting_the_end_makes_no_call(world):
    meeting = {**RECORDED["meeting"], "GuidanceEnabled": False}
    state = world(meeting=meeting)
    assert ended(state)["reason"] == "live guidance is off for this meeting"
    assert state["bedrock"].calls == [] and state["dynamo"].claims == 0


def test_once_the_transcript_is_deleted_the_end_makes_no_call(world):
    state = world(meeting={**RECORDED["meeting"], "TranscriptDeletedAt": "2026-11-20T00:00:00Z"})
    assert ended(state)["ran"] is False and state["bedrock"].calls == []


def test_a_meeting_too_short_for_a_first_run_is_not_read_at_its_end(world):
    state = world(segments=RECORDED["segments"][:5])
    result = ended(state)
    assert result["ran"] is False and result["found"] == 0
    assert result["reason"] == "5 segments in the meeting" and state["bedrock"].calls == []
    # The lease is given back, and nothing counted.
    assert "LeaseUntil" not in state["dynamo"].state and "RunCount" not in state["dynamo"].state


def test_with_nothing_unread_the_end_reads_for_agenda_items_never_reached(world):
    state = world(answers=[answer(), answer()])
    automatic()
    ended(state)
    assert len(state["bedrock"].calls) == 2
    current = state["bedrock"].calls[-1]["messages"][0]["content"][-1]["text"]
    assert "(nothing new has been said since the last run)" in current


def test_with_nothing_unread_and_no_agenda_or_open_item_the_end_makes_no_call(world):
    meeting = {**RECORDED["meeting"], "Agenda": "", "Checklist": []}
    state = world(meeting=meeting)
    automatic()
    result = ended(state)
    assert result["reason"] == "nothing new since the last run"
    assert len(state["bedrock"].calls) == 1


def test_a_failed_final_pass_is_logged_and_counted(world):
    state = world(answers=[answer(), RuntimeError("model unavailable")])
    automatic()
    last_minutes(state)
    result = ended(state)
    assert result["ran"] is False and result["reason"] == "the run failed"
    assert state["dynamo"].state["RunCount"] == 2 and "LeaseUntil" not in state["dynamo"].state


# ── the pure parts ───────────────────────────────────────────────────────────


def _candidate(**fields):
    values = dict(
        type="action_missing_owner",
        subject="integration session",
        title="t",
        body="b",
        severity="suggestion",
        confidence=0.9,
        item_id=None,
        segment_ids=["seg-1"],
        priority="should",
    )
    values.update(fields)
    return pure.Candidate(**values)


def test_only_a_card_from_the_final_pass_carries_the_mark():
    assert _candidate().refs() == ["segment:seg-1"]
    assert _candidate(after_meeting=True).refs() == ["segment:seg-1", pure.AFTER_MEETING_REF]


def test_the_cached_part_of_the_request_is_the_same_at_the_end():
    settings = pure.Settings()
    meeting = RECORDED["meeting"]
    live, _ = pure.build_request(meeting, settings, "s", "t", 60.0, "(none yet)")
    _, live_messages = pure.build_request(meeting, settings, "s", "t", 60.0, "(none yet)")
    end_system, end_messages = pure.build_request(
        meeting, settings, "s", "t", 60.0, "(none yet)", ended=True
    )
    assert end_system == live
    assert end_messages[0]["content"][0] == live_messages[0]["content"][0]
    assert pure.FINAL_PASS_INSTRUCTIONS in end_messages[0]["content"][1]["text"]


@pytest.mark.parametrize(
    ("fresh", "said", "runs", "agenda", "skipped"),
    [
        (3, 3, 0, "1. Scope", "3 segments in the meeting"),
        (3, 20, 1, "", None),
        (0, 20, 1, "1. Scope", None),
        (0, 20, 1, "", "nothing new since the last run"),
        (0, 20, 0, "1. Scope", "nothing new since the last run"),
    ],
)
def test_when_the_final_pass_makes_a_model_call(fresh, said, runs, agenda, skipped):
    meeting = {"Agenda": agenda, "Checklist": []}
    assert pure.final_pass_skipped(meeting, pure.Settings(), fresh, said, runs) == skipped
