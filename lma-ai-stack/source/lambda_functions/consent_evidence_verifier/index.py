#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Check one consent evidence screenshot with a vision model.

Invoked synchronously by the meeting consent resolver for
``verifyMeetingConsentEvidence``, which has already applied the caller's access
rule, read the meeting's consent record and found the evidence entry; it sends
the image's key and what the model needs to judge it, and stores what this
returns on the entry. This function reads and decodes the image, makes two
model calls on it (its text, then its reading against the record) unless the
image is rejected first, meters each call against the meeting, and returns the
parsed answer and verdict. It writes nothing to the meeting. See
docs/meeting-consent.md.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

import boto3
import pure
from botocore.config import Config
from botocore.exceptions import ClientError

# pylint: disable=import-error
from lma_config import resolve_model_id  # configuration layer
from lma_metering import MeteringWriter, bedrock_service, bedrock_usage  # configuration layer

# pylint: enable=import-error

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

RECORDINGS_BUCKET = os.environ.get("RECORDINGS_BUCKET", "")
EVIDENCE_PREFIX = os.environ.get("CONSENT_EVIDENCE_PREFIX", "lma-consent-evidence/")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION_OVERRIDE") or os.environ.get("AWS_REGION", "")
#: The model when the request names none: the Meeting Consent section's default.
FALLBACK_MODEL_ID = "amazon.nova-lite-v1:0"
#: Bedrock Converse refuses an image larger than this.
MAX_IMAGE_BYTES = 3_750_000
MAX_OUTPUT_TOKENS = 1500
#: The transcription call writes out every line of the image, which for a busy
#: chat panel runs longer than the JSON answer.
MAX_TRANSCRIPT_TOKENS = 2000

S3 = boto3.client("s3", config=Config(retries={"mode": "adaptive", "max_attempts": 3}))
BEDROCK = boto3.client(
    "bedrock-runtime",
    region_name=BEDROCK_REGION or None,
    # Each attempt waits up to 45 seconds for its whole answer (the calls are
    # not streamed); a throttled or timed-out attempt is retried while the
    # function's 80-second limit lasts, and a check still running at that limit
    # stores nothing and can be checked again.
    config=Config(
        connect_timeout=5, read_timeout=45, retries={"mode": "adaptive", "max_attempts": 50}
    ),
)
# Each model call of a check (two, or none for an image rejected before the
# model), billed to the meeting. Inert when METERING_TABLE_NAME is unset.
METERING = MeteringWriter(source="consent-evidence-verifier")


class VerificationError(Exception):
    """The evidence could not be checked; the message says why."""


def posixify_filename(filename: str) -> str:
    """The folder name producers use for a meeting; the same rule as meeting deletion."""
    name = re.sub(r"[^a-zA-Z0-9_.]", "_", filename)
    name = re.sub(r"^_+", "", name)
    return re.sub(r"_+$", "", name)


def key_in_folder(key: Any, folder: str) -> bool:
    """True when ``key`` names an object inside ``folder``, a prefix ending in "/".

    The rule is applied to the key's "/"-separated segments: every segment must
    be non-empty and neither "." nor "..". A meeting's folder name is its CallId
    made safe as a file name, which keeps dots, so a run of dots inside a
    segment is part of a name and is accepted. The same helper is copied into
    each function that checks such a key; lma-ai-stack/test/
    test_key_in_folder_copies_agree.py keeps the copies identical.
    """
    if not isinstance(key, str) or not folder.endswith("/") or not key.startswith(folder):
        return False
    return all(segment not in ("", ".", "..") for segment in key.split("/"))


def read_image(call_id: str, key: str) -> bytes:
    """The image, only from the meeting's own evidence folder."""
    folder = f"{EVIDENCE_PREFIX}{posixify_filename(call_id)}/"
    if not key_in_folder(key, folder):
        raise VerificationError("the evidence is not in this meeting's evidence folder")
    try:
        head = S3.head_object(Bucket=RECORDINGS_BUCKET, Key=key)
    except ClientError as error:
        raise VerificationError("the evidence image could not be read") from error
    if int(head.get("ContentLength") or 0) > MAX_IMAGE_BYTES:
        raise VerificationError("the evidence image is larger than the model accepts (3.75 MB)")
    return S3.get_object(Bucket=RECORDINGS_BUCKET, Key=key)["Body"].read()


