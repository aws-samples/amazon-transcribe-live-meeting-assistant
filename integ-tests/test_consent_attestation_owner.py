# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""In an opt-in meeting, the Stream Audio path relays an attestation only for the meeting's owner.

docs/meeting-consent.md: ``attestMeetingConsent`` is the owner's own statement,
which a backend role may relay for the owner only. A temporary Admin streams
audio, as Stream Audio does, into an opt-in meeting a temporary User owns, with
the consent step confirmed and an attestation method. The transcriber starts
the meeting's consent record but makes no attestation, so the record stays
without one; the Admin's connection captures nothing and is told
``OWNER_ATTESTATION_REQUIRED``, and the owner's meeting is not ended.

Opt-in, as test_meeting_consent.py is (``LMA_TEST_CONSENT=1``): it sets the
deployment's Meeting Consent section to opt-in for its length and puts it back
in teardown, and it calls Amazon Transcribe. The two users and the meeting are
deleted in teardown.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
import role_access_probe as rbac

ENABLED = os.environ.get("LMA_TEST_CONSENT", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_CONSENT=1"),
]


@pytest.fixture(scope="module")
def streamed(stack_name, region):
    import security_access_probe as sap
    from meeting_consent_probe import (
        ConsentSettingsOverride,
        Stack,
        consent_settings,
        read_meeting,
        stream_meeting,
        wait_for,
    )

    deployment = rbac.Deployment.find(stack_name, region)
    stack = Stack.find(stack_name, region)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    owner, admin = rbac.create_role_users(deployment, stamp, (("consentowner", "User"), ("consentadmin", "Admin")))
    override = ConsentSettingsOverride(stack)
    meeting = sap.Meeting(deployment, owner)
    try:
        for user in (owner, admin):
            rbac.sign_in(deployment, user)
        override.save()
        override.apply(mode="opt_in", consentRule="owner_attests")
        # The transcriber reads the section through its cache: wait until it reports it.
        settings = wait_for(
            lambda: (lambda a: a if a and a.get("mode") == "opt_in" else None)(
                consent_settings(stack, admin.tokens)
            ),
            timeout=60,
        )
        assert settings, "the transcriber did not report the opt-in setting"
        meeting.create()
        session = stream_meeting(
            stack, admin.tokens, admin.username, label="admin-on-owners", call_id=meeting.call_id,
            seconds=15.0, linger_seconds=10.0,
            consent={
                "mode": "opt_in", "confirmed": True, "method": "verbal",
                "noticeText": "This meeting is recorded and transcribed.",
                "statement": "Everyone agreed out loud.", "client": "LMA integration test",
            },
        )
        print(session.summary())
        yield {"session": session, "meeting": read_meeting(stack, meeting.call_id) or {}}
    finally:
        override.restore()
        meeting.cleanup()
        rbac.delete_role_users(deployment, [owner, admin])


def test_an_admin_streaming_into_another_users_opt_in_meeting_makes_no_attestation(streamed) -> None:
    consent = streamed["meeting"].get("Consent") or {}
    assert consent, "no consent record was started"
    assert not consent.get("Attestation"), consent.get("Attestation")


def test_the_admins_connection_captures_nothing_and_is_told_why(streamed) -> None:
    session = streamed["session"]
    states = session.consent_states()
    assert states, session.summary()
    assert not any(s.get("captureAllowed") for s in states), states
    assert "OWNER_ATTESTATION_REQUIRED" in session.codes(), session.summary()


def test_the_owners_meeting_is_not_ended(streamed) -> None:
    assert streamed["meeting"].get("Status") != "ENDED", streamed["meeting"].get("Status")
