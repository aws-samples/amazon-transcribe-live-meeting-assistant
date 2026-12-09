# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A consent said aloud in a real Google Meet starts an Opt-in meeting.

See docs/meeting-consent.md#spoken-replies for the behaviour asserted. The
unit tests (lma-virtual-participant-stack/backend/src/consent-listener.test.ts
and meeting-consent.test.ts) drive the Virtual Participant's listening session
with fake engines. This module covers what only a real meeting shows: the
meeting audio reaching the speech engine while consent is awaited, the engine
finalising a reply soon enough to be acted on, and transcription starting once
consent is granted, on the same engine.

``test_a_spoken_consent_starts_an_opt_in_meeting``
    With the Meeting Consent section set to mode Opt-in, the each-participant
    rule and Read spoken replies on, for the length of the module, a scripted
    guest (``scripts/meeting_guest``) joins a Google Meet and, after a lead-in
    long enough for a Virtual Participant to join too, says *"LMA, I consent."*
    every 20 seconds. A Virtual Participant is then sent to the meeting. The
    meeting's consent record must show a consent with source ``voice`` and the
    status ``granted`` no later than ``CONSENT_AFTER_SPEECH_S`` after the
    guest's speech began at the latest, and the meeting's transcript must then
    get a final speech segment, from the guest's later replies, within
    ``TRANSCRIPT_AFTER_GRANT_S``. Both waits print how long they took.

