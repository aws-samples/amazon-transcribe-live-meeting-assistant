# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The consent evidence check's verdicts against a deployed verifier and its model.

See docs/meeting-consent.md ("Checking evidence with a vision model"). The
unit tests in lma-ai-stack/source/lambda_functions/consent_evidence_verifier
fix how a verdict is drawn from the model's answer; these check that the
deployed function, with the deployment's model, reads synthetic chat
screenshots the way those rules need:

1. **The latest reply counts.** A chat showing "LMA, I object" and then
   "LMA, I consent" from the same participant, whose replies on the record are
   that objection and then that consent, is ``confirmed``, and the check says
   it followed the latest reply.
2. **A spoken reply is not looked for.** A chat showing one participant's
   typed consent, where a second participant consented aloud, is
   ``confirmed`` and names nobody as missing.
3. **The VP's own name is not a reply.** A message under the Virtual
   Participant's own display name, which here does not start with "LMA" and
   quotes the objection phrase, is not read as an objection.
4. **A typed reply out of view is said.** A chat showing only the notice,
   where the record holds a typed consent, is ``not_visible`` and names that
   participant. The model reports no reply there: a listed participant's
   name, or a phrase the notice quotes, is not a reply.
5. **An image taken for an event is judged on that event's reply.** The same
   chat, taken for that participant's consent (``EventId``), is
   ``not_visible`` and names them.
6. **Another typed reply out of view is named, not decisive.** A chat taken
   for one participant's consent, which shows it, while a second
   participant's earlier typed consent is out of view, is ``confirmed``,
   names the second participant in ``MissingParticipants``, and says that the
   image was not taken for their reply.
7. **A caption line is checked as one.** An image of one caption line (stored
   under a ``-caption-`` key) showing Bo Chen's spoken *"LMA, I consent."*,
   with his earlier words blacked out, is ``confirmed`` for his spoken
   consent; the same line under Ana Silva's name is ``not_visible`` and names
   Bo Chen.

8. **Verified means the notice can be read in the image.** With no typed
   reply on the record, a chat image showing the notice is ``confirmed``;
   a blank image, a one-pixel image and a corrupt one are ``not_visible``
   without a model call; and a chat image of other messages, without the
   notice, is ``not_visible`` (see "What verified means" in
   docs/meeting-consent.md).

