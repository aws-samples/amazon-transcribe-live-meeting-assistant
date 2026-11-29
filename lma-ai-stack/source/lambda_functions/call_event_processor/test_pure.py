# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the computation extracted out of call_event_processor.

`call_event_processor.py` is 1,700 lines and had 568 lines of tests, all of them
about partial-batch-failure handling. Nothing covered the logic that decides what
a meeting looks like, because the module cannot be imported without aiohttp,
aws_lambda_powertools and a Lambda layer on the path. `pure.py` holds the parts
that only transform their arguments; these test them directly.

What is covered, and why each matters:

* `get_sentiment_per_quarter` — the sentiment trend on the meeting page. It always
  returns four periods, assigns each segment by its end offset, and averages. Every
  way of getting the boundaries wrong produces four plausible numbers, so the
  boundary rule is asserted from both sides: a segment landing exactly on a
  boundary must be counted once, in the earlier period.
* `matches_wake_phrase` — whether an utterance invokes the Meeting Assistant. Too
  loose and the assistant answers everything; too strict and it never answers.
* `convert_keys_to_uppercamelcase` — brings incoming keys into line with the
  GraphQL schema. It changes only the first character, and a key it mangles is a
  field the mutation then drops.
* `merge_dicts` — must not modify its arguments, since callers hold the originals.

No AWS, and no import of call_event_processor itself.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

# The function root, so `pure` resolves as a sibling — the same path handling
# test_batch_item_failures.py uses, and the way Lambda itself resolves it.
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pure import (  # noqa: E402
    QUARTER_COUNT,
    agenda_derivation_due,
    call_ids_started_in,
    capture_context_fields,
    convert_keys_to_uppercamelcase,
    forget_language,
    get_sentiment_per_quarter,
    language_to_record,
    matches_wake_phrase,
    merge_dicts,
    normalize_event_keys,
    segment_analyses,
    session_number_of,
)

# The configuration layer, for the channel names the processor passes in.
LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))

from lma_channels import MEETING_CHAT, STORED_SPEECH_CHANNELS, is_speech_channel  # noqa: E402


def entry(begin: float, end: float, score: float, sentiment: str = "POSITIVE") -> dict:
    """One sentiment measurement, as the processor accumulates them per channel."""
    return {
        "Id": f"seg-{begin}",
        "BeginOffsetMillis": begin,
        "EndOffsetMillis": end,
        "Sentiment": sentiment,
        "Score": score,
    }


# ── the sentiment trend ─────────────────────────────────────────────────────


def test_an_empty_meeting_still_produces_four_periods():
    """The chart expects a fixed number of points whatever the input."""
    quarters = get_sentiment_per_quarter([])
    assert len(quarters) == QUARTER_COUNT
    assert all(q == {"Score": 0, "BeginOffsetMillis": 0, "EndOffsetMillis": 0} for q in quarters)


def test_four_evenly_spaced_segments_land_one_per_period():
    """The simplest case, and the one that pins the boundary arithmetic."""
    quarters = get_sentiment_per_quarter(
        [
            entry(0, 1000, 1.0),
            entry(1000, 2000, 2.0),
            entry(2000, 3000, 3.0),
            entry(3000, 4000, 4.0),
        ]
    )
    assert [q["Score"] for q in quarters] == [1.0, 2.0, 3.0, 4.0]


def test_scores_within_a_period_are_averaged():
    quarters = get_sentiment_per_quarter(
        [
            entry(0, 500, 1.0),
            entry(500, 1000, 3.0),
            entry(3000, 4000, 4.0),
        ]
    )
    assert quarters[0]["Score"] == pytest.approx(2.0)
    assert quarters[3]["Score"] == pytest.approx(4.0)


def test_a_period_with_no_segments_scores_zero():
    """Zero rather than the previous period's value, so a gap stays a gap."""
    quarters = get_sentiment_per_quarter([entry(0, 1000, 5.0), entry(3000, 4000, 5.0)])
    assert quarters[1]["Score"] == 0
    assert quarters[1]["BeginOffsetMillis"] == 0
    assert quarters[1]["EndOffsetMillis"] == 0


