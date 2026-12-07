# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""When live guidance runs, on a live stack (docs/live-guidance.md#how-often-it-runs).

One synthetic meeting with live guidance on (live_guidance_probe's recorded
checklist and transcript), owned by a synthetic username, fed through the call
data stream in three bursts, with no END until the observations are made:

1. fewer segments than **New transcript segments a run needs**, then, about 20
   seconds later, enough to make up the number: a run starts before the first
   segment's follow-up could have started (**Seconds between runs** and five
   seconds after it), so the run was started by the count, wherever the
   segments were processed, and not by the follow-up. When it started is the
   state row's ``LastRunAt``, which a run that counts records whether or not
   its model call succeeded; one that counted without reading the segments
   (its model call failed, or its answer was malformed, which moves no read
   marker) is reported as a warning naming that cause, not as a late start,
   and the observations after it count runs from what it left;
2. a few more segments after that run, then silence: a follow-up about one
   interval later reads them, without more speech or the meeting's end;
3. 15 seconds short of an interval after that follow-up, fewer segments than a run needs
   (counted with the three the follow-up read, as many as it needs): no run is
   queued for them, and the meeting's gate row keeps the follow-up's start as
   its last run; once an interval has passed since the follow-up, enough more
   to make up the number are read by a run before an interval has passed since
   speech resumed, which a run queued and skipped then would have held back.

