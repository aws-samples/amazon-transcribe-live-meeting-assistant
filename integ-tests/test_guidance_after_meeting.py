# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Live guidance's final pass at a meeting's end reads what the live runs did not.

The synthetic kit's ``wrap_up_gaps`` meeting (an integration kickoff in which every
action has an owner and a date until its last three turns, which agree to schedule a
session with no owner or date, ask "someone" to send documents, and close without two
of the four agenda items) is sent at twice real time to a meeting with live guidance
on, no checklist and no playbook, owned by the Cognito test user, and ended right
after its last segment. At the default cadence the live runs never read those turns.
Then:

* every card the final pass raised carries the ``phase:after-meeting`` ref, which
  the Live panel shows under **After the meeting**, and was stored after the END;
* no card raised after the meeting repeats one raised while it was in progress
  (by dedup key);
* the final pass is counted as a run on the meeting's guidance state;
* *model-dependent*: at least one card raised after the meeting is about an action
  without an owner or a date, or an agenda item not reached: the gaps the last minute
  left. Every card is printed, with its phase, so a reader can judge them.

Runs whenever a Cognito test user is configured. Takes about four minutes and a few
model calls. Self-cleaning: the meeting is removed as the product removes one.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import cognito_test_user
import pytest

KIT = Path(__file__).resolve().parents[1] / "scripts" / "synthetic_meetings"
sys.path.insert(0, str(KIT))

#: The ref a card raised by the final pass carries (live_guidance_analyzer pure.AFTER_MEETING_REF).
AFTER_MEETING_REF = "phase:after-meeting"
#: The gaps wrap_up_gaps leaves in its last minute, as the checks name them.
GAP_TYPES = {"action_missing_owner", "action_missing_due_date", "uncovered_topic", "ask_question"}
SPEED = 2.0
#: After the END: the final pass may wait for a run that holds the meeting (up to
#: two minutes), then makes one model call.
END_SETTLE_SECONDS = 210


def _after_meeting(item: dict) -> bool:
    return AFTER_MEETING_REF in (item.get("Refs") or [])


@pytest.fixture(scope="module")
def observed(client):
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    try:
        import pycognito  # noqa: F401
    except ImportError:
        pytest.skip("pycognito not installed (pip install -r integ-tests/requirements.txt)")
    import kit
    from live_guidance_probe import Deployment, Meeting, _claims, _mint_tokens

    deployment = Deployment(client.stack_name, client.region)
    username, password = cognito_test_user.resolve(client.region)
    outputs = deployment.outputs
    pool_id = outputs.get("MCPServerUserPoolId") or outputs["CognitoUserPoolTokenIssuerUrl"].rsplit("/", 1)[-1]
    tokens = _mint_tokens(deployment.session.region_name, pool_id, outputs["CognitoUserPoolClientId"], username, password)
    owner = _claims(tokens["id"]).get("cognito:username") or username

    script = kit.find_meeting("wrap_up_gaps")
    timeline = [t for t in kit.build_timeline(script) if t.turn]
    meeting = Meeting(deployment, owner, guided=True)
    result: dict = {"call_id": meeting.call_id}
    try:
        start = kit.start_event(script, meeting.call_id, owner, kit.now_iso(), {"GuidanceEnabled": True})
        start["Labels"] = []
        meeting._put(start)  # pylint: disable=protected-access
        assert meeting.wait_created(), f"no meeting {meeting.call_id}"
        began = time.time()
        for number, turn in enumerate(timeline):
            time.sleep(max(0.0, began + turn.end / SPEED - time.time()))
            meeting.send_segments(
                [
                    {
                        "SegmentId": f"t{number}",
                        "Channel": turn.channel,
                        "Speaker": turn.name,
                        "StartTime": turn.start,
                        "EndTime": turn.end,
                        "Transcript": turn.text,
                    }
                ]
            )
        # Long enough for the segments to be stored and a run already under way to finish.
        time.sleep(20)
        result["during"] = meeting.guidance()
        result["runs_before_end"] = int((meeting.state() or {}).get("RunCount") or 0)
        result["ended_at"] = time.time()
        meeting.end()
        deadline = time.time() + END_SETTLE_SECONDS
        while time.time() < deadline:
            time.sleep(15)
            if any(_after_meeting(g) for g in meeting.guidance()):
                # The pass publishes its cards one after another: let it finish.
                time.sleep(15)
                break
        result["guidance"] = meeting.guidance()
        result["runs_after_end"] = int((meeting.state() or {}).get("RunCount") or 0)
    finally:
        meeting.cleanup()
    print({"runs_before_end": result.get("runs_before_end"), "runs_after_end": result.get("runs_after_end")})
    for item in result.get("guidance", []):
        phase = "after" if _after_meeting(item) else "during"
        print(f"- [{phase}] {item.get('Type')}: {item.get('Title')} -- {item.get('Body')}")
    return result


def _created_epoch(item: dict) -> float:
    from datetime import datetime

    return datetime.fromisoformat(str(item.get("CreatedAt"))).timestamp()


def test_cards_raised_after_the_meeting_are_marked_and_follow_its_end(observed) -> None:
    after = [g for g in observed["guidance"] if _after_meeting(g)]
    for item in after:
        assert _created_epoch(item) >= observed["ended_at"] - 5, item
    # Nothing raised while the meeting was in progress carries the mark.
    assert not [g for g in observed["during"] if _after_meeting(g)], observed["during"]


def test_no_card_after_the_meeting_repeats_one_raised_during_it(observed) -> None:
    during = {g.get("DedupKey") for g in observed["during"] if g.get("DedupKey")}
    after = [g for g in observed["guidance"] if _after_meeting(g)]
    assert not [g for g in after if g.get("DedupKey") in during], after
    keys = [g.get("DedupKey") for g in observed["guidance"] if g.get("DedupKey")]
    assert len(keys) == len(set(keys)), keys


def test_the_final_pass_counts_as_a_run(observed) -> None:
    assert observed["runs_after_end"] == observed["runs_before_end"] + 1, observed


@pytest.mark.model_dependent
def test_the_gaps_raised_in_the_last_minute_get_a_card_after_the_meeting(observed) -> None:
    after = [g for g in observed["guidance"] if _after_meeting(g) and g.get("Type") in GAP_TYPES]
    assert after, f"no card after the meeting about its last minute's gaps: {observed['guidance']}"