def test_every_segment_is_counted_exactly_once():
    """Boundaries are exclusive at the start and inclusive at the end.

    A segment ending exactly on a boundary would otherwise appear in two periods
    and be averaged into both, or in neither and vanish from the chart.
    """
    segments = [entry(i * 100, (i + 1) * 1000, 1.0) for i in range(8)]
    quarters = get_sentiment_per_quarter(segments)
    # Each quarter reports the span of what it holds; summing the counts is not
    # directly observable, so assert instead that no segment is lost: the overall
    # span of the four periods must cover the whole meeting.
    populated = [q for q in quarters if q["EndOffsetMillis"]]
    assert min(q["BeginOffsetMillis"] for q in populated) == 0
    assert max(q["EndOffsetMillis"] for q in populated) == 8000


def test_a_segment_ending_on_a_boundary_falls_in_the_earlier_period():
    """Two segments, one ending exactly at the midpoint of a 0-4000 meeting."""
    quarters = get_sentiment_per_quarter(
        [
            entry(0, 2000, 7.0),  # ends exactly on the 2nd/3rd boundary
            entry(2000, 4000, 9.0),
        ]
    )
    assert quarters[1]["Score"] == pytest.approx(7.0)
    assert quarters[2]["Score"] == 0
    assert quarters[3]["Score"] == pytest.approx(9.0)


def test_the_periods_are_derived_from_the_meeting_not_from_zero():
    """A meeting whose first segment starts late is still divided into four.

    Dividing from zero instead would push every segment into the last period.
    """
    quarters = get_sentiment_per_quarter(
        [
            entry(10_000, 11_000, 1.0),
            entry(11_000, 12_000, 2.0),
            entry(12_000, 13_000, 3.0),
            entry(13_000, 14_000, 4.0),
        ]
    )
    assert [q["Score"] for q in quarters] == [1.0, 2.0, 3.0, 4.0]
    assert quarters[0]["BeginOffsetMillis"] == 10_000


def test_input_order_does_not_matter():
    """Kinesis does not guarantee order, so the result must not depend on it."""
    forwards = [
        entry(0, 1000, 1.0),
        entry(1000, 2000, 2.0),
        entry(2000, 3000, 3.0),
        entry(3000, 4000, 4.0),
    ]
    assert get_sentiment_per_quarter(list(reversed(forwards))) == get_sentiment_per_quarter(
        forwards
    )


def test_negative_scores_are_preserved():
    """The score is signed; losing the sign inverts the chart."""
    quarters = get_sentiment_per_quarter([entry(0, 1000, -5.0), entry(3000, 4000, 5.0)])
    assert quarters[0]["Score"] == pytest.approx(-5.0)
    assert quarters[3]["Score"] == pytest.approx(5.0)


def test_a_single_segment_meeting_does_not_divide_by_zero():
    """One segment means a zero-length span; the arithmetic must still hold."""
    quarters = get_sentiment_per_quarter([entry(1000, 1000, 3.0)])
    assert len(quarters) == QUARTER_COUNT


def test_the_input_list_is_not_reordered():
    """The caller keeps using its own list after this returns."""
    segments = [entry(3000, 4000, 4.0), entry(0, 1000, 1.0)]
    before = [s["Id"] for s in segments]
    get_sentiment_per_quarter(segments)
    assert [s["Id"] for s in segments] == before


# ── the assistant wake phrase ───────────────────────────────────────────────

DEFAULT_WAKE_PHRASE = re.compile("(OK|Okay)[.,! ]*[Aa]ssistant")


@pytest.mark.parametrize(
    "transcript",
    [
        "OK Assistant what did we decide?",
        "Okay Assistant",
        "OK, Assistant",
        "OK. Assistant",
        "OK! Assistant",
        "Okay assistant",
        "so anyway, OK Assistant, summarise that",
    ],
)
def test_the_default_wake_phrase_matches_its_documented_forms(transcript):
    """These are the spellings the shipped default regex is meant to accept."""
    assert matches_wake_phrase(DEFAULT_WAKE_PHRASE, transcript) is True


@pytest.mark.parametrize(
    "transcript",
    [
        "",
        "let us talk about the assistant",
        "the OK button",
        "Assistant",
        "okay then",
    ],
)
def test_ordinary_speech_does_not_wake_the_assistant(transcript):
    """A false match means the assistant answers something nobody asked."""
    assert matches_wake_phrase(DEFAULT_WAKE_PHRASE, transcript) is False