Each case uploads one small synthetic image under a synthetic meeting's
evidence folder, which no meeting record names, invokes the verifier function
directly with the payload the meeting consent resolver sends (the
deployment's **Evidence check model** included), and removes every
version of the image afterwards. Each check is two model calls (none for the
blank, one-pixel and corrupt images, which are rejected before the model),
metered against the synthetic meeting (metering records expire on their own).

Opt-in, with the other consent tests: it runs only with ``LMA_TEST_CONSENT=1``
because it calls Amazon Bedrock, and needs Pillow (``pip install -r
integ-tests/requirements-video.txt``).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import uuid

import pytest

ENABLED = os.environ.get("LMA_TEST_CONSENT", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_CONSENT=1"),
]

VERIFIER = "ConsentEvidenceVerifierFunction"
VP_NAME = "Notetaker"
NOTICE = (
    "Integration Test would like to record and transcribe this meeting with Live Meeting "
    'Assistant. Reply "LMA, I consent" to agree, or "LMA, I object" to object.'
)
CONSENT_PHRASES = ["I consent", "I agree"]
OBJECTION_PHRASES = ["I object", "I do not consent", "stop recording"]


def chat_jpeg(messages: list[tuple[str, str]]) -> bytes:
    """A synthetic meeting chat: each message under its sender's name, oldest first."""
    import textwrap

    from PIL import Image, ImageDraw, ImageFont

    width, height = 1280, 820
    image = Image.new("RGB", (width, height), (245, 246, 248))
    draw = ImageDraw.Draw(image)
    title = ImageFont.load_default(size=34)
    body = ImageFont.load_default(size=26)
    draw.rectangle((0, 0, width, 70), fill=(40, 52, 120))
    draw.text((30, 16), "Meeting chat", font=title, fill=(255, 255, 255))
    y = 100
    for sender, text in messages:
        draw.text((40, y), sender, font=body, fill=(40, 52, 120))
        y += 38
        for line in textwrap.wrap(text, 80):
            draw.text((60, y), line, font=body, fill=(20, 20, 20))
            y += 34
        y += 26
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


def caption_jpeg(speaker: str, earlier: str, reply: str) -> bytes:
    """One synthetic caption line as the Virtual Participant pictures it: the
    speaker's name, then their earlier words blacked out and the reply."""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(size=30)
    image = Image.new("RGB", (900, 120), (32, 33, 36))
    draw = ImageDraw.Draw(image)
    draw.text((16, 10), speaker, font=font, fill=(232, 234, 237))
    left = 16
    if earlier:
        width = int(draw.textlength(earlier + " ", font=font))
        draw.rectangle((left, 60, left + width, 98), fill=(0, 0, 0))
        left += width
    draw.text((left, 62), reply, font=font, fill=(255, 255, 255))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


@pytest.fixture(scope="module")
def stack(stack_name, region):
    try:
        import PIL  # noqa: F401
    except ImportError:
        pytest.fail("LMA_TEST_CONSENT is set but Pillow is missing (pip install -r integ-tests/requirements-video.txt)")
    import meeting_consent_probe

    found = meeting_consent_probe.Stack.find(stack_name, region)
    if VERIFIER not in found.ai_resources:
        pytest.fail(f"{stack_name} has no consent evidence verifier; deploy a version with meeting consent")
    return found


@pytest.fixture(scope="module")
def verifier_name(stack) -> str:
    cfn = stack.session.client("cloudformation")
    [ai_stack] = [
        r["PhysicalResourceId"]
        for r in cfn.describe_stack_resources(StackName=stack.name)["StackResources"]
        if r["LogicalResourceId"] == "AISTACK"
    ]
    return cfn.describe_stack_resource(StackName=ai_stack, LogicalResourceId=VERIFIER)[
        "StackResourceDetail"
    ]["PhysicalResourceId"]


@pytest.fixture(scope="module")
def model_id(stack) -> str | None:
    """The deployment's Evidence check model, as the resolver sends it; None leaves the verifier's default."""
    import meeting_consent_probe

    values = meeting_consent_probe.ConsentSettingsOverride(stack).resolved()
    return values.get("verifierModelId") or None


@pytest.fixture(scope="module")
def meeting(stack):
    """A synthetic meeting's evidence folder, emptied of every version afterwards."""
    from meeting_consent_probe import evidence_folder

    call_id = f"LMA integ evidence verdicts {uuid.uuid4().hex[:8]}"
    folder = evidence_folder(call_id)
    yield {"call_id": call_id, "folder": folder}
    s3 = stack.session.client("s3")
    for page in s3.get_paginator("list_object_versions").paginate(
        Bucket=stack.recordings_bucket, Prefix=folder
    ):
        for entry in page.get("Versions", []) + page.get("DeleteMarkers", []):
            with contextlib.suppress(Exception):
                s3.delete_object(
                    Bucket=stack.recordings_bucket, Key=entry["Key"], VersionId=entry["VersionId"]
                )


def described(verification: dict) -> str:
    """A failed assertion's message: the verdict, and what the model said it read."""
    details = verification.get("Details") or {}
    return (
        f"verdict {verification.get('Verdict')!r}: {verification.get('Explanation')!r}; "
        f"MissingParticipants={verification.get('MissingParticipants')!r}; "
        f"the model read replies {verification.get('Replies')!r}, "
        f"NoticeVisible={verification.get('NoticeVisible')!r}, "
        f"confidence {details.get('Confidence')!r}, summary {details.get('Summary')!r} "
        f"({details.get('ModelId')})"
    )


def check(
    stack, verifier_name, meeting, model_id, name, messages, replies, image=None, **payload
) -> dict:
    """Uploads the chat image and runs the deployed verifier on it; its Verification.

    ``replies`` are the record's replies as (name, decision, source); each gets
    the EventId ``<case name>-<n>``, n counting from 0, so that a case can name
    the event its image was taken for with ``EventId``. ``image``, when given,
    is an image of a caption line instead, stored under a caption line's key.
    """
    if image is None:
        key, body = f"{meeting['folder']}{name}-chat.jpg", chat_jpeg(messages)
    else:
        key, body = f"{meeting['folder']}{name}-caption-a1b2c3.jpg", image
    verification = run(stack, verifier_name, meeting, model_id, name, key, body, replies, **payload)
    # The shape every check now has: a sentence, and the model under Details.
    assert verification.get("Explanation"), verification
    assert (verification.get("Details") or {}).get("ModelId"), verification
    assert "ModelId" not in verification and "Confidence" not in verification, verification
    return verification


def run(stack, verifier_name, meeting, model_id, name, key, body, replies, **payload) -> dict:
    """Uploads ``body`` under ``key`` and runs the deployed verifier on it; its Verification."""
    stack.session.client("s3").put_object(
        Bucket=stack.recordings_bucket, Key=key, Body=body, ContentType="image/jpeg"
    )
    event = {
        "CallId": meeting["call_id"],
        "S3Key": key,
        "NoticeText": NOTICE,
        "LmaMessages": [NOTICE],
        "Mode": "opt_in",
        "Rule": "each_participant",
        "ConsentPhrases": CONSENT_PHRASES,
        "ObjectionPhrases": OBJECTION_PHRASES,
        # The deployment's model, as the resolver sends it (verifierModelId).
        "ModelId": model_id,
        "RecordReplies": [
            {"EventId": f"{name}-{n}", "ParticipantName": who, "Decision": decision, "Source": source}
            for n, (who, decision, source) in enumerate(replies)
        ],
        **payload,
    }
    response = stack.session.client("lambda").invoke(
        FunctionName=verifier_name,
        InvocationType="RequestResponse",
        Payload=json.dumps(event).encode("utf-8"),
    )
    answer = json.loads(response["Payload"].read() or b"null")
    assert not response.get("FunctionError"), f"{verifier_name} failed: {answer}"
    assert answer.get("Ok"), (
        f"the check did not run (is the evidence check model enabled in Bedrock?): {answer}"
    )
    return answer["Verification"]


def test_objection_then_consent_from_one_person_is_confirmed_by_the_latest_reply(
    stack, verifier_name, meeting, model_id
) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "latest-reply",
        [
            (f"{VP_NAME}", NOTICE),
            ("Ana Silva", "LMA, I object"),
            ("Ana Silva", "LMA, I consent"),
        ],
        [("Ana Silva", "objection", "chat"), ("Ana Silva", "consent", "chat")],
        Participants=["Ana Silva"],
        OwnNames=[VP_NAME],
    )
    assert verification["Verdict"] == "confirmed", verification
    assert verification["LatestReplyApplied"] is True, verification
    assert "follows the latest reply" in verification["Explanation"], verification


