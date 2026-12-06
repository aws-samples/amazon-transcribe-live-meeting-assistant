# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A wake-phrase question in a real Google Meet gets a spoken answer from the voice assistant.

See docs/voice-assistant.md#wake_phrase for the behaviour asserted. The unit
tests (lma-virtual-participant-stack/backend/src/nova-activation-request.test.ts
and wake-reply-gate.test.ts) drive the Nova agent with a fake stream. This
module covers what only the deployed model shows: whether the model, given the
deployment's wake-phrase system prompt and the request an activation hands it,
answers the request or declines it as one that was not addressed to it.

``test_a_wake_phrase_question_is_answered_aloud``
    With the Virtual Participant section set to the Amazon Nova Sonic voice
    assistant and wake-phrase activation (by the module's fixture), a
    scripted guest (``scripts/meeting_guest``) joins a Google Meet and, after a
    lead-in long enough for a Virtual Participant to join too, asks *"Hey Alex,
    what is the capital city of Australia?"* every ``ASK_EVERY_S`` seconds. A
    Virtual Participant is then sent to the meeting. The Virtual Participant's
    own channel in the meeting transcript (``LOCAL``, what it said into the
    meeting) must name Canberra within ``ANSWER_AFTER_SPEECH_S`` of the guest's
    questions beginning at the latest, and none of what it said may decline the
    question for not having been addressed. The Model ID the Nova Sonic Voice
    Assistant section names (as configured, not as the Virtual Participant
    reports it) and the time to the answer are printed.

The wake phrases and the assistant's name are the shipped ones ("hey alex",
"You are Alex"); the test skips when the deployment's wake phrases do not
include "hey alex". The model is whichever one the Nova Sonic Voice Assistant
section names; the test does not change it.

Opt-in twice over: ``LMA_TEST_MEET_URL`` (a Google Meet that admits anonymous
guests, as for test_meet_end_to_end.py) and ``LMA_TEST_VOICE_ASSISTANT=1`` (it
changes a deployment-wide setting while it runs):

    AWS_PROFILE=default LMA_TEST_MEET_URL=<link> LMA_TEST_VOICE_ASSISTANT=1 \\
      .venv/bin/python -m pytest integ-tests/test_vp_voice_assistant_wake_phrase.py --stack-name <stack> -s