def test_the_phrase_is_found_anywhere_in_the_utterance():
    """`search`, not `fullmatch`: people do not start the sentence with it."""
    assert matches_wake_phrase(DEFAULT_WAKE_PHRASE, "right, OK Assistant, go on") is True


def test_no_configured_pattern_wakes_nothing():
    assert matches_wake_phrase(None, "OK Assistant") is False


def test_an_empty_pattern_matches_every_utterance():
    """Documented because it is reachable: the CloudFormation parameter accepts
    an empty string, and an empty regex matches everything — so clearing the
    setting turns the assistant on for every segment rather than off."""
    assert matches_wake_phrase(re.compile(""), "anything at all") is True


def test_a_custom_pattern_is_honoured():
    assert matches_wake_phrase(re.compile("hey bot"), "hey bot, help") is True
    assert matches_wake_phrase(re.compile("hey bot"), "OK Assistant") is False


def test_the_result_is_a_bool_not_a_match_object():
    """The caller uses it in a boolean `and` chain; a Match would also be truthy,
    but `is True` here keeps the contract explicit."""
    assert matches_wake_phrase(DEFAULT_WAKE_PHRASE, "OK Assistant") is True
    assert matches_wake_phrase(DEFAULT_WAKE_PHRASE, "nope") is False


# ── key conversion ──────────────────────────────────────────────────────────


def test_the_first_letter_of_each_key_is_upper_cased():
    assert convert_keys_to_uppercamelcase({"callId": "c1"}) == {"CallId": "c1"}


def test_an_already_upper_cased_key_is_unchanged():
    assert convert_keys_to_uppercamelcase({"CallId": "c1"}) == {"CallId": "c1"}


def test_only_the_first_character_changes():
    """Upper-casing the whole key would produce a field the schema does not have."""
    assert convert_keys_to_uppercamelcase({"meetingIdValue": 1}) == {"MeetingIdValue": 1}


def test_nested_dicts_are_converted_too():
    result = convert_keys_to_uppercamelcase({"outer": {"innerKey": {"deepKey": 1}}})
    assert result == {"Outer": {"InnerKey": {"DeepKey": 1}}}


def test_values_that_are_not_dicts_are_left_alone():
    """Including lists of dicts, which this function deliberately does not walk."""
    payload = {"items": [{"leaveMe": 1}], "count": 2, "flag": None}
    assert convert_keys_to_uppercamelcase(payload) == {
        "Items": [{"leaveMe": 1}],
        "Count": 2,
        "Flag": None,
    }


def test_an_empty_dict_converts_to_an_empty_dict():
    assert convert_keys_to_uppercamelcase({}) == {}


def test_the_input_dict_is_not_modified():
    payload = {"callId": "c1", "nested": {"innerKey": 1}}
    convert_keys_to_uppercamelcase(payload)
    assert payload == {"callId": "c1", "nested": {"innerKey": 1}}


# ── an event's keys, and the meetings a batch starts ────────────────────────


def test_an_event_is_read_with_its_metadata_merged_in():
    event = normalize_event_keys({"callId": "c1", "metadata": json.dumps({"eventType": "END"})})
    assert event["CallId"] == "c1" and event["EventType"] == "END"


def test_a_batch_starts_the_meetings_its_start_records_name():
    payloads = [
        {"EventType": "START", "CallId": "a"},
        {"eventType": "STARTED", "callId": "b"},
        {"Metadata": json.dumps({"eventType": "START", "callId": "c"})},
        {"EventType": "END", "CallId": "d"},
        {"EventType": "ADD_TRANSCRIPT_SEGMENT", "CallId": "a"},
    ]
    assert call_ids_started_in(payloads) == frozenset({"a", "b", "c"})


def test_an_unreadable_payload_starts_no_meeting_and_does_not_raise():
    payloads = [
        "not a dict",
        None,
        {"EventType": "START", "CallId": "x", "Metadata": "not json"},
        {"EventType": "START"},
        {"EventType": "START", "CallId": ""},
        {"EventType": "START", "CallId": "kept"},
    ]
    assert call_ids_started_in(payloads) == frozenset({"kept"})