def verify(event: Dict[str, Any]) -> Dict[str, Any]:
    """Check one image; the result in the shape stored as ``Verification``."""
    call_id = str(event.get("CallId") or "")
    if not call_id:
        raise VerificationError("no CallId")
    data = read_image(call_id, str(event.get("S3Key") or ""))
    # An image that does not decode, is too small to hold a line of text, or
    # is blank is judged not_visible without a model call: nothing in it can
    # confirm the record.
    problem = pure.inspect_image(data)
    if problem is not None:
        LOGGER.info("consent evidence of %s not sent to the model: %s", call_id, problem)
        return {
            **pure.unchecked_image(problem),
            "Details": {
                "ModelId": None,
                "Confidence": None,
                "Summary": None,
                "InputTokens": 0,
                "OutputTokens": 0,
            },
            "VerifiedAt": _now(),
        }
    image_format = pure.image_format(data)
    # The Meeting Consent section's model, run within the Amazon Bedrock Models
    # section's Model inference geography.
    model_id = resolve_model_id(event.get("ModelId") or FALLBACK_MODEL_ID, region=BEDROCK_REGION)
    participants = [str(p) for p in event.get("Participants") or []]
    # Listed participants whose consent was said aloud or entered in LMA.
    outside_chat = [str(p) for p in event.get("ConsentedOutsideChat") or []]
    # The texts LMA posted, so its own messages in the image are not read as replies.
    lma_messages = [str(m) for m in event.get("LmaMessages") or [] if m]
    # The names the VP that took the image goes by, for the same reason.
    own_names = pure.own_names_of(event.get("OwnNames") or [])
    # The replies the record held when the image was taken, which it is compared with.
    record_replies = [r for r in event.get("RecordReplies") or [] if isinstance(r, dict)]
    # An image of one line of the meeting's live captions (a reply said aloud),
    # told by the view the VP stored it under, or else of the chat.
    caption = pure.evidence_view(event.get("S3Key")) == pure.VIEW_CAPTION
    if caption:
        prompt = pure.build_caption_prompt(
            event.get("Mode"),
            participants,
            event.get("ConsentPhrases") or [],
            event.get("ObjectionPhrases") or [],
            own_names,
        )
    else:
        prompt = pure.build_prompt(
            event.get("NoticeText"),
            event.get("Mode"),
            participants,
            event.get("ConsentPhrases") or [],
            event.get("ObjectionPhrases") or [],
            lma_messages,
            outside_chat,
            own_names,
            event.get("SubjectReply"),
        )
    # Two calls on the same image. The first writes out the image's text with
    # nothing about the meeting in its prompt, so nothing in it can come from
    # the prompt; the notice, and each reply that confirms the record, must be
    # in it. The second reads the replies, with the meeting's context.
    transcript, first_usage = _converse(
        call_id,
        model_id,
        image_format,
        data,
        pure.TRANSCRIBE_PROMPT,
        MAX_TRANSCRIPT_TOKENS,
        # A transcript cut off at its token limit is still text read from the
        # image, up to where it stops; only the JSON answer must be whole.
        keep_partial=True,
    )
    text, second_usage = _converse(call_id, model_id, image_format, data, prompt, MAX_OUTPUT_TOKENS)
    usage = {
        unit: int(first_usage.get(unit) or 0) + int(second_usage.get(unit) or 0)
        for unit in ("inputTokens", "outputTokens")
    }
    parsed = pure.parse_answer(
        text, lma_messages, own_names, event.get("NoticeText"), transcript=transcript
    )
    subject = str(event.get("EventId") or "") or None
    consent_phrases = [str(p) for p in event.get("ConsentPhrases") or [] if p]
    objection_phrases = [str(p) for p in event.get("ObjectionPhrases") or [] if p]
    if caption:
        judged = pure.caption_verdict(
            parsed, record_replies, subject, consent_phrases, objection_phrases
        )
    else:
        parsed = pure.resolve_subject_sender(
            parsed,
            event.get("SubjectReply"),
            participants + [str(r.get("ParticipantName") or "") for r in record_replies],
        )
        judged = pure.verdict(
            parsed, record_replies, outside_chat, subject, consent_phrases, objection_phrases
        )
    # Sizes and the verdict, never the content: names and replies are meeting data.
    LOGGER.info(
        "verified consent evidence of %s (%s) with %s: readable=%s verdict=%s replies=%d",
        call_id,
        "caption" if caption else "chat",
        model_id,
        parsed["Readable"],
        judged["Verdict"],
        len(parsed["Replies"]),
    )
    # The verdict and its sentence first; how the model read the image, and
    # what the check cost, under Details.
    return {
        **judged,
        "Readable": parsed["Readable"],
        "NoticeVisible": parsed["NoticeVisible"],
        "NoticeMatches": parsed["NoticeMatches"],
        # ReadName (the letters an avatar showed) is for the check only.
        "Replies": [
            {key: value for key, value in reply.items() if key != "ReadName"}
            for reply in parsed["Replies"]
        ],
        "AnyObjection": parsed["AnyObjection"],
        "Details": {
            "ModelId": model_id,
            "Confidence": parsed["Confidence"],
            "Summary": parsed["Summary"],
            "InputTokens": int(usage.get("inputTokens") or 0),
            "OutputTokens": int(usage.get("outputTokens") or 0),
        },
        "VerifiedAt": _now(),
    }


