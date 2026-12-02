# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Meeting Consent › Virtual Participant leaves after an objection, for an
objection recorded in LMA, in a real meeting.

See docs/meeting-consent.md#objections for the behaviour asserted. The unit
tests (lma-virtual-participant-stack/backend/src/meeting-consent.test.ts) cover
every source of objection against a fake consent API; this module covers the
path only a deployed stack has: the consent resolver writing an objection that
a signed-in user records, the Virtual Participant reading it from the meeting's
consent record on its next poll, and the platform handler leaving the meeting
and writing the row's exit.

``test_vp_leaves_after_an_objection_recorded_in_lma``
    With the Meeting Consent section set to mode Notify and
    ``leaveOnObjection`` on for the length of the module, launches a Virtual
    Participant into the live meeting with ``client.vp.create`` and waits for
    it to be admitted (``JOINED``), transcribing (``ACTIVE``) and to have
    started the meeting's consent record. The VP is launched for the Cognito
    test user (``as_user``), so the meeting is that user's. Signed in as that
    user, with a Cognito ID token rather than the IAM credentials the rest of
    the module uses, the test then records an objection for a participant, as
    **Record an objection** on the meeting page does
    (``recordMeetingConsentEvent``). The resolver records a signed-in user's
    entry as source ``ui``; an IAM caller is a backend role, which may record
    only ``chat`` or ``voice`` replies, so it cannot take this path. The record must
    show the objection and the status ``objected``, and the row must end
    ``COMPLETED`` with the end trigger ``consent-objection`` and the detail
    *"Left after <name> objected to recording."* Where the section keeps
    evidence screenshots, the record must also hold the screenshots taken
    after the objection, which the VP stores before it leaves.

    A VP that joined first waits five minutes for another attendee before it
    leaves as alone (``first-attendee-wait.ts``), and the objection is
    recorded within a minute or so of the join, so the ``attendees-left``
    trigger here means the objection was not acted on.

A consent given in advance that is withdrawn during the meeting reaches the VP
through the same read of the record and the same code, so it is covered by the
unit tests only; withdrawing one here would need a second, signed-in attendee
matched to the meeting's participant list.

Opt-in twice over, with ``LMA_TEST_VP_LIVE_MEETING=1`` (the meeting, from the
Secrets Manager secret ``live_meeting.py`` describes) and ``LMA_TEST_CONSENT=1``
(it changes a deployment-wide setting while it runs). It also needs the Cognito
test user (``cognito_test_user.py``: ``LMA_TEST_USERNAME`` and
``LMA_TEST_PASSWORD``, or ``LMA_TEST_USER_SECRET_ID``); once opted in, a
missing test user is a failure, not a skip:

    AWS_PROFILE=default LMA_TEST_VP_LIVE_MEETING=1 LMA_TEST_CONSENT=1 \\
      LMA_TEST_USER_SECRET_ID=<secret> \\
      .venv/bin/python -m pytest integ-tests/test_vp_consent_objection_leave.py --stack-name <stack> -s

It is marked ``external_meeting`` and ``optional_feature`` so that a run
without both flags, the scheduled one included, reports it as skipped rather
than failed. About three minutes; one Virtual Participant and a few seconds of
Amazon Transcribe.

The Meeting Consent section is written through the configuration store with
the caller's IAM credentials and put back in the module's teardown
(``meeting_consent_probe.ConsentSettingsOverride``), and the Virtual
Participant is ended in a ``finally`` whatever the test did. The meeting link
is never printed: failure messages pass through ``LiveMeeting.redact``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any, NoReturn

import cognito_test_user
import failure_kind
import live_meeting
import pytest
from live_meeting import LiveMeeting, StatusTrail, wait_for
from lma_sdk import LMAClient
from lma_sdk.exceptions import LMAError

CONSENT_ENABLED = os.environ.get("LMA_TEST_CONSENT", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.external_meeting,
    pytest.mark.optional_feature,
    pytest.mark.skipif(
        not live_meeting.enabled(),
        reason=f"opt-in: set {live_meeting.ENABLE_VARIABLE}=1 and store the meeting in "
        f"{live_meeting.DEFAULT_SECRET_ID} (or name the secret in {live_meeting.SECRET_VARIABLE})",
    ),
    pytest.mark.skipif(not CONSENT_ENABLED, reason="opt-in: set LMA_TEST_CONSENT=1"),
]

