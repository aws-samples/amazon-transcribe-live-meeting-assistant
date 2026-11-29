# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""When live guidance runs, on a live stack (docs/live-guidance.md#how-often-it-runs).

One synthetic meeting with live guidance on (live_guidance_probe's recorded
checklist and transcript), owned by a synthetic username, fed through the call
data stream in three bursts, with no END until the observations are made:

1. fewer segments than **New transcript segments a run needs**, then, about 20
   seconds later, enough to make up the number: a run reads them promptly,
   rather than waiting out **Seconds between runs** after a first segment that
   had nothing to read;
2. a few more segments after that run, then silence: a follow-up about one
   interval later reads them, without more speech or the meeting's end.

The stack's own Live guidance settings are read, not changed. Two model calls;
about five minutes with the shipped interval. The meeting is removed by its
CallId afterwards.
"""

from __future__ import annotations

import time

import pytest

#: How long a queued run may take to read the meeting, beyond when it is due.
RUN_SLACK_SECONDS = 75


def _settings(client) -> dict:
    from meeting_consent_probe import ConsentSettingsOverride, Stack  # pylint: disable=import-outside-toplevel

    section = ConsentSettingsOverride(Stack.find(client.stack_name, client.region), section="meeting_assist")
    guidance = dict(section.resolved().get("guidance") or {})
    return {
        "interval": float(guidance.get("intervalSeconds", 90)),
        "needed": int(guidance.get("minNewSegments", 10)),
        "available": int(guidance.get("maxRunsPerMeeting", 120)) > 0,
    }


def _wait(meeting, runs: int, last_end: float, seconds: float) -> dict:
    """The analyzer's state row once it has counted ``runs`` and read to ``last_end``."""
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
    result: dict = {"settings": settings, "call_id": meeting.call_id}
    try:
        meeting.start()
        if not meeting.wait_created():
            raise ProbeError(f"meeting {meeting.call_id} was not created")
        meeting.send_segments(first)
        time.sleep(20)
        meeting.send_segments(second)
        sent = time.monotonic()
        state = _wait(meeting, 1, max(float(s["EndTime"]) for s in second), RUN_SLACK_SECONDS)
        result["first_run"] = {
            "after_seconds": round(time.monotonic() - sent, 1),
            "runs": int(state.get("RunCount") or 0),
            "read_to": float(state.get("LastSegmentEndTime") or 0),
        }
        # After the first run, so the follow-up's interval is counted from it.
        meeting.send_segments(third)
        sent = time.monotonic()
        last_end = max(float(s["EndTime"]) for s in third)
        state = _wait(meeting, 2, last_end, settings["interval"] + RUN_SLACK_SECONDS)
        result["after_pause"] = {
            "after_seconds": round(time.monotonic() - sent, 1),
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
    first = observed["first_run"]
    assert first["runs"] >= 1, f"no run read the first {observed['settings']['needed']} segments: {observed}"
    assert first["after_seconds"] < RUN_SLACK_SECONDS, observed


def test_what_was_said_before_a_pause_is_read_an_interval_later(observed) -> None:
    after = observed["after_pause"]
    assert after["runs"] >= 2 and after["read_to"] >= after["last_end"], (
        f"the segments said before the pause were not read without more speech: {observed}"
    )
    assert observed["status"] != "ENDED", "the meeting ended before the follow-up was observed"