About 15 minutes; one guest task, one Virtual Participant, and a few minutes of
Amazon Nova Sonic, Amazon Transcribe and Amazon Polly. The Virtual Participant
section is put back in the module's teardown
(``meeting_consent_probe.ConsentSettingsOverride`` on that section), and the
guest and the Virtual Participant are stopped in a ``finally``.
"""

from __future__ import annotations

import importlib.util
import io
import os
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
VOICE_ENABLED = os.environ.get("LMA_TEST_VOICE_ASSISTANT", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.external_meeting,
    pytest.mark.optional_feature,
    pytest.mark.skipif(not MEET_URL, reason="opt-in: set LMA_TEST_MEET_URL to a Google Meet link"),
    pytest.mark.skipif(not VOICE_ENABLED, reason="opt-in: set LMA_TEST_VOICE_ASSISTANT=1"),
]

SECTION = "virtual_participant"
UPDATED_BY = "integ-tests/test_vp_voice_assistant_wake_phrase.py"
GUEST_NAME = "Integ Voice Assistant Guest"
GUEST_ATTEMPTS = 3
# Silence before the guest speaks: its own join, then the VP's launch and join.
GUEST_LEAD_IN_S = 540.0
QUESTION = "Hey Alex, what is the capital city of Australia?"
ANSWER_WORD = "canberra"
# Longer than the activation window (30 s by default) and an answer, so that
# each question starts an activation of its own.
ASK_EVERY_S = 60.0
ASKS = 12
# From the latest moment the guest's questions can have begun to the answer in
# the transcript: three questions, each answered within seconds.
ANSWER_AFTER_SPEECH_S = 180.0
VP_JOIN_TIMEOUT_S = 420.0
POLL_S = 5.0
# What the model says when it takes a request for one that was not addressed to
# it ("I am sorry, but I only respond when addressed by my name or wake phrase").
DECLINED = ("addressed by my name", "addressed me by", "addressing me by", "not addressed to")


def _load_meeting_guest():
    spec = importlib.util.spec_from_file_location(
        "meeting_guest", ROOT / "scripts" / "meeting_guest" / "meeting_guest.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["meeting_guest"] = module
    spec.loader.exec_module(module)
    return module


def _questions_wav(polly: Any, rate: int = 16000) -> bytes:
    """Lead-in silence, then the question every ASK_EVERY_S seconds, as a mono WAV."""
    spoken = polly.synthesize_speech(
        Text=QUESTION, VoiceId="Joanna", Engine="neural", OutputFormat="pcm", SampleRate=str(rate)
    )["AudioStream"].read()
    gap = max(0, int(rate * ASK_EVERY_S) * 2 - len(spoken))
    pcm = bytearray(b"\x00\x00" * int(rate * GUEST_LEAD_IN_S))
    for _ in range(ASKS):
        pcm += spoken + b"\x00" * gap
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(pcm))
    return out.getvalue()


@pytest.fixture(scope="module")
def voice_assistant_section(client: LMAClient) -> Iterator[dict]:
    """The Nova Sonic voice assistant with wake-phrase activation; put back at the end."""
    from meeting_consent_probe import ConsentSettingsOverride, Stack

    override = ConsentSettingsOverride(
        Stack.find(client.stack_name, client.region), section=SECTION, updated_by=UPDATED_BY
    )
    override.save()
    try:
        override.apply(
            voiceAssistantProvider="amazon_nova_sonic", voiceAssistantActivationMode="wake_phrase"
        )
        resolved = override.resolved()
        phrases = [
            p.strip().lower()
            for p in str(resolved.get("voiceAssistantWakePhrases") or "").split(",")
        ]
        if "hey alex" not in phrases:
            pytest.skip(f"the deployment's wake phrases do not include 'hey alex': {phrases}")
        model = dict(override.store.get_section("nova_sonic_config").values).get("modelId")
        yield {**resolved, "novaModelId": model}
    finally:
        override.restore()


def _wait(predicate: Any, timeout: float) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(POLL_S)


def _said_by_vp(session: Any, table: str, meeting: str) -> list[str]:
    """What the Virtual Participant said into the meeting, as final transcript rows."""
    from test_meet_end_to_end import _transcript_items

    rows = [
        i
        for i in _transcript_items(session, table, meeting)
        if i.get("Channel") == "LOCAL" and not i.get("IsPartial")
    ]
    rows.sort(key=lambda i: float(i.get("StartTime") or 0))
    return [(i.get("Transcript") or "").strip() for i in rows]


def test_a_wake_phrase_question_is_answered_aloud(
    client: LMAClient, stack_name: str, region: str | None, voice_assistant_section: dict
) -> None:
    assert voice_assistant_section.get("voiceAssistantActivationMode") == "wake_phrase"
    from test_meet_end_to_end import _event_table

    guest_tool = _load_meeting_guest()
    session = boto3.session.Session(region_name=region) if region else boto3.session.Session()
    table = _event_table(session, stack_name)
    audio = _questions_wav(session.client("polly"))
    guest = None
    vp_id: str | None = None
    try:
        outcome = "not started"
        for _ in range(GUEST_ATTEMPTS):
            guest = guest_tool.start_guest(
                session, stack_name, MEET_URL, name=GUEST_NAME, audio=audio, max_minutes=30
            )
            outcome = guest_tool.wait_until_joined(session, guest, timeout_s=600)
            if outcome != "gave_up":
                break
            guest_tool.stop_guest(session, guest, leave_first=False)
            guest = None
        if outcome == "gave_up":
            pytest.skip(f"Google Meet turned the scripted guest away {GUEST_ATTEMPTS} times")
        assert outcome == "in_call", f"the scripted guest did not join the meeting ({outcome})"
        # The guest starts its audio before it logs IN CALL, so its questions
        # have begun by this time at the latest.
        speech_by = time.monotonic() + GUEST_LEAD_IN_S

        launch = client.vp.create(
            meeting_name="integ-test voice assistant",
            platform="GOOGLE_MEET",
            meeting_id=MEET_URL,
            user_name="LMA Integ Test",
            wait=True,
            timeout_s=300.0,
        )
        vp_id = launch.id
        assert launch.status != "FAILED", f"VP launch failed: sfn_status={launch.sfn_status}"

        def admitted() -> str | None:
            row = live_meeting.read_vp(client.appsync.graphql, vp_id or "")
            state = live_meeting.join_state(row)
            assert state != "left", (
                f"the Virtual Participant left before the question: {live_meeting.describe(row)}"
            )
            return row.get("CallId") if state == "joined" else None

        meeting = _wait(admitted, VP_JOIN_TIMEOUT_S)
        assert meeting, (
            f"the Virtual Participant was not in the meeting {int(VP_JOIN_TIMEOUT_S)}s after launch"
        )
        assert time.monotonic() < speech_by, (
            "the Virtual Participant joined after the guest began speaking; lengthen GUEST_LEAD_IN_S"
        )

        def answered() -> list[str] | None:
            said = _said_by_vp(session, table, meeting)
            return said if any(ANSWER_WORD in s.lower() for s in said) else None

        said = _wait(answered, speech_by - time.monotonic() + ANSWER_AFTER_SPEECH_S)
        everything = _said_by_vp(session, table, meeting)
        model = voice_assistant_section.get("novaModelId")
        declined = [s for s in everything if any(d in s.lower() for d in DECLINED)]
        assert not declined, (
            f"the voice assistant declined the wake-phrase question as not addressed to it "
            f"(Nova Sonic Voice Assistant model as configured: {model}): {declined}"
        )
        assert said, (
            f"the voice assistant did not name {ANSWER_WORD!r} {int(ANSWER_AFTER_SPEECH_S)}s after "
            f"the guest's questions began at the latest; it said: {everything}"
        )
        print(
            f"answered at most {time.monotonic() - speech_by:.0f}s after the questions began "
            f"(Model ID as configured: {model}); "
            f"the Virtual Participant said: {said}"
        )
    finally:
        if guest is not None:
            try:
                guest_tool.stop_guest(session, guest)
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the test's failure
                print(f"guest cleanup failed: {exc}")
        if vp_id:
            try:
                client.vp.end(vp_id, reason="integ-test voice assistant cleanup")
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the test's failure
                print(f"cleanup: could not end Virtual Participant {vp_id}: {type(exc).__name__}")
