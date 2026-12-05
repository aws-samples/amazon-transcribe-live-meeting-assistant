# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""On Zoom, the consent record lists the attendees by the names Zoom shows.

See docs/meeting-consent.md#who-is-present ("The Zoom participants pane" and
"The Zoom Meeting SDK's attendee list") for the behaviour asserted. The unit
tests (lma-virtual-participant-stack/backend/src/zoom-participants-pane.test.ts)
read a fixture DOM shaped as the Zoom web client's participants pane is
assumed to be, and fake the page actions. Only a real Zoom meeting shows
whether the pane's markup, its toolbar button and the SDK's attendee list are
what the Virtual Participant reads, so this test is the live check of them.

``test_the_consent_record_lists_zoom_attendees_by_name``
    With the Meeting Consent section set to mode Opt-in and the
    each-participant rule for the length of the module, launches a Virtual
    Participant into a Zoom meeting that the attendees named in
    ``LMA_TEST_ZOOM_ROSTER_NAMES`` have already joined, and waits for the
    meeting's consent record to list every one of those names among its
    ``Participants``, with no *Unidentified participant* seat. The attendees
    do not need to speak or type: before this change the list held only names
    seen speaking or in the chat, so a silent attendee was an unidentified
    seat. The VP reads the list at most once a minute, so the wait allows a
    few readings.

    It exercises whichever Zoom join the deployment uses (the browser join, or
    the Meeting SDK join where it is configured); the VP's log says which, and
    has the reader's lines (``[zoom-participants] participants pane read: ...``
    on the browser join, counts only).

Opt-in with ``LMA_TEST_ZOOM_ROSTER=1``, which also allows the test to change
the deployment-wide Meeting Consent section while it runs. Once opted in,
nothing skips:

- ``LMA_TEST_ZOOM_ROSTER_NAMES``: the display names, comma-separated, of the
  attendees other than the VP that are in the meeting (at least two people or
  Virtual Participants, so the list has something to tell apart from the
  count), exactly as Zoom shows them without role badges such as "(Host)".
- The meeting: the Secrets Manager secret ``live_meeting.py`` describes
  (``lma/integ-tests/live-meeting``, or the secret named in
  ``LMA_TEST_LIVE_MEETING_SECRET_ID``), whose ``platform`` must be ``ZOOM``.

::

    AWS_PROFILE=default LMA_TEST_ZOOM_ROSTER=1 \\
      LMA_TEST_ZOOM_ROSTER_NAMES="Alex Tester,Sam Tester" \\
      LMA_TEST_LIVE_MEETING_SECRET_ID=<zoom meeting secret> \\
      .venv/bin/python -m pytest integ-tests/test_vp_zoom_participant_list.py --stack-name <stack> -s

About five minutes; one Virtual Participant. Nothing is transcribed: in Opt-in
capture is withheld until everybody has consented, and nobody does. The
Meeting Consent section is put back in the module's teardown
(``meeting_consent_probe.ConsentSettingsOverride``), and the Virtual
Participant is ended in a ``finally``. The meeting link is never printed:
failure messages pass through ``LiveMeeting.redact``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any, NoReturn

import failure_kind
import live_meeting
import pytest
from live_meeting import LiveMeeting, StatusTrail, wait_for
from lma_sdk import LMAClient
from lma_sdk.exceptions import LMAError

ENABLE_VARIABLE = "LMA_TEST_ZOOM_ROSTER"
NAMES_VARIABLE = "LMA_TEST_ZOOM_ROSTER_NAMES"
ENABLED = os.environ.get(ENABLE_VARIABLE, "").strip().lower() not in ("", "0", "false", "no")

pytestmark = [
    pytest.mark.external_meeting,
    pytest.mark.optional_feature,
    pytest.mark.skipif(
        not ENABLED,
        reason=f"opt-in: set {ENABLE_VARIABLE}=1 and {NAMES_VARIABLE}, with a Zoom meeting in "
        f"{live_meeting.DEFAULT_SECRET_ID} (or the secret named in {live_meeting.SECRET_VARIABLE})",
    ),
]

MEETING_NAME = "integ-test Zoom participant list"
UNIDENTIFIED = "Unidentified participant"

LAUNCH_TIMEOUT_S = 300.0
JOIN_TIMEOUT_S = 420.0
# The consent record exists a few API calls after admission.
CONSENT_START_TIMEOUT_S = 120.0
# The participants pane is read at most once a minute and the list synced
# within seconds of a reading: three readings' worth.
ROSTER_TIMEOUT_S = 200.0
POLL_S = 5.0

GET_CONSENT = """
query Consent($CallId: ID!) {
  getMeetingConsent(CallId: $CallId) {
    Consent { Mode Status Participants }
  }
}
"""


def expected_names(env: dict[str, str] | None = None) -> list[str]:
    """The attendees' display names from ``LMA_TEST_ZOOM_ROSTER_NAMES``."""
    raw = (env if env is not None else os.environ).get(NAMES_VARIABLE, "")
    return [name.strip() for name in raw.split(",") if name.strip()]


