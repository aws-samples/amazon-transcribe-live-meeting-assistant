# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A playbook that names the next best question gets it, one card at a time.

The synthetic kit's ``solution_review`` meeting (a solution review in which a
point about where the customer's data must be kept is raised and passed over,
and the budget question goes to an engineer who says it is not his to answer)
is started with live guidance on, owned by the Cognito test user, and given the
shipped Customer discovery playbook, which names ``next_best_question``. It is
sent at twice real time. Then:

* ``meetingGuidanceStatus`` names the playbook's checks, ``next_best_question``
  among them;
* at no time is more than one next best question card shown: every card but the
  newest has been withdrawn (expired);
* every next best question card has the card's shape: the question first, with
  whom to ask when the meeting names them, and a confidence; and the card still
  shown has a Copy question button;
* no next best question card is addressed to Marco, the engineer who said the
  budget is not his to answer, about the budget;
* *model-dependent* (marker ``model_dependent``): at least one next best question
  card. The cards are printed, so a reader can judge them.

Runs whenever a Cognito test user is configured. Takes about five minutes and a
few model calls (live guidance, and the playbook's whiteboard updates). Changes
no deployment-wide setting. Self-cleaning: the meeting is removed as the product
removes one, its whiteboards with it.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import cognito_test_user
import pytest

KIT = Path(__file__).resolve().parents[1] / "scripts" / "synthetic_meetings"
sys.path.insert(0, str(KIT))

TYPE = "next_best_question"
PLAYBOOK = "customer-discovery"
SPEED = 2.0
#: After the last segment: more than a run's interval and its follow-up's.
SETTLE_SECONDS = 200

STATUS = """
query S($callId: ID!) {
  meetingGuidanceStatus(CallId: $callId) { CallId Enabled ChecksFrom Checks RunCount }
}
"""
APPLY = """
mutation A($i: ApplyMeetingPlaybookInput!) {
  applyMeetingPlaybook(input: $i) { CallId Playbook { SkillId Guidance { Checks } } }
}
"""


def _expired(item: dict, now: datetime) -> bool:
    raw = item.get("ExpiresAt")
    if not raw:
        return False
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) <= now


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

    def call(document, variables):
        return _graphql(deployment.graphql_url, tokens["id"], document, variables)

    script = kit.find_meeting("solution_review")
    timeline = [t for t in kit.build_timeline(script) if t.turn]
    meeting = Meeting(deployment, owner, guided=True)
    result: dict = {"call_id": meeting.call_id}
    try:
        start = kit.start_event(script, meeting.call_id, owner, kit.now_iso(), {"GuidanceEnabled": True})
        start["Labels"] = []
        meeting._put(start)  # pylint: disable=protected-access
        assert meeting.wait_created(), f"no meeting {meeting.call_id}"
        applied = call(APPLY, {"i": {"CallId": meeting.call_id, "SkillId": PLAYBOOK}})["applyMeetingPlaybook"]
        result["applied_checks"] = ((applied.get("Playbook") or {}).get("Guidance") or {}).get("Checks") or []
        result["status"] = call(STATUS, {"callId": meeting.call_id})["meetingGuidanceStatus"]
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
        time.sleep(SETTLE_SECONDS)
        result["guidance"] = meeting.guidance()
        result["now"] = datetime.now(timezone.utc)
        meeting.end()
    finally:
        meeting.cleanup()
    for item in result.get("guidance", []):
        if item.get("Type") == TYPE:
            print(f"- {item.get('Title')} (expires {item.get('ExpiresAt')}) -- {item.get('Body')}")
    return result


def questions(observed) -> list[dict]:
    return [g for g in observed["guidance"] if g.get("Type") == TYPE]


def test_the_playbook_turns_the_check_on(observed) -> None:
    assert TYPE in observed["applied_checks"], observed["applied_checks"]
    status = observed["status"]
    assert status["Enabled"] is True and status["ChecksFrom"] == "playbook", status
    assert TYPE in status["Checks"], status


def test_at_most_one_question_card_is_shown(observed) -> None:
    shown = [q for q in questions(observed) if not _expired(q, observed["now"])]
    assert len(shown) <= 1, shown


def test_every_question_card_has_its_shape(observed) -> None:
    for card in questions(observed):
        body = card.get("Body") or ""
        assert body.startswith("**Ask"), card
        assert "**Confidence:**" in body, card
        # A withdrawn card is published again without its actions, so only the card
        # still shown carries Copy question.
        if not _expired(card, observed["now"]):
            labels = [a.get("label") or a.get("Label") for a in card.get("Actions") or []]
            assert "Copy question" in labels, card


def test_the_budget_question_is_not_put_to_the_engineer_who_cannot_answer_it(observed) -> None:
    for card in questions(observed):
        first = (card.get("Body") or "").splitlines()[0].lower()
        assert not (first.startswith("**ask marco") and "budget" in first), card


@pytest.mark.model_dependent
def test_the_meeting_gets_a_next_best_question(observed) -> None:
    assert questions(observed), f"no next best question card: {observed['guidance']}"