MEETING_NAME = "integ-test VP leaves after an objection recorded in LMA"
OBJECTOR = "Integ Objecting Participant"
LEFT_DETAIL = f"Left after {OBJECTOR} objected to recording."
OBJECTION_NOTE = f"after an objection for {OBJECTOR} was recorded in LMA"

LAUNCH_TIMEOUT_S = 300.0
JOIN_TIMEOUT_S = 420.0
ACTIVE_TIMEOUT_S = 120.0
# The VP starts the meeting's consent once admitted; a few API calls.
CONSENT_START_TIMEOUT_S = 120.0
# The VP reads the record every 10 seconds, waits up to 30 seconds for the
# objection's screenshots, then leaves through the platform's controls.
LEAVE_TIMEOUT_S = 180.0
POLL_S = 5.0

GET_CONSENT = """
query Consent($CallId: ID!) {
  getMeetingConsent(CallId: $CallId) {
    Consent {
      Mode
      Status
      Events { EventId ParticipantName Decision Source }
      Evidence { Note }
    }
  }
}
"""
RECORD_EVENT = """
mutation Event($input: RecordMeetingConsentEventInput!) {
  recordMeetingConsentEvent(input: $input) { CallId }
}
"""


@pytest.fixture(scope="module")
def meeting(region: str | None) -> LiveMeeting:
    try:
        return live_meeting.resolve(region)
    except live_meeting.LiveMeetingUnavailable as err:
        raise failure_kind.RunSetupGap(str(err)) from err


@pytest.fixture(scope="module")
def consent_section(client: LMAClient) -> Iterator[dict]:
    """Meeting Consent in mode Notify with leaveOnObjection on, put back at the end."""
    from meeting_consent_probe import ConsentSettingsOverride, Stack

    override = ConsentSettingsOverride(Stack.find(client.stack_name, client.region))
    override.save()
    try:
        override.apply(mode="notify", leaveOnObjection=True)
        yield override.resolved()
    finally:
        override.restore()


@pytest.fixture(scope="module")
def owner(client: LMAClient) -> dict[str, Any]:
    """The Cognito test user, signed in: the meeting's owner, who records the objection."""
    if not cognito_test_user.available(client.region):
        pytest.fail(
            "LMA_TEST_CONSENT is set but there is no Cognito test user, which records the "
            f"objection as a signed-in user; {cognito_test_user.describe_sources()}"
        )
    from mcp_api_key_probe import _graphql_url
    from mcp_meeting_tools_probe import _claims
    from meeting_consent_probe import Stack, tokens_for_test_user

    stack = Stack.find(client.stack_name, client.region)
    login, tokens = tokens_for_test_user(stack)
    claims = _claims(tokens["id"])
    return {
        "username": claims.get("cognito:username") or login,
        "id_token": tokens["id"],
        "graphql_url": _graphql_url(stack.outputs),
    }


def _record_objection_as(owner: dict[str, Any], call_id: str) -> dict[str, Any]:
    """recordMeetingConsentEvent signed in as the owner, as the meeting page sends it."""
    from mcp_api_key_probe import _graphql

    variables = {
        "input": {
            "CallId": call_id,
            "ParticipantName": OBJECTOR,
            "Decision": "objection",
            "Text": "Recorded by the integration test",
        }
    }
    return _graphql(owner["graphql_url"], owner["id_token"], RECORD_EVENT, variables)


def _consent(client: LMAClient, call_id: str) -> dict[str, Any]:
    data = client.appsync.graphql(GET_CONSENT, {"CallId": call_id}) or {}
    return ((data.get("getMeetingConsent") or {}).get("Consent")) or {}


def _fail(meeting: LiveMeeting, trail: StatusTrail, message: str) -> NoReturn:
    pytest.fail(meeting.redact(f"{message}\nstatuses seen: {trail}"), pytrace=False)