The waits are derived from the stack's own Live guidance settings, which are
read, not changed. Three model calls; about seven minutes with the shipped
interval. The meeting is removed by its CallId afterwards.
"""

from __future__ import annotations

import time
import warnings

import pytest

#: How long a queued run may take to read the meeting, beyond when it is due.
RUN_SLACK_SECONDS = 75
#: How much later than an interval a follow-up runs (call_event_processor's
#: FOLLOW_UP_SLACK_SECONDS).
FOLLOW_UP_SLACK_SECONDS = 5
#: Between the first burst and the one that makes up the number.
BURST_GAP_SECONDS = 20


def _settings(client) -> dict:
    from meeting_consent_probe import ConsentSettingsOverride, Stack  # pylint: disable=import-outside-toplevel

    section = ConsentSettingsOverride(Stack.find(client.stack_name, client.region), section="meeting_assist")
    guidance = dict(section.resolved().get("guidance") or {})
    return {
        "interval": float(guidance.get("intervalSeconds", 90)),
        "needed": int(guidance.get("minNewSegments", 10)),
        "available": int(guidance.get("maxRunsPerMeeting", 120)) > 0,
    }


def _gate(meeting) -> dict:
    """The meeting's live guidance gate row (call_event_processor's shared gate)."""
    from live_guidance_probe import _plain  # pylint: disable=import-outside-toplevel

    rows = [_plain(r) for r in meeting.partition(f"gd#{meeting.call_id}") if r["SK"]["S"] == "gate"]
    return rows[0] if rows else {}


def _sleep_until(wall_clock: float) -> None:
    time.sleep(max(0.0, wall_clock - time.time()))


def _wait(meeting, runs: int, last_end: float, seconds: float) -> dict:
    """The analyzer's state row once it has counted ``runs`` and read to ``last_end``.

    A run adds to RunCount as it finishes, and moves LastSegmentEndTime only
    when its model call succeeded, so with ``last_end`` 0 this returns once
    ``runs`` runs have finished, whatever they read.
    """
    deadline = time.monotonic() + seconds
    state: dict = {}
    while time.monotonic() < deadline:
        state = meeting.state() or {}
        if int(state.get("RunCount") or 0) >= runs and float(state.get("LastSegmentEndTime") or 0) >= last_end:
            return state
        time.sleep(5)
    return state


@pytest.fixture(scope="module")
def observed(client):
    from live_guidance_probe import Deployment, Meeting, ProbeError  # pylint: disable=import-outside-toplevel

    settings = _settings(client)
    if not settings["available"]:
        pytest.skip("live guidance is turned off for this deployment")
    meeting = Meeting(Deployment(client.stack_name, client.region), "integ-cadence@example.com", guided=True)
    meeting.call_id = meeting.call_id.replace("guidance-guided", "guidance-cadence")
    segments = meeting.recorded["segments"]
    needed = settings["needed"]
    if len(segments) < needed + 3:
        pytest.skip(f"the recorded transcript has too few segments for {needed} a run")
    first, second, third = segments[:2], segments[2:needed], segments[needed : needed + 3]
    # After the follow-up: fewer than a run needs, then the rest of the number.
    resumed_count = max(1, needed - 3)
    resumed = segments[needed + 3 : needed + 3 + resumed_count]
    topped_up = segments[needed + 3 + resumed_count : 2 * needed + 3]
    result: dict = {"settings": settings, "call_id": meeting.call_id}
    try:
        meeting.start()
        if not meeting.wait_created():
            raise ProbeError(f"meeting {meeting.call_id} was not created")
        meeting.send_segments(first)
        first_sent = time.time()
        time.sleep(BURST_GAP_SECONDS)
        meeting.send_segments(second)
        sent = time.time()
        # The first segment's follow-up starts no earlier than this (its
        # schedule is made once the segment is processed); a run that started
        # before it was started by the count.
        follow_up_due = first_sent + settings["interval"] + FOLLOW_UP_SLACK_SECONDS
        # The first run to finish, whatever it read: a run whose model call
        # failed counts, and records when it started, without moving the marker.
        # It may finish after the follow-up was due, as long as it started
        # before: the assertion is on its start, which a follow-up's would not be.
        state = _wait(meeting, 1, 0.0, follow_up_due + RUN_SLACK_SECONDS - time.time())
        run_at = state.get("LastRunAt")
        second_end = max(float(s["EndTime"]) for s in second)
        result["first_run"] = {
            "after_seconds": round(time.time() - sent, 1),
            "before_follow_up_seconds": round(follow_up_due - sent, 1),
            # When the run that counted claimed the meeting, from the second burst.
            "started_seconds": round(float(run_at) - sent, 1) if run_at is not None else None,
            "runs": int(state.get("RunCount") or 0),
            "read_to": float(state.get("LastSegmentEndTime") or 0),
            "second_end": second_end,
            # Whether that run read the segments; False when its model call failed.
            "read": float(state.get("LastSegmentEndTime") or 0) >= second_end,
        }
        if result["first_run"]["runs"] < 1:
            # Wait out the follow-up, so the next burst finds the interval
            # counted from a run as the second observation expects.
            _wait(meeting, 1, 0.0, RUN_SLACK_SECONDS)
        # After the first run, so the follow-up's interval is counted from it.
        meeting.send_segments(third)
        sent = time.time()
        last_end = max(float(s["EndTime"]) for s in third)
        state = _wait(meeting, 2, last_end, settings["interval"] + RUN_SLACK_SECONDS)
        result["after_pause"] = {
            "after_seconds": round(time.time() - sent, 1),
            "runs": int(state.get("RunCount") or 0),
            "read_to": float(state.get("LastSegmentEndTime") or 0),
            "last_end": last_end,
        }
        follow_up_at = float(state.get("LastRunAt") or time.time())
        if len(topped_up) == needed - resumed_count and needed > 1:
            # Late in the interval, so that a run queued and skipped now would
            # hold the next one back well past when the count is made up.
            _sleep_until(follow_up_at + settings["interval"] - 15)
            meeting.send_segments(resumed)
            resumed_at = time.time()
            time.sleep(15)
            gate = _gate(meeting)
            result["resumed"] = {
                "segments": len(resumed),
                "queued": "QueuedAt" in gate,
                # What the gate counts as unread: the resumed segments only, not
                # the ones the follow-up read.
                "unread": float(gate.get("Seen") or 0) - float(gate.get("ReadSeen") or 0),
                "gate_run_at": float(gate["RunAt"]) if "RunAt" in gate else None,
                "follow_up_at": follow_up_at,
                "runs": int((meeting.state() or {}).get("RunCount") or 0),
                # The runs counted by the follow-up's end, which no run since adds to.
                "runs_before": int(state.get("RunCount") or 0),
            }
            _sleep_until(follow_up_at + settings["interval"] + FOLLOW_UP_SLACK_SECONDS)
            meeting.send_segments(topped_up)
            sent = time.time()
            last_end = max(float(s["EndTime"]) for s in topped_up)
            # A run queued, and skipped, when speech resumed would hold the next
            # until an interval after it.
            state = _wait(
                meeting, result["resumed"]["runs_before"] + 1, last_end, resumed_at + settings["interval"] - time.time()
            )
            result["topped_up"] = {
                "after_seconds": round(time.time() - sent, 1),
                "runs": int(state.get("RunCount") or 0),
                "read_to": float(state.get("LastSegmentEndTime") or 0),
                "last_end": last_end,
            }
        result["status"] = (meeting.meeting() or {}).get("Status")
    finally:
        try:
            meeting.end()
        except Exception:  # noqa: BLE001 - the rows are removed below either way
            pass
        time.sleep(5)
        meeting.cleanup()
    print(result)
    return result


def test_the_first_run_starts_once_enough_has_been_said(observed) -> None:
    """A run started by the count, before the first segment's follow-up could have.

    What is asserted is when the run started, not that its model call
    succeeded: a run that counted without reading the segments is a warning.
    """
    first = observed["first_run"]
    assert first["runs"] >= 1, (
        f"no run finished within {RUN_SLACK_SECONDS} s of the first segment's follow-up being due "
        f"({first['before_follow_up_seconds']} s after the {observed['settings']['needed']}th "
        f"segment was sent): {observed}"
    )
    assert first["started_seconds"] is not None, observed
    assert first["started_seconds"] < first["before_follow_up_seconds"], (
        f"the first run started when the first segment's follow-up could have: {observed}"
    )
    if not first["read"]:
        warnings.warn(
            f"the first run of {observed['call_id']} started on time but did not read all the "
            f"segments (read_to {first['read_to']}, last segment ending at {first['second_end']}); "
            "a run moves no read marker when its model call fails or its answer is malformed, and "
            "the live guidance analyzer's log for the CallId says which",
            stacklevel=1,
        )


def test_what_was_said_before_a_pause_is_read_an_interval_later(observed) -> None:
    after = observed["after_pause"]
    assert after["runs"] >= 2 and after["read_to"] >= after["last_end"], (
        f"the segments said before the pause were not read without more speech: {observed}"
    )
    assert observed["status"] != "ENDED", "the meeting ended before the follow-up was observed"


def test_a_run_skipped_for_segments_a_follow_up_read_does_not_hold_the_next_back(observed) -> None:
    """The interval counts from the follow-up's run, and the segments it read are not counted again."""
    if "resumed" not in observed:
        pytest.skip("the recorded transcript has too few segments for this stack's settings")
    resumed, topped_up = observed["resumed"], observed["topped_up"]
    # Counted from the runs by the follow-up's end: a first run whose model call
    # failed counts too, so the follow-up is not always the second.
    assert not resumed["queued"] and resumed["runs"] == resumed["runs_before"], (
        f"a run was queued for segments the follow-up had read: {observed}"
    )
    assert resumed["gate_run_at"] == pytest.approx(resumed["follow_up_at"]), observed
    assert resumed["unread"] == resumed["segments"], (
        f"the gate counts segments the follow-up read as unread: {observed}"
    )
    assert topped_up["runs"] > resumed["runs_before"] and topped_up["read_to"] >= topped_up["last_end"], (
        f"no run read the segments said since the follow-up within an interval of speech resuming: {observed}"
    )