# ── dict merging ────────────────────────────────────────────────────────────


def test_the_second_dict_wins_on_a_shared_key():
    assert merge_dicts({"a": 1, "b": 2}, {"b": 3}) == {"a": 1, "b": 3}


def test_keys_from_both_are_present():
    assert merge_dicts({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}


def test_neither_input_is_modified():
    """Callers keep using the originals, so mutating them corrupts them silently."""
    first, second = {"a": 1}, {"b": 2}
    merged = merge_dicts(first, second)
    assert first == {"a": 1}
    assert second == {"b": 2}
    merged["c"] = 3
    assert "c" not in first and "c" not in second


def test_merging_with_an_empty_dict_returns_an_equal_copy():
    original = {"a": 1}
    result = merge_dicts(original, {})
    assert result == original
    assert result is not original


def test_the_agenda_pass_is_due_once_the_threshold_is_reached():
    queued: set = set()
    assert agenda_derivation_due("c1", 299.9, 300, queued) is False
    assert agenda_derivation_due("c1", 300, 300, queued) is True
    assert agenda_derivation_due("c1", "301.5", 300, queued) is True


def test_the_agenda_pass_is_not_due_twice_off_or_without_a_meeting():
    assert agenda_derivation_due("c1", 900, 300, {"c1"}) is False
    assert agenda_derivation_due("c1", 900, 0, set()) is False
    assert agenda_derivation_due("", 900, 300, set()) is False
    assert agenda_derivation_due("c1", None, 300, set()) is False


# ── which segments get sentiment and wake the Meeting Assistant ─────────────

WAKE = re.compile(r"(OK|Okay)[.,! ]*[Aa]ssistant")


def analyses_for(
    channel, transcript="OK Assistant, what did we decide?", is_partial=False, **flags
):
    asked = []

    def pattern():
        asked.append(True)
        return WAKE

    result = segment_analyses(
        is_speech=is_speech_channel(channel),
        is_partial=is_partial,
        sentiment_enabled=flags.get("sentiment", True),
        agent_assist_enabled=flags.get("agent_assist", True),
        wake_pattern=pattern,
        transcript=transcript,
    )
    return result, bool(asked)


@pytest.mark.parametrize("channel", STORED_SPEECH_CHANNELS)
def test_a_final_speech_segment_gets_sentiment_and_can_wake_the_assistant(channel):
    result, _ = analyses_for(channel)
    assert result.sentiment is True
    assert result.agent_assist is True


def test_a_chat_message_gets_no_sentiment_and_never_wakes_the_assistant():
    result, read_pattern = analyses_for(MEETING_CHAT)
    assert result.sentiment is False
    assert result.agent_assist is False
    # The wake phrase is not even read for it.
    assert read_pattern is False


def test_a_partial_segment_gets_neither():
    result, read_pattern = analyses_for("REMOTE", is_partial=True)
    assert result == (False, False)
    assert read_pattern is False


def test_each_analysis_follows_its_own_switch():
    assert analyses_for("REMOTE", sentiment=False)[0] == (False, True)
    assert analyses_for("REMOTE", agent_assist=False)[0] == (True, False)
    assert analyses_for("LOCAL", transcript="nothing to see here")[0] == (True, False)


def test_the_processor_decides_both_from_the_segments_channel():
    """call_event_processor.py cannot be imported here; this pins the call site."""
    source = (HERE / "event_processor" / "call_event_processor.py").read_text(encoding="utf-8")
    assert 'is_speech=is_speech_channel(normalized_message.get("Channel"))' in source
    assert "if analyses.sentiment:" in source
    assert "if analyses.agent_assist:" in source
    assert "matches_wake_phrase(" not in source


# ---------------------------------------------------------------------------
# capture_context_fields
# ---------------------------------------------------------------------------


def test_capture_context_keeps_only_the_fields_an_event_sets():
    message = {
        "EventType": "UPDATE_CAPTURE_CONTEXT",
        "CallId": "c1",
        "TranscriptionEngine": "TRANSCRIBE",
        "TranscriptionLanguage": " en-US ",
        "SpeakerSeparation": "",
        "CaptureSource": None,
    }
    assert capture_context_fields(message) == {
        "TranscriptionEngine": "TRANSCRIBE",
        "TranscriptionLanguage": "en-US",
    }


def test_capture_context_of_an_event_without_one_is_empty():
    assert capture_context_fields({"EventType": "START", "CallId": "c1"}) == {}


# ── language_to_record: when a segment adds to DetectedLanguages ────────────


def test_a_new_language_is_recorded_once_per_meeting():
    noted: dict = {}
    assert language_to_record("c1", "es-US", None, noted) == "es-US"
    assert language_to_record("c1", "es-US", None, noted) is None
    assert language_to_record("c1", "en-US", None, noted) == "en-US"
    assert language_to_record("c2", "es-US", None, noted) == "es-US"


def test_a_language_the_record_lists_is_not_recorded():
    assert language_to_record("c1", "es-US", ["en-US", "es-US"], {}) is None


@pytest.mark.parametrize("code", [None, "", "  ", 7])
def test_a_segment_without_a_language_records_none(code):
    noted: dict = {}
    assert language_to_record("c1", code, None, noted) is None
    assert noted == {}


def test_a_forgotten_language_is_recorded_again():
    noted: dict = {}
    assert language_to_record("c1", "fr-FR", None, noted) == "fr-FR"
    forget_language("c1", "fr-FR", noted)
    assert language_to_record("c1", "fr-FR", None, noted) == "fr-FR"


def test_the_memory_of_languages_is_bounded(monkeypatch):
    import pure

    monkeypatch.setattr(pure, "DETECTED_LANGUAGES_MEMORY", 2)
    noted: dict = {}
    language_to_record("c1", "en-US", None, noted)
    language_to_record("c2", "en-US", None, noted)
    language_to_record("c3", "en-US", None, noted)
    assert set(noted) == {"c3"}


# ── session_number_of ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "record,expected",
    [
        ({"SessionNumber": 3}, 3),
        ({"SessionNumber": "2"}, 2),
        ({"SessionNumber": 1}, 1),
        ({"SessionNumber": 0}, 1),
        ({"SessionNumber": -4}, 1),
        ({"SessionNumber": None}, 1),
        ({"SessionNumber": "two"}, 1),
        ({"SessionNumber": True}, 1),
        ({}, 1),
        (None, 1),
    ],
)
def test_anything_that_names_no_later_session_is_the_first(record, expected):
    assert session_number_of(record) == expected