def test_vp_leaves_after_an_objection_recorded_in_lma(
    client: LMAClient, meeting: LiveMeeting, consent_section: dict, owner: dict[str, Any]
) -> None:
    assert consent_section.get("leaveOnObjection") is True, consent_section
    trail = StatusTrail()
    vp_id: str | None = None

    def row() -> dict[str, Any]:
        r = live_meeting.read_vp(client.appsync.graphql, vp_id or "")
        if r:
            trail.note(r)
        return r

    try:
        try:
            launch = client.vp.create(
                meeting_name=MEETING_NAME,
                platform=meeting.platform,
                meeting_id=meeting.meeting_id,
                meeting_password=meeting.password,
                # The launch's user name becomes the meeting's owner (its
                # AgentId), so it is the test user's Cognito username, the name
                # the consent resolver compares a signed-in caller with. The
                # row is the test user's too (as_user); a Zoom join does not
                # sign in to Zoom.
                user_name=owner["username"],
                wait=True,
                timeout_s=LAUNCH_TIMEOUT_S,
                as_user=owner["username"],
                use_zoom_credentials=False if meeting.platform == "ZOOM" else None,
            )
        except LMAError as err:
            _fail(meeting, trail, f"the Virtual Participant did not launch: {type(err).__name__}: {err}")
        vp_id = launch.id

        joined = wait_for(lambda: (r := row()) and live_meeting.join_state(r) and r,
                          timeout=JOIN_TIMEOUT_S, interval=POLL_S)
        if not joined or live_meeting.join_state(joined) != "joined":
            _fail(meeting, trail, "the Virtual Participant did not join the meeting; last: "
                  + live_meeting.describe(joined or {}, meeting))
        active = wait_for(lambda: (r := row()) and r.get("CallId") and trail.reached(("ACTIVE",)) and r,
                          timeout=ACTIVE_TIMEOUT_S, interval=2.0)
        if not active:
            _fail(meeting, trail, "the Virtual Participant joined but did not start transcribing "
                  "(ACTIVE) in a Notify meeting")
        call_id = active["CallId"]

        started = wait_for(lambda: (c := _consent(client, call_id)) and c.get("Mode") == "notify" and c,
                           timeout=CONSENT_START_TIMEOUT_S, interval=POLL_S)
        if not started:
            _fail(meeting, trail, f"meeting {call_id} has no consent record in mode notify "
                  f"{int(CONSENT_START_TIMEOUT_S)}s after the Virtual Participant started transcribing")

        answer = _record_objection_as(owner, call_id)
        recorded = (answer.get("recordMeetingConsentEvent") or {}).get("CallId")
        assert recorded == call_id, f"recordMeetingConsentEvent answered {answer!r}"

        ended = wait_for(lambda: (r := row()) and r.get("status") in live_meeting.TERMINAL_STATUSES and r,
                         timeout=LEAVE_TIMEOUT_S, interval=POLL_S) or row()
        if ended.get("status") not in live_meeting.TERMINAL_STATUSES:
            _fail(meeting, trail, f"the Virtual Participant was still in the meeting {int(LEAVE_TIMEOUT_S)}s "
                  "after an objection was recorded in LMA, with leaveOnObjection on; last: "
                  + live_meeting.describe(ended, meeting))
        assert ended.get("status") == "COMPLETED", live_meeting.describe(ended, meeting)
        assert ended.get("endTrigger") == "consent-objection", live_meeting.describe(ended, meeting)
        assert ended.get("errorMessage") == LEFT_DETAIL, live_meeting.describe(ended, meeting)

        record = _consent(client, call_id)
        assert record.get("Status") == "objected", record.get("Status")
        objections = [e for e in record.get("Events") or []
                      if e.get("Decision") == "objection" and e.get("ParticipantName") == OBJECTOR]
        assert [e.get("Source") for e in objections] == ["ui"], objections
        if consent_section.get("keepEvidenceScreenshots") is True:
            notes = [e.get("Note") or "" for e in record.get("Evidence") or []]
            assert any(OBJECTION_NOTE in note for note in notes), notes
        else:
            print("keepEvidenceScreenshots is off: the VP stores no screenshots for this objection")
    finally:
        if vp_id:
            try:
                if row().get("status") not in live_meeting.TERMINAL_STATUSES:
                    client.vp.end(vp_id, reason="integ-test consent objection leave: cleanup")
            except Exception as err:  # noqa: BLE001 - cleanup must not mask the test's failure
                print(f"cleanup: could not end Virtual Participant {vp_id}: {type(err).__name__}")