def test_a_spoken_consent_is_not_looked_for_in_the_chat(stack, verifier_name, meeting, model_id) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "spoken",
        [(f"{VP_NAME}", NOTICE), ("Ana Silva", "LMA, I consent")],
        [("Ana Silva", "consent", "chat"), ("Bo Chen", "consent", "voice")],
        Participants=["Ana Silva", "Bo Chen"],
        ConsentedOutsideChat=["Bo Chen"],
        OwnNames=[VP_NAME],
    )
    assert verification["Verdict"] == "confirmed", verification
    assert verification["MissingParticipants"] == [], verification
    assert verification["ConsentedOutsideChat"] == ["Bo Chen"], verification


def test_a_message_under_the_vps_own_name_is_not_an_objection(
    stack, verifier_name, meeting, model_id
) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "own-name",
        [
            (f"{VP_NAME}", NOTICE),
            (f"{VP_NAME}", 'To object at any time, type "LMA, I object" in this chat.'),
        ],
        [],
        Participants=["Ana Silva"],
        OwnNames=[VP_NAME],
    )
    assert verification["Verdict"] != "contradicts", described(verification)
    # Only the VP's own messages are in the image, so there is no reply at all.
    assert not verification.get("Replies"), (
        f"the image shows only the VP's own messages, so the model reported a reply that is "
        f"not a participant's; {described(verification)}"
    )


#: Why a reply reported for an image showing only the notice is wrong.
NOTICE_ONLY = (
    "the image shows only the notice, so the model reported a reply that is not in it "
    "(a listed participant's name, or a phrase the notice quotes, read as a reply)"
)


def test_a_typed_reply_out_of_view_is_not_visible_and_named(stack, verifier_name, meeting, model_id) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "out-of-view",
        [(f"{VP_NAME}", NOTICE)],
        [("Bo Chen", "consent", "chat")],
        Participants=["Bo Chen"],
        OwnNames=[VP_NAME],
    )
    assert not verification.get("Replies"), f"{NOTICE_ONLY}; {described(verification)}"
    assert verification["Verdict"] == "not_visible", described(verification)
    assert verification["MissingParticipants"] == ["Bo Chen"], described(verification)
    assert "Bo Chen" in verification["Explanation"], described(verification)


def test_the_reply_an_image_was_taken_for_out_of_view_is_not_visible_and_named(
    stack, verifier_name, meeting, model_id
) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "own-reply-out-of-view",
        [(f"{VP_NAME}", NOTICE)],
        [("Bo Chen", "consent", "chat")],
        Participants=["Bo Chen"],
        OwnNames=[VP_NAME],
        EventId="own-reply-out-of-view-0",
    )
    assert not verification.get("Replies"), f"{NOTICE_ONLY}; {described(verification)}"
    assert verification["Verdict"] == "not_visible", described(verification)
    assert verification["MissingParticipants"] == ["Bo Chen"], described(verification)
    assert "Bo Chen" in verification["Explanation"], described(verification)