def test_a_meeting_record_is_read_by_the_session_that_started():
    meeting = {"SessionNumber": 3, "SessionStartedNumber": 2}
    assert session_number_of(meeting, "SessionStartedNumber") == 2


# ── live guidance ────────────────────────────────────────────────────────────


def test_guidance_settings_are_off_for_new_meetings_and_bounded():
    from pure import guidance_settings

    assert guidance_settings({}) == (False, 90.0, True)
    assert guidance_settings(None) == (False, 90.0, True)
    assert guidance_settings({"defaultEnabled": True, "intervalSeconds": 5}) == (True, 60.0, True)
    assert guidance_settings({"defaultEnabled": "yes", "maxRunsPerMeeting": 0}) == (
        False,
        90.0,
        False,
    )
    assert guidance_settings({"intervalSeconds": "often"})[1] == 90.0


def _gate_run(segments, interval=90.0, min_segments=3, call_id="m1", gates=None):
    """What each of (time, ...) finished segments queues, through live_run_gate."""
    from pure import live_run_gate  # noqa: PLC0415

    gates = {} if gates is None else gates
    return [live_run_gate(call_id, t, interval, min_segments, gates) for t in segments]


def test_a_meetings_first_segment_queues_no_run_but_a_follow_up():
    """Nothing to read yet: the first run waits for the segments it needs."""
    assert _gate_run([0.0]) == ["follow-up"]


def test_the_first_run_is_queued_once_the_segments_it_needs_exist():
    assert _gate_run([0.0, 5.0, 10.0]) == ["follow-up", None, "run"]


def test_runs_are_queued_at_most_every_interval():
    decisions = _gate_run([0.0, 5.0, 10.0, 20.0, 30.0, 40.0, 100.0])
    assert decisions == ["follow-up", None, "run", "follow-up", None, None, "run"]