With ``LMA_TEST_SPOKEN_OBJECTION=1`` as well, the guest's
``OBJECTION_AT``-th reply is *"LMA, I object."* instead, said while the meeting
is captured, and it says nothing after it. The meeting's consent record must
then show a voice objection from the guest, linked to a transcript row
(``SpeakerLink``), and the row it is linked to must be named after the same
participant: a reply heard while the meeting is captured is attributed exactly
as its transcript row is (docs/meeting-consent.md#spoken-replies).
With one scripted voice this checks the wiring end to end, not the naming of
two people's merged voices, which only the unit tests replay
(lma-virtual-participant-stack/backend/src/spoken-reply-attribution.test.ts).
It runs on Google Meet only; the other joins, including the Zoom Meeting SDK's
report of the VP shown speaking, are covered by those unit tests alone.

The engine is whichever one the deployment's Transcription Engine section
requests for Virtual Participant meetings; the test prints it and does not
change it. The Virtual Participant can still listen on Amazon Transcribe (when
its Amazon Transcribe options rule the MicroVM engine out, or no MicroVM
session opens); its log line *"[consent] listening for spoken replies
(...)"* names the engine it used. To check the ASR MicroVM engine, select it for the Virtual
Participant on the Configuration page before the run and put it back after.
The Virtual Participant's log then has the listening session's numbers (audio
sent, final results and the level sent; never the text), which say whether a
slow or missing consent came from the audio or from the engine.

Opt-in three times over: ``LMA_TEST_MEET_URL`` (a Google Meet that admits
anonymous guests, as for test_meet_end_to_end.py), ``LMA_TEST_CONSENT=1`` (it
changes a deployment-wide setting while it runs) and
``LMA_TEST_SPOKEN_CONSENT=1``:

    AWS_PROFILE=default LMA_TEST_MEET_URL=<link> LMA_TEST_CONSENT=1 \\
      LMA_TEST_SPOKEN_CONSENT=1 \\
      .venv/bin/python -m pytest integ-tests/test_vp_spoken_consent.py --stack-name <stack> -s

The test prints the signals that heard the spoken consent (``listening``,
``captions``). With ``LMA_TEST_CAPTION_CONSENT=1`` as well, it also requires the
meeting's captions to have heard it, with an image of the caption line stored
against the event, and prints that image's check verdict (see
docs/meeting-consent.md#replies-read-from-the-meetings-captions).

About 15 minutes; one guest task, one Virtual Participant, and a few minutes of
the speech engine and Amazon Polly. The Meeting Consent section is put back in
the module's teardown (``meeting_consent_probe.ConsentSettingsOverride``), and
the guest and the Virtual Participant are stopped in a ``finally``.
"""

from __future__ import annotations

import importlib.util
import io
import os
import re
import sys
import time
import wave
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import boto3
import live_meeting
import pytest
from lma_sdk import LMAClient

ROOT = Path(__file__).resolve().parents[1]

MEET_URL = os.environ.get("LMA_TEST_MEET_URL", "").strip()
CONSENT_ENABLED = os.environ.get("LMA_TEST_CONSENT", "") not in ("", "0", "false")
SPOKEN_ENABLED = os.environ.get("LMA_TEST_SPOKEN_CONSENT", "") not in ("", "0", "false")
# Also require the meeting's captions to have heard the reply, with an image of
# the caption line stored (Meeting Consent > Read spoken replies from the
# meeting's captions, on by default).
CAPTIONS_REQUIRED = os.environ.get("LMA_TEST_CAPTION_CONSENT", "") not in ("", "0", "false")
# Also object aloud while the meeting is captured, and check the objection is
# attributed as its transcript row is.
OBJECTION_REQUIRED = os.environ.get("LMA_TEST_SPOKEN_OBJECTION", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.external_meeting,
    pytest.mark.optional_feature,
    pytest.mark.skipif(not MEET_URL, reason="opt-in: set LMA_TEST_MEET_URL to a Google Meet link"),
    pytest.mark.skipif(not CONSENT_ENABLED, reason="opt-in: set LMA_TEST_CONSENT=1"),
    pytest.mark.skipif(not SPOKEN_ENABLED, reason="opt-in: set LMA_TEST_SPOKEN_CONSENT=1"),
]

GUEST_NAME = "Integ Spoken Consent Guest"
# Silence before the guest speaks: its own join, then the VP's launch and join.
GUEST_LEAD_IN_S = 540.0
REPLY = "LMA, I consent."
REPLY_EVERY_S = 20.0
REPLIES = 30
OBJECTION = "LMA, I object."
# The reply said as an objection with LMA_TEST_SPOKEN_OBJECTION: late enough
# for consent to be granted and transcription to have started by then (each
# can take up to its two-minute wait).
OBJECTION_AT = 20
OBJECTION_AFTER_SPEECH_S = OBJECTION_AT * REPLY_EVERY_S + 120.0
# From the latest moment the guest's speech can have begun to the consent on
# the record: a few replies, each of which the engine should finalise within
# seconds of its end.
CONSENT_AFTER_SPEECH_S = 120.0
TRANSCRIPT_AFTER_GRANT_S = 120.0
VP_JOIN_TIMEOUT_S = 420.0
POLL_S = 5.0

GET_CONSENT = """
query Consent($CallId: ID!) {
  getMeetingConsent(CallId: $CallId) {
    Consent {
      Mode Status Events {
        EventId ParticipantName Decision Source Signals SpeakerLink { SegmentId Speaker }
      }
      Evidence { EventId S3Key Verification { Verdict } }
    }
  }
}
"""
GET_ASR_CONFIG = """
query { getAsrConfig(AsrConfigId: "CustomAsrConfig") { virtualParticipantEngineMicrovm } }
"""


def _load_meeting_guest():
    spec = importlib.util.spec_from_file_location(
        "meeting_guest", ROOT / "scripts" / "meeting_guest" / "meeting_guest.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["meeting_guest"] = module
    spec.loader.exec_module(module)
    return module


def _replies_wav(polly: Any, rate: int = 16000, object_at: int | None = None) -> bytes:
    """Lead-in silence, then the reply every REPLY_EVERY_S seconds, as a mono WAV.

    With ``object_at``, that reply is the objection and nothing is said after it.
    """

    def say(text: str) -> bytes:
        return polly.synthesize_speech(
            Text=text, VoiceId="Matthew", Engine="neural", OutputFormat="pcm", SampleRate=str(rate)
        )["AudioStream"].read()

    spoken = say(REPLY)
    slot = int(rate * REPLY_EVERY_S) * 2
    pcm = bytearray(b"\x00\x00" * int(rate * GUEST_LEAD_IN_S))
    for index in range(REPLIES):
        if object_at is not None and index == object_at:
            objection = say(OBJECTION)
            pcm += objection + b"\x00" * max(0, slot - len(objection))
            break
        pcm += spoken + b"\x00" * max(0, slot - len(spoken))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(pcm))
    return out.getvalue()


@pytest.fixture(scope="module")
def consent_section(client: LMAClient) -> Iterator[dict]:
    """Meeting Consent in mode Opt-in, each participant, spoken replies read; put back at the end."""
    from meeting_consent_probe import ConsentSettingsOverride, Stack

    override = ConsentSettingsOverride(Stack.find(client.stack_name, client.region))
    override.save()
    try:
        override.apply(mode="opt_in", consentRule="each_participant", readSpokenReplies=True)
        yield override.resolved()
    finally:
        override.restore()


def _consent(client: LMAClient, call_id: str) -> dict[str, Any]:
    data = client.appsync.graphql(GET_CONSENT, {"CallId": call_id}) or {}
    return ((data.get("getMeetingConsent") or {}).get("Consent")) or {}


def _wait(predicate: Any, timeout: float) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(POLL_S)


def test_a_spoken_consent_starts_an_opt_in_meeting(
    client: LMAClient, stack_name: str, region: str | None, consent_section: dict
) -> None:
    assert consent_section.get("mode") == "opt_in", consent_section
    from test_meet_end_to_end import _event_table, _transcript_items

    engine_row = (client.appsync.graphql(GET_ASR_CONFIG) or {}).get("getAsrConfig") or {}
    requested = (
        "ASR MicroVM" if engine_row.get("virtualParticipantEngineMicrovm") else "Amazon Transcribe"
    )
    # The VP can still listen on Amazon Transcribe (Transcribe-only options, or
    # no MicroVM session); its log line "[consent] listening for spoken replies
    # (...)" names the engine it actually used.
    engine = f"{requested} requested; the VP log names the engine used"
    print(f"Virtual Participant engine requested by the deployment: {requested}")

    guest_tool = _load_meeting_guest()
    session = boto3.session.Session(region_name=region) if region else boto3.session.Session()
    table = _event_table(session, stack_name)
    audio = _replies_wav(
        session.client("polly"), object_at=OBJECTION_AT if OBJECTION_REQUIRED else None
    )
    guest = None
    vp_id: str | None = None
    try:
        joined = guest_tool.join_meeting(
            session,
            lambda: guest_tool.start_guest(
                session, stack_name, MEET_URL, name=GUEST_NAME, audio=audio, max_minutes=30
            ),
            # join_meeting's own attempts, task wait and budget, as in
            # test_meet_end_to_end.py.
        )
        guest = joined.state
        if joined.outcome == "not_admitted":
            pytest.skip(
                f"Google Meet did not admit the scripted guest within "
                f"{guest_tool.JOIN_BUDGET_S / 60:.0f} minutes ({joined.describe()})"
            )
        assert joined.outcome == "in_call", (
            f"the scripted guest did not join the meeting ({joined.describe()})"
        )
        # The guest starts its audio before it logs IN CALL, so its speech has
        # begun by this time at the latest.
        speech_by = time.monotonic() + GUEST_LEAD_IN_S

        launch = client.vp.create(
            meeting_name="integ-test spoken consent",
            platform="GOOGLE_MEET",
            meeting_id=MEET_URL,
            user_name="LMA Integ Test",
            wait=True,
            timeout_s=300.0,
        )
        vp_id = launch.id
        assert launch.status != "FAILED", f"VP launch failed: sfn_status={launch.sfn_status}"

        def admitted() -> str | None:
            # The CallId is set when the VP starts, before it joins; the
            # status says when it is in the meeting.
            row = live_meeting.read_vp(client.appsync.graphql, vp_id or "")
            state = live_meeting.join_state(row)
            assert state != "left", (
                f"the Virtual Participant left before consent: {live_meeting.describe(row)}"
            )
            return row.get("CallId") if state == "joined" else None

        meeting = _wait(admitted, VP_JOIN_TIMEOUT_S)
        assert meeting, (
            f"the Virtual Participant was not in the meeting {int(VP_JOIN_TIMEOUT_S)}s after launch"
        )
        assert time.monotonic() < speech_by, (
            "the Virtual Participant joined after the guest began speaking; lengthen GUEST_LEAD_IN_S"
        )

        def granted() -> dict[str, Any] | None:
            record = _consent(client, meeting)
            voiced = [
                e
                for e in record.get("Events") or []
                if e.get("Decision") == "consent" and e.get("Source") == "voice"
            ]
            return record if voiced and record.get("Status") == "granted" else None

        record = _wait(granted, speech_by - time.monotonic() + CONSENT_AFTER_SPEECH_S)
        last = _consent(client, meeting)
        assert record, (
            f"no spoken consent on the record {int(CONSENT_AFTER_SPEECH_S)}s after the guest's "
            f"replies began at the latest ({engine}); status={last.get('Status')}, "
            f"events={[(e.get('Decision'), e.get('Source')) for e in last.get('Events') or []]}. "
            f"The Virtual Participant {vp_id}'s log has the listening session's numbers."
        )
        granted_at = time.monotonic()
        print(
            f"spoken consent granted at most {granted_at - speech_by:.0f}s after the replies began ({engine})"
        )
        names = {e.get("ParticipantName") for e in record["Events"] if e.get("Source") == "voice"}
        assert GUEST_NAME in names, f"the spoken consent was attributed to {names}"
        voiced = [e for e in record["Events"] if e.get("Source") == "voice"]
        print(f"signals that heard the spoken consent: {[e.get('Signals') for e in voiced]}")
        if CAPTIONS_REQUIRED:

            def captioned() -> dict[str, Any] | None:
                # The caption line's image is stored a moment after the reply.
                again = _consent(client, meeting)
                ids = {
                    e.get("EventId")
                    for e in again.get("Events") or []
                    if e.get("Source") == "voice" and "captions" in (e.get("Signals") or [])
                }
                images = [
                    v
                    for v in again.get("Evidence") or []
                    if v.get("EventId") in ids and "-caption-" in (v.get("S3Key") or "")
                ]
                return again if ids and images else None

            seen = _wait(captioned, 60)
            assert seen, f"no spoken consent heard by the captions with a caption line image: {last}"
            verdicts = [
                (v.get("Verification") or {}).get("Verdict")
                for v in seen.get("Evidence") or []
                if "-caption-" in (v.get("S3Key") or "")
            ]
            print(f"caption line evidence checks: {verdicts}")

        def speech() -> bool:
            return any(
                i.get("Channel") != "MEETING_CHAT"
                and not i.get("IsPartial")
                and (i.get("Transcript") or "").strip()
                for i in _transcript_items(session, table, meeting)
            )

        assert _wait(speech, TRANSCRIPT_AFTER_GRANT_S), (
            f"no transcript segment {int(TRANSCRIPT_AFTER_GRANT_S)}s after consent was granted ({engine})"
        )
        print(
            f"first transcript segment {time.monotonic() - granted_at:.0f}s after consent ({engine})"
        )
        if OBJECTION_REQUIRED:
            _check_objection_named_as_its_row(client, session, table, meeting, speech_by, engine)
    finally:
        if guest is not None:
            try:
                guest_tool.stop_guest(session, guest)
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the test's failure
                print(f"guest cleanup failed: {exc}")
        if vp_id:
            try:
                client.vp.end(vp_id, reason="integ-test spoken consent cleanup")
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the test's failure
                print(f"cleanup: could not end Virtual Participant {vp_id}: {type(exc).__name__}")


def _check_objection_named_as_its_row(
    client: LMAClient, session: Any, table: str, meeting: str, speech_by: float, engine: str
) -> None:
    """The guest's spoken objection is on the record under the name its transcript row has."""
    from test_meet_end_to_end import _transcript_items

    def objected() -> dict[str, Any] | None:
        record = _consent(client, meeting)
        spoken = [
            e
            for e in record.get("Events") or []
            if e.get("Decision") == "objection" and e.get("Source") == "voice"
        ]
        return spoken[0] if spoken else None

    event = _wait(objected, speech_by - time.monotonic() + OBJECTION_AFTER_SPEECH_S)
    assert event, (
        f"no spoken objection on the record {int(OBJECTION_AFTER_SPEECH_S)}s after the guest's "
        f"replies began at the latest ({engine}): {_consent(client, meeting).get('Events')}"
    )
    assert event.get("ParticipantName") == GUEST_NAME, f"the objection was attributed to {event}"
    link = event.get("SpeakerLink") or {}
    assert link.get("SegmentId"), f"the objection was not linked to its transcript row: {event}"
    rows = [
        i
        for i in _transcript_items(session, table, meeting)
        if i.get("SegmentId") == link["SegmentId"] and not i.get("IsPartial")
    ]
    assert rows, f"no final transcript row {link['SegmentId']} for the objection's link"
    # The voice id, stripped as spoken-replies.ts (VOICE_ID_SUFFIX) strips it.
    row_name = re.sub(r"\s*\(spk_\d+\)$", "", str(rows[-1].get("Speaker") or "")).strip()
    assert row_name == event["ParticipantName"], (
        f"the objection is recorded for {event['ParticipantName']!r}, "
        f"its row is named {rows[-1].get('Speaker')!r}"
    )
    print(f"spoken objection recorded for the same participant as its transcript row ({engine})")