def _now() -> str:
    """The current time as the record stores it (ISO 8601, milliseconds, Z)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _converse(  # pylint: disable=too-many-arguments
    call_id: str,
    model_id: str,
    image_format: str,
    data: bytes,
    prompt: str,
    max_tokens: int,
    keep_partial: bool = False,
) -> Tuple[str, Dict]:
    """One model call on the image, metered against the meeting: its text, and its usage.

    An answer cut off at the token limit, or replaced by a content filter or a
    guardrail, is not the model's reading of the image: its text is "", which
    confirms nothing. With ``keep_partial``, an answer cut off at the token
    limit (``max_tokens``) keeps the text written before the cut.
    """
    response = BEDROCK.converse(
        modelId=model_id,
        messages=[
            {
                "role": "user",
                "content": [
                    {"image": {"format": image_format, "source": {"bytes": data}}},
                    {"text": prompt},
                ],
            }
        ],
        inferenceConfig={"maxTokens": max_tokens, "temperature": 0},
    )
    usage = dict(response.get("usage") or {})
    METERING.record(
        call_id,
        "ConsentVerification",
        bedrock_service(model_id),
        bedrock_usage(usage),
        # Recorded against the region the model ran in when that is not the
        # stack's own. The stack sets the override to its own region today; the
        # comparison keeps metering right if it is ever pointed elsewhere.
        region=BEDROCK_REGION if BEDROCK_REGION != os.environ.get("AWS_REGION") else None,
    )
    stop_reason = response.get("stopReason")
    if stop_reason not in pure.COMPLETE_STOP_REASONS and not (
        keep_partial and stop_reason == "max_tokens"
    ):
        LOGGER.info("consent evidence model call stopped with %s", stop_reason)
        return "", usage
    text = "".join(
        block.get("text", "")
        for block in ((response.get("output") or {}).get("message") or {}).get("content") or []
    )
    return text, usage


def handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    """Entry point for the resolver's synchronous invoke.

    Answers ``{"Ok": true, "Verification": {...}}`` or ``{"Ok": false,
    "Message": ...}``; a model or S3 failure is reported as a message rather
    than raised, so the resolver can tell the caller what happened.
    """
    try:
        return {"Ok": True, "Verification": verify(event)}
    except VerificationError as error:
        LOGGER.info("consent evidence of %s not checked: %s", event.get("CallId"), error)
        return {"Ok": False, "Message": str(error)}
    except Exception:  # noqa: BLE001 - reported to the caller, see the docstring
        LOGGER.exception("consent evidence check of %s failed", event.get("CallId"))
        return {"Ok": False, "Message": "the evidence could not be checked just now; try again"}