def roster_problem(participants: list[str] | None, expected: list[str]) -> str | None:
    """Why ``participants`` is not the expected list, or None when it is."""
    listed = [p for p in (participants or []) if isinstance(p, str)]
    folded = {" ".join(p.split()).casefold() for p in listed}
    missing = [n for n in expected if " ".join(n.split()).casefold() not in folded]
    unidentified = [p for p in listed if p.startswith(UNIDENTIFIED)]
    if not missing and not unidentified:
        return None
    parts = []
    if missing:
        parts.append(f"missing {missing}")
    if unidentified:
        parts.append(f"{len(unidentified)} unidentified seat(s)")
    return f"{'; '.join(parts)} (listed: {listed})"


@pytest.fixture(scope="module")
def names() -> list[str]:
    found = expected_names()
    if not found:
        raise failure_kind.RunSetupGap(
            f"{ENABLE_VARIABLE} is set but {NAMES_VARIABLE} names no attendees; set it to the "
            "comma-separated display names of the attendees in the Zoom meeting"
        )
    return found


@pytest.fixture(scope="module")
def meeting(region: str | None) -> LiveMeeting:
    try:
        found = live_meeting.resolve(region)
    except live_meeting.LiveMeetingUnavailable as err:
        raise failure_kind.RunSetupGap(str(err)) from err
    if found.platform != "ZOOM":
        raise failure_kind.RunSetupGap(
            f"secret {live_meeting.secret_id()!r} names a {found.platform} meeting; this test needs "
            f"a Zoom one (set {live_meeting.SECRET_VARIABLE} to a secret with platform ZOOM)"
        )
    return found


@pytest.fixture(scope="module")
def consent_section(client: LMAClient) -> Iterator[dict]:
    """Meeting Consent in mode Opt-in with the each-participant rule; put back at the end."""
    from meeting_consent_probe import ConsentSettingsOverride, Stack

    override = ConsentSettingsOverride(Stack.find(client.stack_name, client.region))
    override.save()
    try:
        override.apply(mode="opt_in", consentRule="each_participant")
        yield override.resolved()
    finally:
        override.restore()


def _consent(client: LMAClient, call_id: str) -> dict[str, Any]:
    data = client.appsync.graphql(GET_CONSENT, {"CallId": call_id}) or {}
    return ((data.get("getMeetingConsent") or {}).get("Consent")) or {}


def _fail(meeting: LiveMeeting, trail: StatusTrail, message: str) -> NoReturn:
    pytest.fail(meeting.redact(f"{message}\nstatuses seen: {trail}"), pytrace=False)


def test_the_consent_record_lists_zoom_attendees_by_name(
    client: LMAClient, meeting: LiveMeeting, consent_section: dict, names: list[str]
) -> None:
    assert consent_section.get("mode") == "opt_in", consent_section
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
                platform="ZOOM",
                meeting_id=meeting.meeting_id,
                meeting_password=meeting.password,
                user_name="LMA Integ Test",
                wait=True,
                timeout_s=LAUNCH_TIMEOUT_S,
            )
        except LMAError as err:
            _fail(
                meeting,
                trail,
                f"the Virtual Participant did not launch: {type(err).__name__}: {err}",
            )
        vp_id = launch.id

        # In Opt-in the VP is JOINED, not ACTIVE, until consent is given; the
        # CallId is on the row from its start.
        joined = wait_for(
            lambda: (r := row()) and live_meeting.join_state(r) and r,
            timeout=JOIN_TIMEOUT_S,
            interval=POLL_S,
        )
        if not joined or live_meeting.join_state(joined) != "joined" or not joined.get("CallId"):
            _fail(
                meeting,
                trail,
                "the Virtual Participant did not join the meeting; last: "
                + live_meeting.describe(joined or {}, meeting),
            )
        call_id = joined["CallId"]

        started = wait_for(
            lambda: (c := _consent(client, call_id)) and c.get("Mode") == "opt_in" and c,
            timeout=CONSENT_START_TIMEOUT_S,
            interval=POLL_S,
        )
        if not started:
            _fail(
                meeting,
                trail,
                f"meeting {call_id} has no consent record in mode opt_in "
                f"{int(CONSENT_START_TIMEOUT_S)}s after the Virtual Participant joined",
            )

        listed = wait_for(
            lambda: (
                (c := _consent(client, call_id))
                and roster_problem(c.get("Participants"), names) is None
                and c
            ),
            timeout=ROSTER_TIMEOUT_S,
            interval=POLL_S,
        )
        if not listed:
            last = _consent(client, call_id)
            _fail(
                meeting,
                trail,
                f"the consent record of meeting {call_id} did not list the Zoom attendees by name "
                f"{int(ROSTER_TIMEOUT_S)}s after consent started: "
                f"{roster_problem(last.get('Participants'), names)}. The Virtual Participant "
                f"{vp_id}'s log has the [zoom-participants] lines, which say whether the pane "
                "was read and in what shape.",
            )
        print(
            f"consent record lists {len(listed.get('Participants') or [])} participant(s) by name"
        )
    finally:
        if vp_id:
            try:
                client.vp.end(vp_id, reason="integ-test Zoom participant list cleanup")
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the test's failure
                print(f"cleanup: could not end Virtual Participant {vp_id}: {type(exc).__name__}")
