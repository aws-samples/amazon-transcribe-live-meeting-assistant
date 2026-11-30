# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Live guidance on a meeting without a playbook runs the default checks, and says so.

The synthetic kit's ``open_items`` meeting (a launch sync that leaves two actions
without an owner, one without a date, a question nobody answers and three agenda
items it never reaches) is sent at twice real time to a meeting with live
guidance on, no checklist and no playbook, owned by the Cognito test user. Then:

* ``meetingGuidanceStatus``, read as the meeting page reads it, names the default
  checks (``ChecksFrom: default``) before any run, and a run's time once one has
  read the meeting;
* no guidance item is of a type outside the default checks (``clarify`` is not
  one of them), whatever the model reported;
* *model-dependent*: at least one item is about an action without an owner or a
  date, an open question or an agenda item not reached, the gaps the meeting
  leaves. The items are printed, so a reader can judge them.

Runs whenever a Cognito test user is configured. Takes about five minutes and a
few model calls. Self-cleaning: the meeting is removed as the product removes one.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import cognito_test_user
import pytest

KIT = Path(__file__).resolve().parents[1] / "scripts" / "synthetic_meetings"
sys.path.insert(0, str(KIT))

#: The default checks (lma_playbooks/rules.py DEFAULT_GUIDANCE_CHECKS).
DEFAULT_CHECKS = [
    "action_missing_owner",
    "action_missing_due_date",
    "ask_question",
    "uncovered_topic",
    "risk_probe",
    "time_check",
]
#: The gaps open_items leaves, as the checks name them.
GAP_TYPES = {"action_missing_owner", "action_missing_due_date", "ask_question", "uncovered_topic"}
SPEED = 2.0
#: After the last segment: more than a run's interval and its follow-up's.
SETTLE_SECONDS = 200

STATUS = """
query S($callId: ID!) {
  meetingGuidanceStatus(CallId: $callId) {
    CallId Available Enabled ChecksFrom Checks LastRunAt RunCount MinNewSegments IntervalSeconds
  }
}
"""


@pytest.fixture(scope="module")
def observed(client):
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    try:
        import pycognito  # noqa: F401
    except ImportError:
        pytest.skip("pycognito not installed (pip install -r integ-tests/requirements.txt)")
    import kit
    from live_guidance_probe import Deployment, Meeting, _claims, _graphql, _mint_tokens

    deployment = Deployment(client.stack_name, client.region)
    username, password = cognito_test_user.resolve(client.region)
    outputs = deployment.outputs
    pool_id = outputs.get("MCPServerUserPoolId") or outputs["CognitoUserPoolTokenIssuerUrl"].rsplit("/", 1)[-1]
    tokens = _mint_tokens(deployment.session.region_name, pool_id, outputs["CognitoUserPoolClientId"], username, password)
    owner = _claims(tokens["id"]).get("cognito:username") or username

    def status(call_id):
        return _graphql(deployment.graphql_url, tokens["id"], STATUS, {"callId": call_id})["meetingGuidanceStatus"]

    script = kit.find_meeting("open_items")
    timeline = [t for t in kit.build_timeline(script) if t.turn]
    meeting = Meeting(deployment, owner, guided=True)
    result: dict = {"call_id": meeting.call_id}
    try:
        start = kit.start_event(script, meeting.call_id, owner, kit.now_iso(), {"GuidanceEnabled": True})
        start["Labels"] = []
        meeting._put(start)  # pylint: disable=protected-access
        assert meeting.wait_created(), f"no meeting {meeting.call_id}"
        result["status_before"] = status(meeting.call_id)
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
        deadline = time.time() + SETTLE_SECONDS
        while time.time() < deadline:
            time.sleep(15)
            if [g for g in meeting.guidance() if g.get("Type") in GAP_TYPES]:
                break
        result["status_after"] = status(meeting.call_id)
        result["guidance"] = meeting.guidance()
        meeting.end()
    finally:
        meeting.cleanup()
    print({"status": result.get("status_after")})
    for item in result.get("guidance", []):
        print(f"- {item.get('Type')}: {item.get('Title')} -- {item.get('Body')}")
    return result


def test_the_status_names_the_default_checks_before_any_run(observed) -> None:
    before = observed["status_before"]
    assert before["Enabled"] is True and before["ChecksFrom"] == "default", before
    assert before["Checks"][: len(DEFAULT_CHECKS)] == DEFAULT_CHECKS, before
    assert set(before["Checks"]) - set(DEFAULT_CHECKS) <= {"fact_check", "lookup"}, before


def test_the_status_gives_when_a_run_last_read_the_meeting(observed) -> None:
    after = observed["status_after"]
    assert after["RunCount"] >= 1 and after["LastRunAt"], after


def test_no_item_is_of_a_type_outside_the_default_checks(observed) -> None:
    allowed = set(DEFAULT_CHECKS) | {"fact_check", "lookup", "meeting_digest"}
    assert not [g for g in observed["guidance"] if g.get("Type") not in allowed], observed["guidance"]


@pytest.mark.model_dependent
def test_a_meeting_without_a_playbook_gets_a_card_about_a_gap_it_left(observed) -> None:
    gaps = [g for g in observed["guidance"] if g.get("Type") in GAP_TYPES]
    assert gaps, f"no item about an action, a question or a topic: {observed['guidance']}"