def test_another_typed_reply_out_of_view_is_named_without_changing_the_verdict(
    stack, verifier_name, meeting, model_id
) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "other-reply-out-of-view",
        [(f"{VP_NAME}", NOTICE), ("Ana Silva", "LMA, I consent")],
        # Bo Chen typed his consent first, and it is out of view.
        [("Bo Chen", "consent", "chat"), ("Ana Silva", "consent", "chat")],
        Participants=["Ana Silva", "Bo Chen"],
        OwnNames=[VP_NAME],
        EventId="other-reply-out-of-view-1",
    )
    names = [r.get("Name") for r in verification.get("Replies") or []]
    assert "Bo Chen" not in names, f"no reply from Bo Chen is in the image; {described(verification)}"
    assert verification["Verdict"] == "confirmed", (
        f"the image was taken for Ana Silva's consent, which it shows; {described(verification)}"
    )
    assert verification["MissingParticipants"] == ["Bo Chen"], described(verification)
    # The sentence is built in code, not by the model: this is pure.verdict's
    # wording for an out-of-view reply the image was not taken for, and changes with it.
    assert "Bo Chen, which the image was not taken for, is out of view" in verification["Explanation"], (
        described(verification)
    )


def test_a_caption_line_showing_the_spoken_reply_confirms_it(
    stack, verifier_name, meeting, model_id
) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "caption-line",
        [],
        [("Ana Silva", "consent", "chat"), ("Bo Chen", "consent", "voice")],
        image=caption_jpeg("Bo Chen", "Morning all, quick note first.", "LMA, I consent."),
        Participants=["Ana Silva", "Bo Chen"],
        OwnNames=[VP_NAME],
        EventId="caption-line-1",
    )
    assert verification["Verdict"] == "confirmed", described(verification)
    assert verification["MissingParticipants"] == [], described(verification)


def test_a_caption_line_of_somebody_else_does_not_confirm_the_spoken_reply(
    stack, verifier_name, meeting, model_id
) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "caption-other",
        [],
        [("Bo Chen", "consent", "voice")],
        image=caption_jpeg("Ana Silva", "", "LMA, I consent."),
        Participants=["Ana Silva", "Bo Chen"],
        OwnNames=[VP_NAME],
        EventId="caption-other-0",
    )
    assert verification["Verdict"] == "not_visible", described(verification)
    assert verification["MissingParticipants"] == ["Bo Chen"], described(verification)


def flat_png(width: int, height: int) -> bytes:
    """An image of one flat colour: no text at all."""
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), (255, 255, 255)).save(out, format="PNG")
    return out.getvalue()


@pytest.mark.parametrize(
    "image",
    ["blank", "one-pixel", "corrupt"],
)
def test_a_blank_tiny_or_corrupt_image_is_not_verified(stack, verifier_name, meeting, model_id, image) -> None:
    body = {
        "blank": lambda: flat_png(1280, 720),
        "one-pixel": lambda: flat_png(1, 1),
        "corrupt": lambda: b"\x89PNG\r\n\x1a\n" + b"\x00not an image" * 20,
    }[image]()
    verification = run(
        stack,
        verifier_name,
        meeting,
        model_id,
        image,
        f"{meeting['folder']}{image}-chat.png",
        body,
        [],
        Participants=["Ana Silva"],
        OwnNames=[VP_NAME],
    )
    assert verification["Verdict"] == "not_visible", described(verification)
    assert verification["NoticeVisible"] is False and not verification.get("Replies"), described(verification)
    # Judged before any model call.
    assert (verification.get("Details") or {}).get("ModelId") is None, described(verification)
    assert verification.get("Explanation"), verification


def test_an_image_without_the_notice_is_not_verified(stack, verifier_name, meeting, model_id) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "no-notice",
        [("Ana Silva", "Morning all, the slides are in the shared folder.")],
        [],
        Participants=["Ana Silva"],
        OwnNames=[VP_NAME],
    )
    assert verification["Verdict"] == "not_visible", described(verification)
    assert verification["NoticeVisible"] is False, described(verification)


def test_an_image_showing_the_notice_is_verified(stack, verifier_name, meeting, model_id) -> None:
    verification = check(
        stack,
        verifier_name,
        meeting,
        model_id,
        "notice",
        [(VP_NAME, NOTICE)],
        [],
        Participants=["Ana Silva"],
        OwnNames=[VP_NAME],
    )
    assert verification["Verdict"] == "confirmed", described(verification)
    assert verification["NoticeVisible"] is True and verification["NoticeMatches"] is True, described(
        verification
    )