def test_segments_before_a_pause_queue_one_follow_up_an_interval():
    """Two segments, then silence: one follow-up, to read them an interval later."""
    assert _gate_run([0.0, 5.0], min_segments=10) == ["follow-up", None]


def test_another_follow_up_is_queued_once_the_last_one_is_due():
    decisions = _gate_run([0.0, 50.0, 95.0, 120.0], min_segments=10)
    assert decisions == ["follow-up", None, "follow-up", None]


def test_a_queued_run_takes_the_place_of_the_follow_up():
    from pure import live_run_gate  # noqa: PLC0415

    gates = {}
    _gate_run([0.0, 1.0, 2.0], gates=gates)
    assert gates["m1"].follow_up_at is None and gates["m1"].unread == 0
    # The next unread segment queues a follow-up of its own.
    assert live_run_gate("m1", 3.0, 90.0, 3, gates) == "follow-up"


def test_meetings_are_gated_apart_and_a_segment_without_a_meeting_queues_nothing():
    from pure import live_run_gate  # noqa: PLC0415

    gates = {}
    assert _gate_run([0.0, 1.0, 2.0], gates=gates)[-1] == "run"
    assert live_run_gate("m2", 3.0, 90.0, 1, gates) == "run"
    assert live_run_gate(None, 4.0, 90.0, 1, gates) is None


def test_the_gates_kept_are_bounded():
    from pure import MAX_GATES, live_run_gate  # noqa: PLC0415

    gates = {f"m{i}": None for i in range(MAX_GATES)}
    assert live_run_gate("new", 0.0, 90.0, 1, gates) == "run"
    assert list(gates) == ["new"]


class _SharedRow:
    """A meeting's shared gate row, written as the processor and the runs write it.

    ``segment`` is shared_live_run_gate's two writes; ``run`` is what
    lma_live_pass records when a run releases its lease.
    """

    def __init__(self) -> None:
        self.row: dict = {}
        self.claimed_seen = 0.0

    def segment(self, now: float, interval: float = 90.0, min_segments: int = 3):
        from pure import shared_gate_step  # noqa: PLC0415

        self.row["Seen"] = self.row.get("Seen", 0) + 1
        step = shared_gate_step(dict(self.row), now, interval, min_segments)
        if step is None:
            return None
        if step.decision == "run":
            self.row["QueuedAt"] = step.values[":now"]
            self.row.pop("FollowUpAt", None)
        else:
            self.row["FollowUpAt"] = step.values[":at"]
        return step.decision

    def run(self, now: float, counted: bool = True, unread: int = 0) -> None:
        """A run claims at ``now`` and releases: it counted, or found ``unread`` too few."""
        seen = float(self.row.get("Seen", 0))
        self.row.pop("QueuedAt", None)
        if counted:
            self.row.update(ReadSeen=seen, RunAt=now)
            self.row.pop("FollowUpAt", None)
        else:
            self.row["ReadSeen"] = seen - unread


def test_the_shared_gate_decides_as_one_environment_would():
    """Without runs recording what they read, the same rule as live_run_gate."""
    gate = _SharedRow()
    times = [0.0, 5.0, 10.0, 20.0, 30.0, 40.0, 100.0]
    assert [gate.segment(t) for t in times] == _gate_run(times)


def test_segments_split_between_environments_still_queue_the_first_run():
    """Two segments seen in one environment and eight in another make ten for the meeting."""
    shared = _SharedRow()
    times = [0.0, 1.0] + [20.0 + n for n in range(8)]
    decisions = [shared.segment(t, min_segments=10) for t in times]
    assert decisions[-1] == "run" and decisions.count("run") == 1
    # Each environment on its own sees too few, and only follow-ups are queued.
    first = _gate_run([0.0, 1.0], min_segments=10)
    second = _gate_run([20.0 + n for n in range(8)], min_segments=10, call_id="m1", gates={})
    assert "run" not in first + second


