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
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


class FakeS3:
    def __init__(self, data=PNG, size=None, missing=False):
        self.data, self.size, self.missing = data, size, missing

    def head_object(self, Bucket, Key):  # noqa: N803
        if self.missing:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {"ContentLength": self.size if self.size is not None else len(self.data)}

    def get_object(self, Bucket, Key):  # noqa: N803
        return {"Body": io.BytesIO(self.data)}


class FakeBedrock:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "output": {"message": {"content": [{"text": self.text}]}},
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
        "noticeMatches": True,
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


def test_a_check_returns_the_verdict_and_meters_the_call(fakes) -> None:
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
        "InputTokens": 800,
        "OutputTokens": 120,
    }
    assert not {"ModelId", "Confidence", "Summary", "InputTokens", "OutputTokens"} & set(
        verification
    )
    image = bedrock.calls[0]["messages"][0]["content"][0]["image"]
    assert image["format"] == "png" and image["source"]["bytes"] == PNG
    assert metering.records == [
        (
            CALL_ID,
            "ConsentVerification",
            "bedrock/amazon.nova-lite-v1:0",
            {"inputTokens": 800, "outputTokens": 120, "requests": 1},
        )
    ]


def test_lmas_posted_messages_reach_the_prompt_and_are_not_replies(monkeypatch, fakes) -> None:
    posted = "Reply I consent or I object. Live Meeting Assistant reads replies in this chat."
    own = json.dumps(
        {
            "noticeVisible": True,
            "noticeMatches": True,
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


def test_a_message_under_the_vps_own_name_is_not_a_reply(monkeypatch, fakes) -> None:
    answer = json.dumps(
        {
            "noticeVisible": True,
            "noticeMatches": True,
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


def test_a_large_or_missing_or_unknown_image_is_refused(monkeypatch, fakes) -> None:
    monkeypatch.setattr(index, "S3", FakeS3(size=index.MAX_IMAGE_BYTES + 1))
    assert "larger" in index.handler(event(), None)["Message"]
    monkeypatch.setattr(index, "S3", FakeS3(missing=True))
    assert "could not be read" in index.handler(event(), None)["Message"]
    monkeypatch.setattr(index, "S3", FakeS3(data=b"%PDF-1.7"))
    assert "not a JPEG" in index.handler(event(), None)["Message"]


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
