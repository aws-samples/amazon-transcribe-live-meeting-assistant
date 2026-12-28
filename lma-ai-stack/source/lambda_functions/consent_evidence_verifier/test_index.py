#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the consent evidence verifier's plumbing.

An image is read only from the meeting's own evidence folder and only when it
is small enough for the model; the model is sent the image in its own format;
every call is metered against the meeting; and a failure is answered as a
message rather than raised.

No AWS: the module's clients are built at import time and replaced here.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("RECORDINGS_BUCKET", "lma-recordings")

HERE = Path(__file__).resolve().parent


def _load():
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(HERE.parents[1] / "lambda_layers" / "configuration_layer"))
    spec = importlib.util.spec_from_file_location("consent_verifier_index", HERE / "index.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load()

CALL_ID = "Weekly sync 2026-11-02"
KEY = "lma-consent-evidence/Weekly_sync_2026_11_02/chat.png"


def picture(width=320, height=120, text="Bo Chen: I object", fmt="PNG") -> bytes:
    """A small image with a line of text on it, as an evidence screenshot holds."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), (245, 246, 248))
    if text:
        ImageDraw.Draw(image).text((10, 10), text, fill=(20, 20, 20))
    out = io.BytesIO()
    image.save(out, format=fmt)
    return out.getvalue()


PNG = picture()


class FakeS3:
    def __init__(self, data=PNG, size=None, missing=False):
        self.data, self.size, self.missing = data, size, missing

    def head_object(self, Bucket, Key):  # noqa: N803
        if self.missing:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {"ContentLength": self.size if self.size is not None else len(self.data)}

    def get_object(self, Bucket, Key):  # noqa: N803
        return {"Body": io.BytesIO(self.data)}


#: What the first call, writing out the image's text, answers by default.
TRANSCRIPT = "Meeting chat\nLMA\nReply I consent or I object\nBo Chen\nI object\nLMA, I consent."


class FakeBedrock:
    """Answers the transcription call with ``transcript`` and the judging call with ``text``."""

    def __init__(self, text, transcript=TRANSCRIPT):
        self.text, self.transcript = text, transcript
        # The judging calls, and the transcription calls, each in order.
        self.calls, self.transcriptions = [], []

    def converse(self, **kwargs):
        prompt = kwargs["messages"][0]["content"][1]["text"]
        if prompt == index.pure.TRANSCRIBE_PROMPT:
            self.transcriptions.append(kwargs)
        else:
            self.calls.append(kwargs)
        answer = self.transcript if prompt == index.pure.TRANSCRIBE_PROMPT else self.text
        return {
            "output": {"message": {"content": [{"text": answer}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 800, "outputTokens": 120, "totalTokens": 920},
        }


class FakeMetering:
    def __init__(self):
        self.records = []

    def record(self, call_id, context, service, usage, **kwargs):
        self.records.append((call_id, context, service, usage))
        return True


ANSWER = json.dumps(
    {
        "noticeVisible": True,
        "replies": [{"name": "Bo Chen", "text": "I object", "decision": "objection"}],
        "anyObjection": True,
        "confidence": 0.9,
        "summary": "Bo Chen objects.",
    }
)


@pytest.fixture
def fakes(monkeypatch):
    s3, bedrock, metering = FakeS3(), FakeBedrock(ANSWER), FakeMetering()
    monkeypatch.setattr(index, "S3", s3)
    monkeypatch.setattr(index, "BEDROCK", bedrock)
    monkeypatch.setattr(index, "METERING", metering)
    return s3, bedrock, metering


def event(**overrides):
    base = {
        "CallId": CALL_ID,
        "S3Key": KEY,
        "NoticeText": "Reply I consent or I object",
        "Mode": "notify",
        "Participants": ["Bo Chen"],
        "ConsentPhrases": ["I consent"],
        "ObjectionPhrases": ["I object"],
        "ModelId": "amazon.nova-lite-v1:0",
    }
    base.update(overrides)
    return base


def test_consent_outside_the_chat_reaches_the_prompt_and_the_result(fakes) -> None:
    _s3, bedrock, _metering = fakes
    result = index.handler(
        event(Mode="opt_in", Rule="each_participant", ConsentedOutsideChat=["Bo Chen"]), None
    )
    assert result["Verification"]["ConsentedOutsideChat"] == ["Bo Chen"]
    prompt = bedrock.calls[0]["messages"][0]["content"][1]["text"]
    assert (
        'consented aloud or in LMA, not in the chat, so no reply from them is expected in the screenshot: "Bo Chen"'
        in prompt
    )


def test_a_check_returns_the_verdict_and_meters_both_calls(fakes) -> None:
    _s3, bedrock, metering = fakes
    result = index.handler(event(), None)
    assert result["Ok"] is True
    verification = result["Verification"]
    # Bo Chen objects in the image, and the record holds no objection from him.
    assert verification["Verdict"] == "contradicts"
    assert verification["Explanation"] == (
        "The screenshot shows an objection from Bo Chen that the record does not hold."
    )
    assert verification["Details"] == {
        "ModelId": "amazon.nova-lite-v1:0",
        "Confidence": 0.9,
        "Summary": "Bo Chen objects.",
        "InputTokens": 1600,
        "OutputTokens": 240,
    }
    assert not {"ModelId", "Confidence", "Summary", "InputTokens", "OutputTokens"} & set(
        verification
    )
    for call in (bedrock.transcriptions[0], bedrock.calls[0]):
        image = call["messages"][0]["content"][0]["image"]
        assert image["format"] == "png" and image["source"]["bytes"] == PNG
    # The transcription call is sent nothing about the meeting.
    assert (
        bedrock.transcriptions[0]["messages"][0]["content"][1]["text"]
        == index.pure.TRANSCRIBE_PROMPT
    )
    record = (
        CALL_ID,
        "ConsentVerification",
        "bedrock/amazon.nova-lite-v1:0",
        {"inputTokens": 800, "outputTokens": 120, "requests": 1},
    )
    assert metering.records == [record, record]


def test_lmas_posted_messages_reach_the_prompt_and_are_not_replies(monkeypatch, fakes) -> None:
    posted = "Reply I consent or I object. Live Meeting Assistant reads replies in this chat."
    own = json.dumps(
        {
            "noticeVisible": True,
            "replies": [
                {"name": "Bo Chen", "text": "I object", "decision": "objection", "fromLma": True}
            ],
            "anyObjection": True,
            "confidence": 0.9,
            "summary": "The notice is visible.",
        }
    )
    bedrock = FakeBedrock(own)
    monkeypatch.setattr(index, "BEDROCK", bedrock)
    verification = index.handler(event(LmaMessages=[posted, None]), None)["Verification"]
    assert verification["Verdict"] == "confirmed"
    assert verification["Replies"] == [] and verification["AnyObjection"] is False
    assert f"<message>{posted}</message>" in bedrock.calls[0]["messages"][0]["content"][1]["text"]


def test_the_image_is_compared_with_the_record_replies_sent(fakes) -> None:
    replies = [{"ParticipantName": "Bo Chen", "Decision": "objection", "Source": "chat"}]
    verification = index.handler(event(RecordReplies=replies + ["junk"]), None)["Verification"]
    assert verification["Verdict"] == "confirmed"
    assert verification["MissingParticipants"] == []


def test_a_reply_read_under_an_avatars_letters_is_stored_under_the_senders_name(fakes) -> None:
    _s3, bedrock, _metering = fakes
    bedrock.text = json.dumps(
        {
            "noticeVisible": True,
            "replies": [{"name": "B", "text": "I object", "decision": "objection"}],
            "anyObjection": True,
            "confidence": 0.9,
            "summary": "B objects.",
        }
    )
    bedrock.transcript = "Meeting chat\nLMA\nReply I consent or I object\nB\nI object"
    replies = [
        {"EventId": "e1", "ParticipantName": "Bo Chen", "Decision": "objection", "Source": "chat"}
    ]
    verification = index.handler(
        event(
            RecordReplies=replies,
            EventId="e1",
            SubjectReply={"Sender": "Bo Chen", "Text": "I object"},
        ),
        None,
    )["Verification"]
    assert verification["Verdict"] == "confirmed", verification
    assert verification["Replies"] == [
        {"Name": "Bo Chen", "Text": "I object", "Decision": "objection", "NameFromAvatar": True}
    ]


def test_a_message_under_the_vps_own_name_is_not_a_reply(monkeypatch, fakes) -> None:
    answer = json.dumps(
        {
            "noticeVisible": True,
            "replies": [{"name": "Notetaker (Guest)", "text": "I object", "decision": "objection"}],
            "anyObjection": True,
            "confidence": 0.9,
            "summary": "A message under Notetaker.",
        }
    )
    bedrock = FakeBedrock(answer)
    monkeypatch.setattr(index, "BEDROCK", bedrock)
    verification = index.handler(event(OwnNames=["Notetaker", 7, ""]), None)["Verification"]
    assert verification["Replies"] == [] and verification["AnyObjection"] is False
    assert verification["Verdict"] == "confirmed"
    prompt = bedrock.calls[0]["messages"][0]["content"][1]["text"]
    assert 'In this meeting LMA is also shown as "Notetaker": a message' in prompt


def test_an_image_outside_the_meetings_folder_is_not_read(fakes) -> None:
    _s3, bedrock, _metering = fakes
    for key in ("lma-video-keyframes/x.png", "lma-consent-evidence/other/x.png", None):
        result = index.handler(event(S3Key=key), None)
        assert result == {
            "Ok": False,
            "Message": "the evidence is not in this meeting's evidence folder",
        }
    assert bedrock.calls == []


# A meeting name with a run of dots: its folder name keeps them.
DOTTED_CALL = (
    "Review all the LMA new features and UI changes.. prep to release-2026-11-09-15-58-36-076"
)
DOTTED_FOLDER = (
    "lma-consent-evidence/"
    "Review_all_the_LMA_new_features_and_UI_changes.._prep_to_release_2026_11_09_15_58_36_076/"
)


def test_a_meeting_name_with_dots_has_its_own_evidence_read(fakes) -> None:
    _s3, bedrock, _metering = fakes
    result = index.handler(event(CallId=DOTTED_CALL, S3Key=f"{DOTTED_FOLDER}chat.png"), None)
    assert result["Ok"] is True
    assert len(bedrock.calls) == 1


@pytest.mark.parametrize(
    "key",
    [
        f"{DOTTED_FOLDER}../Another_meeting/chat.png",
        f"{DOTTED_FOLDER}a/../../lma-audio-recordings/x.wav",
        f"{DOTTED_FOLDER}./chat.png",
        f"{DOTTED_FOLDER}a//chat.png",
        DOTTED_FOLDER,
        "lma-consent-evidence/Another_meeting/chat.png",
        DOTTED_FOLDER.rstrip("/") + ".png",
    ],
)
def test_a_meeting_name_with_dots_still_has_only_keys_inside_its_folder_read(fakes, key) -> None:
    _s3, bedrock, _metering = fakes
    result = index.handler(event(CallId=DOTTED_CALL, S3Key=key), None)
    assert result == {
        "Ok": False,
        "Message": "the evidence is not in this meeting's evidence folder",
    }
    assert bedrock.calls == []


def test_a_large_or_missing_image_is_refused(monkeypatch, fakes) -> None:
    monkeypatch.setattr(index, "S3", FakeS3(size=index.MAX_IMAGE_BYTES + 1))
    assert "larger" in index.handler(event(), None)["Message"]
    monkeypatch.setattr(index, "S3", FakeS3(missing=True))
    assert "could not be read" in index.handler(event(), None)["Message"]


@pytest.mark.parametrize(
    "data,problem",
    [
        (b"%PDF-1.7", "decoded"),
        (b"\x89PNG\r\n\x1a\n" + b"\x00garbage" * 20, "decoded"),
        (picture(1, 1, text=""), "too small"),
        (picture(1280, 720, text=""), "blank"),
        (picture(1280, 720, text="", fmt="JPEG"), "blank"),
    ],
    ids=["not-an-image", "corrupt-png", "one-pixel", "blank-png", "blank-jpeg"],
)
def test_unreadable_tiny_or_blank_image_is_not_verified_without_a_model_call(
    monkeypatch, fakes, data, problem
) -> None:
    _s3, bedrock, metering = fakes
    monkeypatch.setattr(index, "S3", FakeS3(data=data))
    result = index.handler(event(), None)
    assert result["Ok"] is True, result
    verification = result["Verification"]
    assert verification["Verdict"] == "not_visible"
    assert problem in verification["Explanation"]
    assert verification["Readable"] is False and verification["NoticeVisible"] is False
    assert verification["Replies"] == [] and verification["AnyObjection"] is False
    assert verification["Details"]["ModelId"] is None
    assert verification["VerifiedAt"]
    assert bedrock.calls == bedrock.transcriptions == [] and metering.records == []


@pytest.mark.parametrize("stop_reason", ["max_tokens", "content_filtered", "guardrail_intervened"])
def test_an_incomplete_model_answer_is_not_verified(fakes, stop_reason) -> None:
    _s3, bedrock, _metering = fakes
    bedrock.text = json.dumps(
        {
            "noticeVisible": True,
            "replies": [],
            "anyObjection": False,
            "confidence": 1,
        }
    )
    original = bedrock.converse

    def stopped(**kwargs):
        return {**original(**kwargs), "stopReason": stop_reason}

    bedrock.converse = stopped
    verification = index.handler(event(), None)["Verification"]
    assert verification["Verdict"] == "not_visible"
    assert verification["Readable"] is False


def test_the_notice_is_verified_only_when_the_images_transcript_holds_it(fakes) -> None:
    _s3, bedrock, _metering = fakes
    # The judging call says the notice is visible every time.
    bedrock.text = json.dumps(
        {"noticeVisible": True, "replies": [], "anyObjection": False, "confidence": 0.9}
    )
    for transcript in ("", "Meeting chat", "Morning all, the slides are in the shared folder"):
        bedrock.transcript = transcript
        verification = index.handler(event(), None)["Verification"]
        assert verification["Verdict"] == "not_visible", transcript
        assert verification["NoticeVisible"] is False and verification["NoticeMatches"] is False
    bedrock.transcript = "Meeting chat\nNotetaker\nReply I consent or I object"
    verification = index.handler(event(), None)["Verification"]
    assert verification["Verdict"] == "confirmed" and verification["NoticeVisible"] is True


def test_an_incomplete_transcription_is_not_verified(fakes) -> None:
    _s3, bedrock, _metering = fakes
    bedrock.text = json.dumps(
        {"noticeVisible": True, "replies": [], "anyObjection": False, "confidence": 0.9}
    )
    original = bedrock.converse

    def filtered(**kwargs):
        answer = original(**kwargs)
        if kwargs["messages"][0]["content"][1]["text"] == index.pure.TRANSCRIBE_PROMPT:
            return {**answer, "stopReason": "content_filtered"}
        return answer

    bedrock.converse = filtered
    assert index.handler(event(), None)["Verification"]["Verdict"] == "not_visible"


def test_a_model_failure_is_answered_as_a_message(monkeypatch, fakes) -> None:
    class Failing:
        def converse(self, **_kwargs):
            raise RuntimeError("throttled")

    monkeypatch.setattr(index, "BEDROCK", Failing())
    assert index.handler(event(), None) == {
        "Ok": False,
        "Message": "the evidence could not be checked just now; try again",
    }


def test_the_default_model_is_the_settings_default(fakes) -> None:
    _s3, bedrock, _metering = fakes
    index.handler(event(ModelId=None), None)
    assert bedrock.calls[0]["modelId"] == index.FALLBACK_MODEL_ID == "amazon.nova-lite-v1:0"


CAPTION_KEY = (
    "lma-consent-evidence/Weekly_sync_2026_11_02/2026-11-02T10-00-05-000Z-caption-a1b2c3.jpg"
)


def test_an_image_of_a_caption_line_is_checked_as_one(fakes) -> None:
    _s3, bedrock, _metering = fakes
    bedrock.text = json.dumps(
        {
            "replies": [{"name": "Bo Chen", "text": "LMA, I consent.", "decision": "consent"}],
            "anyObjection": False,
            "confidence": 0.9,
            "summary": "Bo Chen's caption line.",
        }
    )
    result = index.handler(
        event(
            S3Key=CAPTION_KEY,
            EventId="e1",
            RecordReplies=[
                {
                    "EventId": "e1",
                    "ParticipantName": "Bo Chen",
                    "Decision": "consent",
                    "Source": "voice",
                }
            ],
        ),
        None,
    )
    prompt = bedrock.calls[0]["messages"][0]["content"][1]["text"]
    assert "live captions" in prompt and "<notice>" not in prompt
    assert result["Verification"]["Verdict"] == "confirmed", result


def test_a_chat_image_is_still_checked_against_the_notice(fakes) -> None:
    _s3, bedrock, _metering = fakes
    index.handler(event(), None)
    prompt = bedrock.calls[0]["messages"][0]["content"][1]["text"]
    assert "<notice>" in prompt and "live captions" not in prompt


def test_a_transcript_cut_off_at_its_token_limit_keeps_what_it_read(fakes) -> None:
    _s3, bedrock, _metering = fakes
    bedrock.text = json.dumps(
        {"noticeVisible": True, "replies": [], "anyObjection": False, "confidence": 0.9}
    )
    original = bedrock.converse

    def cut(**kwargs):
        answer = original(**kwargs)
        if kwargs["messages"][0]["content"][1]["text"] == index.pure.TRANSCRIBE_PROMPT:
            assert kwargs["inferenceConfig"]["maxTokens"] == index.MAX_TRANSCRIPT_TOKENS
            return {**answer, "stopReason": "max_tokens"}
        return answer

    bedrock.converse = cut
    assert index.handler(event(), None)["Verification"]["Verdict"] == "confirmed"