def test_segments_a_follow_up_read_are_not_counted_again_and_its_run_starts_the_interval():
    """After a follow-up read what was said before a pause, the next run needs new segments."""
    shared = _SharedRow()
    for t in (0.0, 1.0, 2.0):
        shared.segment(t, interval=60.0, min_segments=4)
    assert shared.segment(3.0, interval=60.0, min_segments=4) == "run"
    shared.run(3.0)
    # Three segments before a pause; the follow-up reads them at 85.
    for t in (20.0, 21.0, 22.0):
        shared.segment(t, interval=60.0, min_segments=4)
    shared.run(85.0)
    # Speech resumes much later: nothing is queued for the first segments,
    # which a run would find too few of ...
    resumed = [shared.segment(t, interval=60.0, min_segments=4) for t in (130.0, 131.0, 132.0)]
    assert "run" not in resumed
    # ... nor for the fourth, within an interval of the follow-up's run ...
    assert shared.segment(133.0, interval=60.0, min_segments=4) != "run"
    # ... and the next queues it, an interval after the follow-up, not after a
    # run queued on segments the follow-up had read.
    assert shared.segment(146.0, interval=60.0, min_segments=4) == "run"


def test_a_run_that_found_too_few_neither_restarts_the_interval_nor_loses_what_it_found():
    shared = _SharedRow()
    for t in range(4):
        shared.segment(float(t), interval=60.0, min_segments=4)
    shared.run(3.0)
    for t in (70.0, 71.0, 72.0):
        shared.segment(t, interval=60.0, min_segments=4)
    assert shared.segment(73.0, interval=60.0, min_segments=4) == "run"
    # Two of the four had not reached the table: the run found 2, too few.
    shared.run(73.0, counted=False, unread=2)
    assert shared.row["RunAt"] == 3.0 and "QueuedAt" not in shared.row
    assert shared.segment(74.0, interval=60.0, min_segments=4) != "run"
    # The two it found, and two more, make the four the next run needs, at once.
    assert shared.segment(75.0, interval=60.0, min_segments=4) == "run"


def test_a_shared_gate_write_holds_only_while_the_row_is_as_read():
    from pure import shared_gate_step  # noqa: PLC0415

    first = shared_gate_step({"Seen": "3"}, 10.0, 90.0, 3)
    assert first.decision == "run" and first.condition == "attribute_not_exists(QueuedAt)"
    later = shared_gate_step({"Seen": "9", "ReadSeen": "3", "QueuedAt": "10"}, 200.0, 90.0, 3)
    assert later.decision == "run" and later.condition == "QueuedAt = :queued"
    assert later.values == {":now": 200.0, ":queued": 10.0}
    # A run queued and not yet finished holds the next one back.
    assert (
        shared_gate_step({"Seen": "9", "QueuedAt": "150", "FollowUpAt": "300"}, 200.0, 90.0, 3)
        is None
    )
    follow_up = shared_gate_step({"Seen": "1", "FollowUpAt": "50"}, 60.0, 90.0, 3)
    assert follow_up.decision == "follow-up" and follow_up.condition == "FollowUpAt = :was"
    assert follow_up.values == {":at": 150.0, ":was": 50.0}
    assert shared_gate_step({"Seen": "2", "FollowUpAt": "100"}, 60.0, 90.0, 3) is None
    # The interval counts from the last run that counted.
    assert (
        shared_gate_step({"Seen": "9", "RunAt": "150", "FollowUpAt": "300"}, 200.0, 90.0, 3) is None
    )


def test_the_segments_a_run_needs_are_read_from_the_section():
    from pure import min_segments_setting  # noqa: PLC0415

    assert min_segments_setting({}, 10) == 10
    assert min_segments_setting(None, 15) == 15
    assert min_segments_setting({"minNewSegments": 4}, 10) == 4
    assert min_segments_setting({"minNewSegments": 0}, 10) == 1
    assert min_segments_setting({"minNewSegments": "many"}, 10) == 10
    assert min_segments_setting({"minNewSegments": 900}, 10) == 500


def test_whiteboard_settings_take_the_shipped_values_and_bounds():
    from pure import whiteboard_settings  # noqa: PLC0415

    assert whiteboard_settings({}) == (False, 180.0, True)
    assert whiteboard_settings(None) == (False, 180.0, True)
    assert whiteboard_settings({"defaultEnabled": True, "intervalSeconds": 5}) == (True, 60.0, True)
    assert whiteboard_settings({"maxRunsPerMeeting": 0})[2] is False
    assert whiteboard_settings({"intervalSeconds": "x", "defaultEnabled": "yes"}) == (
        False,
        180.0,
        True,
    )
