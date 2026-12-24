# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A live streamed meeting in the web UI: live transcript and streamed chat answers.

A two-channel conversation synthesized with Amazon Polly is streamed in real
time to the WebSocket transcriber while the meeting's page is open in headless
Chromium as its owner (live_meeting_ui_probe.py). Checked:

* the lines spoken after the page loaded appear in it while the meeting is
  live, within seconds of being spoken;
* the page takes its live updates from the realtime WebSocket API
  (``RealtimeUrl``): it holds a connection there, subscribed to the meeting's
  transcript, which receives frames; and it sends nothing to an AppSync host;
* a question to the meeting assistant, typed into the page, is answered with
  tokens streamed into the page (the answer grows several times before it is
  complete).

With ``LMA_REALTIME_MODE=poll`` the page polls ``changesSince`` instead: the
final lines still appear while the meeting is live (partial lines and token
streaming are not part of that mode), the page opens no realtime WebSocket and
the answer still arrives whole.

Opt-in, with ``LMA_TEST_LIVE_MEETING_UI=1``: about a minute of Amazon Transcribe
and Polly, and one meeting assistant answer. Needs Playwright with Chromium
(requirements-video.txt) and the Cognito test user.
"""

from __future__ import annotations

import os

import cognito_test_user
import pytest
import ui_browser

pytestmark = pytest.mark.skipif(
    os.environ.get("LMA_TEST_LIVE_MEETING_UI") != "1",
    reason="opt-in: set LMA_TEST_LIVE_MEETING_UI=1 (a streamed meeting of about a minute and one assistant answer)",
)
pytest.importorskip("playwright")
pytest.importorskip("pycognito")
pytest.importorskip("websockets")

#: How long after a line was spoken it may take to show in the page.
LIVE_LAG_S = {"websocket": 15, "poll": 25}
#: Distinct, growing samples of the answer a streamed answer shows at least.
STREAMED_STEPS = 1


@pytest.fixture(scope="module")
def observed(client):
    if not cognito_test_user.available(client.region):
        pytest.fail(f"no Cognito test user configured — {cognito_test_user.describe_sources()}")
    from live_meeting_ui_probe import run_probe  # pylint: disable=import-outside-toplevel

    return run_probe(client.stack_name, client.region)


def _mode(observed) -> str:
    return "poll" if observed["realtime_mode"] == "poll" else "websocket"


def test_the_meeting_streamed_without_error(observed) -> None:
    assert not observed["stream_error"], observed["stream_error"]


def test_lines_spoken_after_the_page_loaded_appear_while_the_meeting_is_live(observed) -> None:
    loaded = observed["page_loaded_at"]
    after = {w: t for w, t in observed["words_shown"].items() if t["spoken_end"] and t["spoken_end"] > loaded}
    assert len(after) >= 3, f"too few lines were spoken after the page loaded to tell: {observed['words_shown']}"
    missing = sorted(w for w, t in after.items() if not t["shown"])
    assert not missing, f"lines spoken while the page was open never appeared: {missing} ({observed['words_shown']})"
    lag = LIVE_LAG_S[_mode(observed)]
    late = {w: round(t["shown"] - t["spoken_end"], 1) for w, t in after.items() if t["shown"] - t["spoken_end"] > lag}
    assert not late, f"lines appeared more than {lag} s after they were spoken: {late}"


def test_the_page_sends_nothing_to_appsync(observed) -> None:
    assert observed["appsync_requests"] == [], observed["appsync_requests"]


# One of this pair always skips: a run is in one realtime mode (LMA_REALTIME_MODE),
# and the other mode's case says so. That skip is a deliberate exclusion, not an
# environment gap, so --no-skips leaves it a skip (conftest._is_deselected_by_marker).
@pytest.mark.optional_feature
def test_live_updates_arrive_over_the_realtime_websocket_api(observed) -> None:
    if _mode(observed) == "poll":
        pytest.skip("poll mode: the page holds no realtime WebSocket (checked by the next test)")
    assert observed["realtime_url"], "the stack has no RealtimeUrl output"
    assert observed["realtime_sockets"] >= 1, f"the page opened no connection to {observed['realtime_url']}: {observed['sockets']}"
    assert "onAddTranscriptSegment" in observed["subscribed"], observed["subscribed"]
    assert observed["realtime_frames"] > len(observed["words_shown"]), observed["sockets"]


# One of this pair always skips: a run is in one realtime mode (LMA_REALTIME_MODE),
# and the other mode's case says so. That skip is a deliberate exclusion, not an
# environment gap, so --no-skips leaves it a skip (conftest._is_deselected_by_marker).
@pytest.mark.optional_feature
def test_in_poll_mode_the_page_reads_changes_instead_of_holding_a_websocket(observed) -> None:
    if _mode(observed) != "poll":
        pytest.skip(f"set {ui_browser.REALTIME_MODE_ENV}=poll to run the page in poll mode")
    assert observed["realtime_sockets"] == 0, observed["sockets"]
    assert observed["changes_since_requests"] >= 5, observed["operations"]


def test_the_meeting_assistant_answers_in_the_page(observed) -> None:
    answer = observed["answer"]
    assert answer["complete"], f"no complete answer: {answer}"
    assert "pineapple" in answer["final"].lower(), answer["final"]


def test_the_answer_is_streamed_into_the_page_token_by_token(observed) -> None:
    if _mode(observed) == "poll":
        pytest.skip("poll mode does not stream an answer's tokens; the whole answer arrives (checked above)")
    answer = observed["answer"]
    # Measured on a two-sentence answer at a 150 ms sample: it grew twice on one
    # stack and once on another. What shows streaming is a first sample that is
    # part of the answer, not all of it, and at least one growth after it.
    assert answer["growing"] >= STREAMED_STEPS, f"the answer did not grow in the page as it streamed: {answer}"
    assert 0 < len(answer["first_sample"]) < len(answer["final"]), answer
