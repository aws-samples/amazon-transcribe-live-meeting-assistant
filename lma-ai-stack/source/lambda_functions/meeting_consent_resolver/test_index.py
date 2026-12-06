#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the meeting consent resolver.

The rules themselves are tested in the configuration layer
(lma_consent/test_rules.py). What is tested here is what a caller depends on:
who may do each thing, that a meeting's consent cannot be weakened past what
the deployment allows, that concurrent writes do not lose a reply, that the
answer carries what the subscription filter needs, and that evidence links
are signed only inside the meeting's own folder.

No AWS: the module's clients are built at import time and replaced here.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("EVENT_SOURCING_TABLE", "lma-call-events")
os.environ.setdefault("RECORDINGS_BUCKET", "lma-recordings")

HERE = Path(__file__).resolve().parent


def _load():
    """Import this directory's index.py under a name of its own."""
    sys.path.insert(0, str(HERE.parents[1] / "lambda_layers" / "configuration_layer"))
    spec = importlib.util.spec_from_file_location(
        "meeting_consent_resolver_index", HERE / "index.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load()

CALL_ID = "Weekly sync 2026-11-02"
OWNER = "owner@example.com"
SHARED = "shared@example.com"
OTHER = "other@example.com"
SER = TypeSerializer()
DES = TypeDeserializer()


def user(name: str, *, admin: bool = False) -> Dict[str, Any]:
    groups = ["Admin"] if admin else []
    return {"username": name, "claims": {"sub": f"sub-{name}", "cognito:groups": groups}}


# As AppSync passes an IAM identity: the username is the role id and session.
BACKEND = {
    "userArn": "arn:aws:sts::123456789012:assumed-role/VPTaskRole/session",
    "accountId": "1",
    "username": "AROAEXAMPLE:session",
}


class FakeDynamo:
    """The meeting row, with the version condition the resolver writes on."""

    def __init__(self) -> None:
        self.items: Dict[str, Dict[str, Any]] = {}
        self.conflicts = 0
        self.updates = 0

    def put_meeting(self, call_id: str = CALL_ID, **fields: Any) -> None:
        row = {"PK": f"c#{call_id}", "SK": f"c#{call_id}", "CallId": call_id, "Owner": OWNER}
        row.update(fields)
        self.items[call_id] = {k: SER.serialize(v) for k, v in row.items()}

    def consent(self, call_id: str = CALL_ID) -> Any:
        item = self.items[call_id]
        return index._plain(DES.deserialize(item["Consent"])) if "Consent" in item else None

    def get_item(self, TableName, Key, **_kwargs):  # noqa: N803
        call_id = Key["PK"]["S"][2:]
        item = self.items.get(call_id)
        return {"Item": dict(item)} if item else {}

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression, **kwargs):  # noqa: N803
        self.updates += 1
        call_id = Key["PK"]["S"][2:]
        item = self.items.get(call_id)
        failed = item is None
        if item is not None:
            if self.conflicts:
                self.conflicts -= 1
                failed = True
            elif "attribute_not_exists(#c)" in ConditionExpression:
                failed = "Consent" in item
            else:
                stored = DES.deserialize(item["Consent"]) if "Consent" in item else {}
                failed = (
                    str(stored.get("Version")) != kwargs["ExpressionAttributeValues"][":v"]["N"]
                )
        if failed:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}},
                "UpdateItem",
            )
        assert "ReturnValues" not in kwargs  # the answer is built from the row as read
        item["Consent"] = kwargs["ExpressionAttributeValues"][":c"]
        return {}


class FakeStore:
    def __init__(
        self, values=None, fail=False, retention=None, retention_fails=False, attachments=True
    ) -> None:
        self.values = values or {}
        self.fail = fail
        self.retention = retention or {}
        self.retention_fails = retention_fails
        self.attachments = attachments

    def get_section(self, name):
        assert name in ("meeting_consent", "retention", "virtual_participant")
        if name == "virtual_participant":
            return SimpleNamespace(values={"captureChatAttachments": self.attachments})
        if name == "retention":
            if self.retention_fails:
                raise ClientError({"Error": {"Code": "Throttling", "Message": "slow"}}, "GetItem")
            return SimpleNamespace(values=self.retention)
        if self.fail:
            raise ClientError({"Error": {"Code": "Throttling", "Message": "slow"}}, "GetItem")
        return SimpleNamespace(values=self.values)


class FakeS3:
    def generate_presigned_url(self, _operation, Params, ExpiresIn):  # noqa: N803
        return f"https://signed/{Params['Key']}?e={ExpiresIn}"


@pytest.fixture
def dynamo(monkeypatch):
    fake = FakeDynamo()
    fake.put_meeting(SharedWith=[SHARED])
    monkeypatch.setattr(index, "DYNAMODB", fake)
    monkeypatch.setattr(index, "S3", FakeS3())
    monkeypatch.setattr(index, "_STORE", FakeStore())
    return fake


def settings(monkeypatch, **values):
    monkeypatch.setattr(index, "_STORE", FakeStore(values))


def call(field, identity, **arguments):
    if field != "getMeetingConsent":
        arguments = {"input": {"CallId": CALL_ID, **arguments}}
    else:
        arguments = {"CallId": CALL_ID, **arguments}
    return index.handler(
        {"info": {"fieldName": field}, "arguments": arguments, "identity": identity}, None
    )


# ── reading ────────────────────────────────────────────────────────────────


def test_a_meeting_without_a_record_is_gated_by_the_deployment_mode(dynamo, monkeypatch) -> None:
    result = call("getMeetingConsent", user(OWNER))
    assert result["Consent"] is None and result["CaptureAllowed"] is True
    settings(monkeypatch, mode="opt_in")
    result = call("getMeetingConsent", user(SHARED))
    assert result["CaptureAllowed"] is False
    assert result["Settings"]["Mode"] == "opt_in"
    assert result["Settings"]["ConsentPhrases"][0] == "I consent"


def test_somebody_without_access_cannot_read_it(dynamo) -> None:
    with pytest.raises(index.ForbiddenError):
        call("getMeetingConsent", user(OTHER))


def test_an_unknown_meeting_is_refused_like_one_without_access(dynamo) -> None:
    with pytest.raises(index.ForbiddenError):
        index.handler(
            {
                "info": {"fieldName": "getMeetingConsent"},
                "arguments": {"CallId": "missing"},
                "identity": user(OTHER),
            },
            None,
        )


def defaults(identity):
    return index.handler(
        {"info": {"fieldName": "getMeetingConsentDefaults"}, "arguments": {}, "identity": identity},
        None,
    )


def test_the_defaults_are_read_by_any_signed_in_user_without_a_meeting(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="notify", consentRule="owner_attests", allowPerMeetingOverride=False)
    dynamo.items.clear()
    answer = defaults(user(OTHER))
    assert {k: v for k, v in answer.items() if k != "RetentionText"} == {
        "Mode": "notify",
        "Rule": "owner_attests",
        "AllowPerMeetingOverride": False,
    }


def test_the_defaults_carry_only_the_mode_rule_override_and_retention(dynamo) -> None:
    answer = defaults(user(OTHER))
    assert set(answer) == {"Mode", "Rule", "AllowPerMeetingOverride", "RetentionText"}
    assert (answer["Mode"], answer["Rule"], answer["AllowPerMeetingOverride"]) == (
        "off",
        "each_participant",
        True,
    )


#: The Retention section of the full record preset with the transcript deleted,
#: and the stack's periods at their defaults.
RETENTION_VALUES = {
    "transcriptDeletionAfterSummary": "after_15_minutes",
    "transcriptDeletionScope": "raw_content",
    "recordingDeletionAfterSummary": "off",
    "meetingRecordExpirationInDays": 90,
    "transcriptionExpirationInDays": 90,
}
RETENTION_SENTENCES = (
    "The transcript and the chat lines in it are deleted 15 minutes after the summary is written. "
    "The summary, the notes, the recordings, the shared files and the links shared in the chat are kept for 90 days, unless the meeting is deleted sooner."
)


def with_retention(monkeypatch, fails=False, **values):
    monkeypatch.setenv("AUDIO_RECORDING_EXPIRATION_IN_DAYS", "90")
    monkeypatch.setattr(
        index, "_STORE", FakeStore(values, retention=RETENTION_VALUES, retention_fails=fails)
    )


def test_the_defaults_and_settings_give_the_retention_sentences(dynamo, monkeypatch) -> None:
    """For the capture clients that fill a notice's {retention} themselves."""
    with_retention(monkeypatch, mode="opt_in")
    assert defaults(BACKEND)["RetentionText"] == RETENTION_SENTENCES
    assert defaults(user(OTHER))["RetentionText"] == RETENTION_SENTENCES
    settings_answer = call("getMeetingConsent", user(OWNER))["Settings"]
    assert settings_answer["RetentionText"] == RETENTION_SENTENCES


def test_unreadable_retention_settings_give_no_sentences(dynamo, monkeypatch) -> None:
    with_retention(monkeypatch, fails=True, mode="opt_in")
    assert defaults(user(OTHER))["RetentionText"] == ""


def test_starting_fills_the_notices_retention_placeholder(dynamo, monkeypatch) -> None:
    with_retention(
        monkeypatch,
        mode="opt_in",
        consentRule="owner_attests",
        optInNoticeText="{LMA_USER} would like to record {meeting}. {retention} Nothing yet.",
    )
    record = call("startMeetingConsent", BACKEND, LmaUser="Ana", MeetingName="Sync")["Consent"]
    assert (
        record["NoticeText"] == f"Ana would like to record Sync. {RETENTION_SENTENCES} Nothing yet."
    )


def test_a_notice_whose_retention_cannot_be_read_still_starts_without_the_placeholder(
    dynamo, monkeypatch
) -> None:
    with_retention(
        monkeypatch,
        fails=True,
        mode="notify",
        notifyNoticeText="{LMA_USER} records {meeting}. {retention} Object to stop it.",
    )
    record = call("startMeetingConsent", BACKEND, LmaUser="Ana", MeetingName="Sync")["Consent"]
    assert record["NoticeText"] == "Ana records Sync. Object to stop it."


def test_unreadable_settings_leave_the_defaults_unanswered(dynamo, monkeypatch) -> None:
    monkeypatch.setattr(index, "_STORE", FakeStore(fail=True))
    with pytest.raises(index.ConfigurationUnavailableError):
        defaults(user(OWNER))


def test_unreadable_settings_refuse_rather_than_default_to_off(dynamo, monkeypatch) -> None:
    monkeypatch.setattr(index, "_STORE", FakeStore(fail=True))
    with pytest.raises(index.ConfigurationUnavailableError):
        call("startMeetingConsent", BACKEND)
    assert dynamo.consent() is None


def test_a_verifier_model_no_longer_offered_is_read_as_the_default(dynamo, monkeypatch) -> None:
    settings(monkeypatch, verifierModelId="us.amazon.nova-premier-v1:0")
    result = call("getMeetingConsent", user(OWNER))
    assert result["Settings"]["VerifierModelId"] == "amazon.nova-lite-v1:0"
    settings(monkeypatch, verifierModelId="amazon.nova-pro-v1:0")
    result = call("getMeetingConsent", user(OWNER))
    assert result["Settings"]["VerifierModelId"] == "amazon.nova-pro-v1:0"


# ── starting ───────────────────────────────────────────────────────────────


def test_starting_uses_the_deployment_default_and_renders_the_notice(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="opt_in", consentRule="owner_attests")
    result = call("startMeetingConsent", BACKEND, LmaUser="Ana", MeetingName="Weekly sync")
    record = result["Consent"]
    assert (record["Mode"], record["Rule"], record["Status"]) == (
        "opt_in",
        "owner_attests",
        "pending",
    )
    assert record["CaptureAllowed"] is False
    assert record["NoticeText"].startswith("Ana would like to record")
    assert record["Version"] == 1 and record["StartedBy"] == "LMA"
    assert result["Owner"] == OWNER and result["SharedWith"] == [SHARED]


def test_a_meeting_recording_video_has_the_video_sentence_in_its_notice(
    dynamo, monkeypatch
) -> None:
    settings(monkeypatch, mode="notify", videoNoticeText="Video is recorded too.")
    record = call(
        "startMeetingConsent", BACKEND, LmaUser="Ana", MeetingName="Sync", IncludesVideo=True
    )["Consent"]
    assert record["NoticeText"].startswith("Ana is using Live Meeting Assistant")
    assert record["NoticeText"].endswith(" Video is recorded too.")


def test_a_meeting_without_video_has_no_video_sentence(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="notify")
    record = call("startMeetingConsent", BACKEND, LmaUser="Ana", IncludesVideo=False)["Consent"]
    assert "also recorded" not in record["NoticeText"]


def test_the_shipped_video_sentence_is_used_when_none_is_saved(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="opt_in", consentRule="owner_attests")
    record = call("startMeetingConsent", BACKEND, LmaUser="Ana", IncludesVideo=True)["Consent"]
    assert record["NoticeText"].endswith(
        "Video of the meeting, including shared screens and any visible camera feeds, "
        "is also recorded."
    )


def test_a_blank_video_sentence_is_the_shipped_one(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="notify", videoNoticeText="   ")
    record = call("startMeetingConsent", BACKEND, LmaUser="Ana", IncludesVideo=True)["Consent"]
    assert record["NoticeText"].endswith(index.consent.DEFAULT_SETTINGS["videoNoticeText"])


def test_a_long_notice_keeps_the_whole_video_sentence(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="notify", notifyNoticeText="x" * 2000, videoNoticeText="Video too.")
    record = call("startMeetingConsent", BACKEND, IncludesVideo=True)["Consent"]
    assert record["NoticeText"].endswith(" Video too.")
    assert len(record["NoticeText"]) <= index.consent.MAX_NOTICE_LENGTH


def test_a_shared_user_cannot_start_or_change_it(dynamo) -> None:
    with pytest.raises(index.ForbiddenError):
        call("startMeetingConsent", user(SHARED), Mode="off")


def test_without_overrides_a_meeting_cannot_use_less_consent(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="opt_in", allowPerMeetingOverride=False)
    with pytest.raises(index.BadRequestError, match="less consent"):
        call("startMeetingConsent", user(OWNER), Mode="notify")
    with pytest.raises(index.BadRequestError, match="own notice"):
        call("startMeetingConsent", user(OWNER), NoticeText="Hello")
    assert call("startMeetingConsent", user(OWNER))["Consent"]["Mode"] == "opt_in"


def test_with_overrides_a_meeting_may_choose_its_mode(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="opt_in")
    record = call(
        "startMeetingConsent", user(OWNER), Mode="notify", NoticeText="{LMA_USER} records"
    )["Consent"]
    assert (record["Mode"], record["Rule"], record["NoticeText"]) == (
        "notify",
        None,
        "The meeting organizer records",
    )


def test_starting_again_is_idempotent_but_cannot_switch_once_under_way(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")
    assert (
        call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")["Consent"][
            "Mode"
        ]
        == "opt_in"
    )
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="objection",
        Source="chat",
    )
    with pytest.raises(index.BadRequestError, match="already under way"):
        call("startMeetingConsent", BACKEND, Mode="off")


def test_writes_before_starting_are_refused(dynamo) -> None:
    with pytest.raises(index.BadRequestError, match="not been started"):
        call("recordMeetingConsentNotice", BACKEND, Channel="chat")


# ── the opt-in flow ────────────────────────────────────────────────────────


def test_opt_in_is_granted_when_the_notice_is_recorded_after_every_consent(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")
    call("setMeetingConsentParticipants", BACKEND, Participants=["Ana"])
    replied = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Ana",
        Decision="consent",
        Source="voice",
        Text="LMA, I consent",
    )["Consent"]
    assert (replied["Status"], replied["CaptureAllowed"]) == ("pending", False)
    noticed = call("recordMeetingConsentNotice", BACKEND, Channel="chat")["Consent"]
    assert (noticed["Status"], noticed["CaptureAllowed"]) == ("granted", True)


def test_each_participant_flow_end_to_end(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")
    call("recordMeetingConsentNotice", BACKEND, Channel="chat")
    call("setMeetingConsentParticipants", BACKEND, Participants=["Ana", " ana ", "Bo"])
    assert dynamo.consent()["Participants"] == ["Ana", "Bo"]
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Ana",
        Decision="consent",
        Source="chat",
        Text="I consent",
    )
    assert dynamo.consent()["CaptureAllowed"] is False
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="BO",
        Decision="consent",
        Source="voice",
    )
    assert (result["Consent"]["Status"], result["Consent"]["CaptureAllowed"]) == ("granted", True)
    assert call("getMeetingConsent", user(OWNER))["CaptureAllowed"] is True
    history = [(h["Status"], h["CaptureAllowed"]) for h in result["Consent"]["StatusHistory"]]
    assert history == [("pending", False), ("granted", True)]
    # Somebody who joins later withholds capture again.
    call("setMeetingConsentParticipants", BACKEND, Participants=["Ana", "Bo", "Cy"])
    assert dynamo.consent()["CaptureAllowed"] is False
    assert dynamo.consent()["ParticipantsSeen"] == ["Ana", "Bo", "Cy"]


LINE = {"SegmentId": "s2-vp-REMOTE-r1-g0-s4", "Channel": "REMOTE", "Speaker": "Bo Chen (spk_0)"}


def test_a_spoken_reply_is_stored_with_the_line_it_was_read_from(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo Chen",
        Decision="consent",
        Source="voice",
        SpeakerLink=LINE,
    )
    (event,) = result["Consent"]["Events"]
    assert event["SpeakerLink"] == {
        **LINE,
        "Basis": "same_segment",
        "LinkedAt": event["RecordedAt"],
        "LinkedBy": "LMA",
    }


@pytest.mark.parametrize(
    "identity, name, source",
    [
        # Only the capture client that wrote the line links a reply to it.
        (user(OWNER), "Bo Chen", "voice"),
        # A chat reply is not a line of speech.
        (BACKEND, "Bo Chen", "chat"),
        # The line is somebody else's.
        (BACKEND, "Ana Silva", "voice"),
    ],
)
def test_a_reply_whose_link_does_not_hold_is_recorded_without_it(
    dynamo, identity, name, source
) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    decision = "objection"
    result = call(
        "recordMeetingConsentEvent",
        identity,
        ParticipantName=name,
        Decision=decision,
        Source=source,
        SpeakerLink=LINE,
    )
    (event,) = result["Consent"]["Events"]
    assert event["ParticipantName"] == name and event["Decision"] == decision
    assert "SpeakerLink" not in event
    assert result["Consent"]["Status"] == "objected"


BY_ID = {
    "Basis": "platform_identity",
    "PlatformParticipantId": "8:acs:0000-bo",
    "Channel": "REMOTE",
    "Speaker": "Bo Chen (spk_0)",
}


def test_a_chat_reply_is_stored_with_its_sender_s_platform_link(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo (guest)",
        Decision="objection",
        Source="chat",
        SpeakerLink=BY_ID,
    )
    (event,) = result["Consent"]["Events"]
    assert event["SpeakerLink"] == {**BY_ID, "LinkedAt": event["RecordedAt"], "LinkedBy": "LMA"}


@pytest.mark.parametrize(
    "identity, source, link",
    [
        # Only the capture client links a reply.
        (user(OWNER), "chat", BY_ID),
        # A reply said aloud is not linked by a chat sender's id.
        (BACKEND, "voice", BY_ID),
        ({**BACKEND}, "chat", {**BY_ID, "PlatformParticipantId": ""}),
        ({**BACKEND}, "chat", {**BY_ID, "Basis": "display_name"}),
    ],
)
def test_a_chat_reply_whose_platform_link_does_not_hold_is_recorded_without_it(
    dynamo, identity, source, link
) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    result = call(
        "recordMeetingConsentEvent",
        identity,
        ParticipantName="Bo Chen",
        Decision="objection",
        Source=source,
        SpeakerLink=link,
    )
    (event,) = result["Consent"]["Events"]
    assert "SpeakerLink" not in event
    assert result["Consent"]["Status"] == "objected"


def test_no_platform_id_is_stored_once_the_transcript_is_deleted(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    dynamo.items[CALL_ID]["TranscriptDeletedAt"] = SER.serialize("2026-11-04T00:00:00Z")
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo Chen",
        Decision="objection",
        Source="chat",
        SpeakerLink=BY_ID,
    )
    (event,) = result["Consent"]["Events"]
    assert "SpeakerLink" not in event
    assert "8:acs:0000-bo" not in json.dumps(dynamo.consent())
    # A spoken reply's link holds no platform id, and is stored as before.
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo Chen",
        Decision="objection",
        Source="voice",
        SpeakerLink=LINE,
    )
    assert result["Consent"]["Events"][-1]["SpeakerLink"]["Basis"] == "same_segment"


def test_a_shared_user_cannot_change_who_is_present(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")
    with pytest.raises(index.ForbiddenError):
        call("setMeetingConsentParticipants", user(SHARED), Participants=[])


def test_a_shared_user_may_record_an_objection_but_not_consent(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    with pytest.raises(index.ForbiddenError):
        call("recordMeetingConsentEvent", user(SHARED), ParticipantName="Bo", Decision="consent")
    result = call(
        "recordMeetingConsentEvent",
        user(SHARED),
        ParticipantName="Bo",
        Decision="objection",
        Source="chat",
    )
    event = result["Consent"]["Events"][-1]
    assert (event["Source"], event["RecordedBy"]) == ("ui", SHARED)
    assert result["Consent"]["Status"] == "objected"


def test_a_backend_reply_names_where_it_was_read(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    with pytest.raises(index.BadRequestError, match="Source"):
        call(
            "recordMeetingConsentEvent",
            BACKEND,
            ParticipantName="Bo",
            Decision="consent",
            Source="ui",
        )


def test_only_the_owner_or_the_backend_attests(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="owner_attests")
    for identity in (user(SHARED), user("admin@example.com", admin=True)):
        with pytest.raises(index.ForbiddenError):
            call("attestMeetingConsent", identity, Method="verbal")
    with pytest.raises(index.BadRequestError, match="must name the meeting's owner"):
        call("attestMeetingConsent", BACKEND, Method="verbal", AttestedBy="Somebody else")
    result = call(
        "attestMeetingConsent", user(OWNER), Method="invite_terms", Statement="In the invite"
    )
    record = result["Consent"]
    assert record["Attestation"]["AttestedBy"] == OWNER
    assert record["Events"][-1]["Source"] == "attestation"
    # Opt-in is granted once the notice is recorded as posted, too.
    assert (record["Status"], record["CaptureAllowed"]) == ("pending", False)
    noticed = call("recordMeetingConsentNotice", BACKEND, Channel="invite")["Consent"]
    assert (noticed["Status"], noticed["CaptureAllowed"]) == ("granted", True)


def test_an_objection_after_the_attestation_stops_capture(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="owner_attests")
    relayed = call("attestMeetingConsent", BACKEND, Method="chat")
    assert relayed["Consent"]["Attestation"]["AttestedBy"] == OWNER
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="objection",
        Source="chat",
    )
    assert (result["Consent"]["Status"], result["Consent"]["CaptureAllowed"]) == ("objected", False)


# ── concurrency ────────────────────────────────────────────────────────────


def test_a_conflicting_write_is_retried_and_nothing_is_lost(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    dynamo.conflicts = 2
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="objection",
        Source="chat",
    )
    assert [e["ParticipantName"] for e in dynamo.consent()["Events"]] == ["Bo"]
    assert dynamo.consent()["Version"] == 2


def test_a_write_that_keeps_conflicting_is_reported(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    dynamo.conflicts = index.WRITE_ATTEMPTS
    with pytest.raises(index.ConflictError):
        call("recordMeetingConsentNotice", BACKEND, Channel="chat")


# ── evidence ───────────────────────────────────────────────────────────────


def test_evidence_is_added_by_the_backend_inside_the_meetings_folder(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    folder = "lma-consent-evidence/Weekly_sync_2026_11_02/"
    with pytest.raises(index.ForbiddenError):
        call("addMeetingConsentEvidence", user(OWNER), S3Key=f"{folder}a.jpg")
    for key in ("lma-video-keyframes/x.jpg", f"{folder}../other/a.jpg"):
        with pytest.raises(index.BadRequestError):
            call("addMeetingConsentEvidence", BACKEND, S3Key=key)
    call("addMeetingConsentEvidence", BACKEND, S3Key=f"{folder}chat.jpg", Note="chat panel")
    evidence = call("getMeetingConsent", user(SHARED))["Consent"]["Evidence"]
    assert evidence[0]["SignedUrl"] == f"https://signed/{folder}chat.jpg?e=3600"
    assert evidence[0]["Kind"] == "screenshot"


def test_a_stored_key_outside_the_folder_is_not_signed(dynamo) -> None:
    assert index.sign("lma-video-keyframes/x.jpg", CALL_ID) is None
    assert index.sign(None, CALL_ID) is None


def test_mutation_answers_carry_no_signed_links(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    folder = "lma-consent-evidence/Weekly_sync_2026_11_02/"
    result = call("addMeetingConsentEvidence", BACKEND, S3Key=f"{folder}chat.jpg")
    assert result["Consent"]["Evidence"][0]["SignedUrl"] is None


def test_an_unsupported_field_is_refused(dynamo) -> None:
    with pytest.raises(index.BadRequestError):
        index.handler(
            {"info": {"fieldName": "deleteCall"}, "arguments": {}, "identity": BACKEND}, None
        )


def test_starting_again_with_the_same_choice_writes_nothing(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    writes = dynamo.updates
    result = call("startMeetingConsent", BACKEND, Mode="notify")
    assert dynamo.updates == writes
    assert result["Consent"]["Version"] == 1


def test_evidence_also_holds_the_mode_in_place(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    call(
        "addMeetingConsentEvidence",
        BACKEND,
        S3Key="lma-consent-evidence/Weekly_sync_2026_11_02/a.jpg",
    )
    with pytest.raises(index.BadRequestError, match="already under way"):
        call("startMeetingConsent", BACKEND, Mode="off")


@pytest.mark.parametrize(
    "identity",
    [user(OWNER), user(OTHER, admin=True), user(SHARED)],
    ids=["owner", "admin", "shared"],
)
def test_only_a_backend_role_may_record_a_notice(dynamo, identity) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="owner_attests")
    writes = dynamo.updates
    with pytest.raises(index.ForbiddenError):
        call("recordMeetingConsentNotice", identity, Channel="chat")
    assert dynamo.updates == writes, "a refused notice writes nothing"
    record = dynamo.consent()
    assert not record.get("Notices") and not record.get("NoticePostedAt")


def test_a_signed_in_user_is_refused_before_the_meeting_is_read(dynamo, monkeypatch) -> None:
    def unread(_call_id):
        raise AssertionError("the meeting was read")

    monkeypatch.setattr(index, "read_meeting", unread)
    with pytest.raises(index.ForbiddenError):
        call("recordMeetingConsentNotice", user(OWNER), Channel="chat")


def test_a_backend_notice_is_recorded_at_the_time_of_the_request(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    result = call(
        "recordMeetingConsentNotice", BACKEND, Channel="chat", PostedAt="2020-01-01T00:00:00Z"
    )
    record = result["Consent"]
    (notice,) = record["Notices"]
    assert notice["PostedAt"] != "2020-01-01T00:00:00Z"
    assert notice["PostedAt"] >= "2026-01-01T00:00:00"
    assert record["NoticePostedAt"] == notice["PostedAt"]
    assert notice["PostedBy"] == index.BACKEND_ATTRIBUTION
    assert record["Status"] == "granted"


def test_a_restart_keeps_its_mode_after_the_settings_change(dynamo, monkeypatch) -> None:
    settings(monkeypatch, mode="notify")
    call("startMeetingConsent", BACKEND)
    call("recordMeetingConsentNotice", BACKEND, Channel="chat")
    writes = dynamo.updates
    settings(monkeypatch, mode="opt_in", consentRule="owner_attests")
    result = call("startMeetingConsent", BACKEND)
    assert result["Consent"]["Mode"] == "notify"
    assert dynamo.updates == writes


def test_changing_the_mode_before_anything_was_posted_keeps_the_history(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    call("setMeetingConsentParticipants", BACKEND, Participants=["Ana"])
    result = call("startMeetingConsent", user(OWNER), Mode="opt_in", Rule="each_participant")
    record = result["Consent"]
    assert (record["Mode"], record["Status"], record["CaptureAllowed"]) == (
        "opt_in",
        "pending",
        False,
    )
    assert record["Participants"] == ["Ana"] and record["StartedBy"] == "LMA"
    assert record["StatusHistory"][-1]["Reason"] == (
        f"the mode was changed to opt_in (each_participant) by {OWNER}"
    )
    assert [h["Status"] for h in record["StatusHistory"]] == ["pending", "pending"]


def test_a_started_record_is_read_without_the_settings(dynamo, monkeypatch) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    monkeypatch.setattr(index, "_STORE", FakeStore(fail=True))
    result = call("getMeetingConsent", user(OWNER))
    assert result["CaptureAllowed"] is True and result["Settings"] is None
    dynamo.put_meeting(SharedWith=[SHARED])
    with pytest.raises(index.ConfigurationUnavailableError):
        call("getMeetingConsent", user(OWNER))


def test_a_backend_write_is_attributed_to_lma_not_its_session(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    result = call("recordMeetingConsentNotice", BACKEND, Channel="chat")
    assert result["Consent"]["StartedBy"] == "LMA"
    assert result["Consent"]["Notices"][0]["PostedBy"] == "LMA"


def test_a_restart_needs_no_settings(dynamo, monkeypatch) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    monkeypatch.setattr(index, "_STORE", FakeStore(fail=True))
    assert call("startMeetingConsent", BACKEND)["Consent"]["Mode"] == "notify"
    with pytest.raises(index.ConfigurationUnavailableError):
        call("startMeetingConsent", BACKEND, Mode="opt_in")


def test_a_record_that_cannot_be_kept_within_its_budget_is_refused(dynamo, monkeypatch) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    monkeypatch.setattr(index.consent, "MAX_RECORD_BYTES", 10)
    monkeypatch.setattr(index.consent.fit_to_budget, "__defaults__", (10,))
    with pytest.raises(index.BadRequestError, match="would exceed"):
        call("recordMeetingConsentNotice", BACKEND, Channel="chat")


def test_a_restart_is_judged_alike_with_or_without_the_settings(dynamo, monkeypatch) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    writes = dynamo.updates
    # A rule named with a mode that takes none is ignored, whether or not the
    # settings can be read.
    assert call("startMeetingConsent", BACKEND, Mode="notify", Rule="owner_attests")
    monkeypatch.setattr(index, "_STORE", FakeStore(fail=True))
    assert call("startMeetingConsent", BACKEND, Mode="notify", Rule="owner_attests")
    assert dynamo.updates == writes


# ── checking evidence ──────────────────────────────────────────────────────

FOLDER = "lma-consent-evidence/Weekly_sync_2026_11_02/"


class FakeLambda:
    def __init__(self, answer=None, function_error=False):
        self.answer = answer
        self.function_error = function_error
        self.payloads = []

    def invoke(self, FunctionName, Payload):  # noqa: N803
        self.payloads.append(json.loads(Payload))
        response = {"Payload": io.BytesIO(json.dumps(self.answer).encode())}
        if self.function_error:
            response["FunctionError"] = "Unhandled"
        return response


class DeletingS3(FakeS3):
    def __init__(self, fail=False):
        self.deleted = []
        self.fail = fail

    def delete_object(self, Bucket, Key):  # noqa: N803
        if self.fail:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DeleteObject")
        self.deleted.append(Key)


VERIFIED = {
    "Ok": True,
    "Verification": {
        "Verdict": "contradicts",
        "Explanation": "The screenshot shows an objection from Bo that the record does not hold.",
        "LatestReplyApplied": False,
        "MissingParticipants": [],
        "Readable": True,
        "NoticeVisible": True,
        "NoticeMatches": True,
        "Replies": [{"Name": "Bo", "Text": "I object", "Decision": "objection"}],
        "AnyObjection": True,
        "Details": {
            "ModelId": "amazon.nova-lite-v1:0",
            "Confidence": 0.9,
            "Summary": "Bo objects.",
            "InputTokens": 800,
            "OutputTokens": 120,
        },
        "VerifiedAt": "2026-11-02T10:02:00.000Z",
    },
}


def evidence_meeting(monkeypatch, verifier, **settings_values):
    settings(monkeypatch, **settings_values)
    monkeypatch.setattr(index, "LAMBDA", verifier)
    monkeypatch.setattr(index, "VERIFIER_FUNCTION", "verifier")
    call("startMeetingConsent", BACKEND, Mode="notify")
    call("setMeetingConsentParticipants", BACKEND, Participants=["Bo"])
    result = call("addMeetingConsentEvidence", BACKEND, S3Key=f"{FOLDER}chat.jpg")
    return result["Consent"]["Evidence"][0]["EvidenceId"]


def test_a_check_is_stored_on_the_evidence_and_leaves_the_status(dynamo, monkeypatch) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_id = evidence_meeting(monkeypatch, verifier)
    result = call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=evidence_id)
    entry = result["Consent"]["Evidence"][0]
    assert entry["Verification"]["Verdict"] == "contradicts"
    assert entry["Verification"]["Details"]["Confidence"] == 0.9
    assert entry["Verification"]["VerifiedBy"] == OWNER
    # Supporting evidence only: the replies recorded decide the status.
    assert result["Consent"]["Status"] == "pending"
    sent = verifier.payloads[0]
    assert sent["S3Key"] == f"{FOLDER}chat.jpg"
    assert sent["Participants"] == ["Bo"]
    assert sent["ModelId"] == "amazon.nova-lite-v1:0"
    assert sent["ObjectionPhrases"][0] == "I object"
    assert sent["LmaMessages"] == []
    assert sent["ConsentedOutsideChat"] == []


def test_a_check_is_sent_the_participants_who_consented_outside_the_chat(
    dynamo, monkeypatch
) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_id = evidence_meeting(monkeypatch, verifier)
    call("setMeetingConsentParticipants", BACKEND, Participants=["Ana", "Bo"])
    for name, source in (("Ana", "chat"), ("Bo", "voice")):
        call(
            "recordMeetingConsentEvent",
            BACKEND,
            ParticipantName=name,
            Decision="consent",
            Source=source,
        )
    call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=evidence_id)
    assert verifier.payloads[0]["Participants"] == ["Ana", "Bo"]
    assert verifier.payloads[0]["ConsentedOutsideChat"] == ["Bo"]


def test_a_check_is_sent_the_notices_as_posted(dynamo, monkeypatch) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_id = evidence_meeting(monkeypatch, verifier)
    posted = "The notice as it went to the chat, with a line LMA added."
    call("recordMeetingConsentNotice", BACKEND, Channel="chat", Text=posted)
    call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=evidence_id)
    assert verifier.payloads[0]["LmaMessages"] == [posted]


def test_evidence_names_its_event_only_when_the_record_holds_it(dynamo, monkeypatch) -> None:
    evidence_meeting(monkeypatch, FakeLambda(VERIFIED))
    record = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="objection",
        Source="chat",
    )["Consent"]
    event_id = record["Events"][-1]["EventId"]
    for given in (event_id, "not-an-event"):
        call(
            "addMeetingConsentEvidence",
            BACKEND,
            S3Key=f"{FOLDER}chat-{given}.jpg",
            EventId=given,
            OwnNames=["LMA - Ana", "  ", 7, "Notetaker", "LMA - Ana"],
        )
    linked, unlinked = dynamo.consent()["Evidence"][1:]
    assert linked["EventId"] == event_id
    assert "EventId" not in unlinked
    assert linked["OwnNames"] == ["LMA - Ana", "Notetaker"]


REPLY_MESSAGE = {
    "Sender": "Bo",
    "Text": "LMA, I consent",
    "MessageId": "m-7",
    "PlatformTime": "4:17 AM",
    "ReceivedAt": "2026-12-04T04:17:11.004Z",
    "SnippetSource": "page",
    "SnippetSha256": "a" * 64,
    "SnippetLength": 120,
    "Snippet": '<div data-message-id="m-7">Bo LMA, I consent</div>',
}


def test_a_reply_image_keeps_its_message_and_the_check_looks_for_that_reply(
    dynamo, monkeypatch
) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_meeting(monkeypatch, verifier)
    record = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="consent",
        Source="chat",
    )["Consent"]
    event_id = record["Events"][-1]["EventId"]
    added = call(
        "addMeetingConsentEvidence",
        BACKEND,
        S3Key=f"{FOLDER}reply-bo.jpg",
        EventId=event_id,
        ChatMessage={**REPLY_MESSAGE, "Snippet": "x" * 5000},
    )["Consent"]["Evidence"][-1]
    stored = dynamo.consent()["Evidence"][-1]
    assert stored["ChatMessage"]["Sender"] == "Bo"
    assert stored["ChatMessage"]["MessageId"] == "m-7"
    assert stored["ChatMessage"]["PlatformTime"] == "4:17 AM"
    assert len(stored["ChatMessage"]["Snippet"]) == index.MAX_SNIPPET_LENGTH
    call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=added["EvidenceId"])
    assert verifier.payloads[-1]["SubjectReply"] == {"Sender": "Bo", "Text": "LMA, I consent"}
    assert verifier.payloads[-1]["EventId"] == event_id


def test_a_reply_image_added_once_the_transcript_is_deleted_keeps_no_element_or_id(
    dynamo, monkeypatch
) -> None:
    evidence_meeting(monkeypatch, FakeLambda(VERIFIED))
    dynamo.items[CALL_ID]["TranscriptDeletedAt"] = SER.serialize("2026-11-04T00:00:00Z")
    call(
        "addMeetingConsentEvidence",
        BACKEND,
        S3Key=f"{FOLDER}reply-bo.jpg",
        ChatMessage=REPLY_MESSAGE,
    )
    message = dynamo.consent()["Evidence"][-1]["ChatMessage"]
    assert not {"Snippet", "MessageId"} & set(message)
    assert message["SnippetSha256"] == "a" * 64
    assert message["Sender"] == "Bo" and message["Text"] == "LMA, I consent"


def test_an_image_without_a_message_asks_the_check_for_no_single_reply(dynamo, monkeypatch) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_meeting(monkeypatch, verifier)
    added = call("addMeetingConsentEvidence", BACKEND, S3Key=f"{FOLDER}grant.jpg")["Consent"][
        "Evidence"
    ][-1]
    assert "ChatMessage" not in dynamo.consent()["Evidence"][-1]
    call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=added["EvidenceId"])
    assert verifier.payloads[-1]["SubjectReply"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"Sender": ""},
        {"ReceivedAt": "yesterday"},
        {"SnippetSource": "screen"},
        {"SnippetSha256": "not-a-hash"},
        {"SnippetLength": index.MAX_HASHED_LENGTH + 1},
        {"SnippetLength": True},
        {"Snippet": 7},
    ],
)
def test_a_malformed_reply_message_is_refused(dynamo, monkeypatch, change) -> None:
    evidence_meeting(monkeypatch, FakeLambda(VERIFIED))
    with pytest.raises(index.BadRequestError):
        call(
            "addMeetingConsentEvidence",
            BACKEND,
            S3Key=f"{FOLDER}reply.jpg",
            ChatMessage={**REPLY_MESSAGE, **change},
        )


def test_a_reply_message_whose_element_was_not_found_keeps_no_snippet(dynamo, monkeypatch) -> None:
    evidence_meeting(monkeypatch, FakeLambda(VERIFIED))
    call(
        "addMeetingConsentEvidence",
        BACKEND,
        S3Key=f"{FOLDER}reply.jpg",
        ChatMessage={**REPLY_MESSAGE, "SnippetSource": "none"},
    )
    message = dynamo.consent()["Evidence"][-1]["ChatMessage"]
    assert message["SnippetSource"] == "none"
    assert not {"Snippet", "SnippetSha256", "SnippetLength"} & set(message)


def test_a_check_compares_the_image_with_the_record_when_it_was_taken(dynamo, monkeypatch) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_meeting(monkeypatch, verifier)
    call("setMeetingConsentParticipants", BACKEND, Participants=["Ana", "Bo"])
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Ana",
        Decision="consent",
        Source="chat",
    )
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="consent",
        Source="voice",
        Text="LMA, I consent",
    )
    early = call(
        "addMeetingConsentEvidence",
        BACKEND,
        S3Key=f"{FOLDER}early.jpg",
        CapturedAt="2020-01-01T00:00:00.000Z",
    )["Consent"]["Evidence"][-1]["EvidenceId"]
    late = call(
        "addMeetingConsentEvidence",
        BACKEND,
        S3Key=f"{FOLDER}late.jpg",
        CapturedAt="2099-01-01T00:00:00.000Z",
        OwnNames=["Notetaker"],
    )["Consent"]["Evidence"][-1]["EvidenceId"]
    call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=early)
    call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=late)
    before, after = verifier.payloads
    # Taken before any reply: nothing on the record to compare with.
    assert before["RecordReplies"] == [] and before["ConsentedOutsideChat"] == []
    assert before["OwnNames"] == []
    # Taken after both: who, what and how of each, never the words.
    events = dynamo.consent()["Events"]
    assert after["RecordReplies"] == [
        {
            "EventId": events[0]["EventId"],
            "ParticipantName": "Ana",
            "Decision": "consent",
            "Source": "chat",
        },
        {
            "EventId": events[1]["EventId"],
            "ParticipantName": "Bo",
            "Decision": "consent",
            "Source": "voice",
        },
    ]
    assert after["ConsentedOutsideChat"] == ["Bo"]
    assert after["OwnNames"] == ["Notetaker"]
    assert after["EventId"] is None


def test_a_check_is_sent_the_event_its_image_was_taken_for(dynamo, monkeypatch) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_meeting(monkeypatch, verifier)
    record = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo",
        Decision="objection",
        Source="chat",
    )["Consent"]
    event_id = record["Events"][-1]["EventId"]
    evidence_id = call(
        "addMeetingConsentEvidence", BACKEND, S3Key=f"{FOLDER}objection.jpg", EventId=event_id
    )["Consent"]["Evidence"][-1]["EvidenceId"]
    call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=evidence_id)
    assert verifier.payloads[0]["EventId"] == event_id


@pytest.mark.parametrize(
    "event,captured,kept",
    [
        ({"RecordedAt": "2026-11-02T10:00:04.000Z"}, "2026-11-02T10:00:00.000Z", True),
        ({"RecordedAt": "2026-11-02T10:00:06.000Z"}, "2026-11-02T10:00:00.000Z", False),
        ({"OccurredAt": "2026-11-02T10:00:06+00:00"}, "2026-11-02T10:00:00Z", False),
        ({"RecordedAt": "not a time"}, "2026-11-02T10:00:00.000Z", True),
        ({"RecordedAt": "2026-11-02T10:00:06.000Z"}, None, True),
    ],
)
def test_the_events_when_captured_allow_a_few_seconds_of_clock_skew(event, captured, kept) -> None:
    record = {"Events": [{"EventId": "e", **event}]}
    found = index.events_when_captured(record, {"CapturedAt": captured})
    assert bool(found) is kept


@pytest.mark.parametrize(
    "verifier",
    [
        FakeLambda({"Ok": False, "Message": "the evidence image could not be read"}),
        FakeLambda({"errorMessage": "boom"}, function_error=True),
    ],
)
def test_a_failed_check_is_reported_and_nothing_is_written(dynamo, monkeypatch, verifier) -> None:
    evidence_id = evidence_meeting(monkeypatch, verifier)
    version = dynamo.consent()["Version"]
    with pytest.raises(index.VerificationFailedError):
        call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId=evidence_id)
    assert dynamo.consent()["Version"] == version


def test_somebody_without_access_cannot_run_a_check(dynamo, monkeypatch) -> None:
    verifier = FakeLambda(VERIFIED)
    evidence_id = evidence_meeting(monkeypatch, verifier)
    for identity in (user(OTHER), user(SHARED)):
        with pytest.raises(index.ForbiddenError):
            call("verifyMeetingConsentEvidence", identity, EvidenceId=evidence_id)
    assert verifier.payloads == []


def test_an_unknown_evidence_id_is_refused(dynamo, monkeypatch) -> None:
    evidence_meeting(monkeypatch, FakeLambda(VERIFIED))
    with pytest.raises(index.BadRequestError, match="no evidence"):
        call("verifyMeetingConsentEvidence", user(OWNER), EvidenceId="nope")


def test_without_keeping_screenshots_the_image_is_deleted_after_its_check(
    dynamo, monkeypatch
) -> None:
    s3 = DeletingS3()
    monkeypatch.setattr(index, "S3", s3)
    evidence_id = evidence_meeting(monkeypatch, FakeLambda(VERIFIED), keepEvidenceScreenshots=False)
    result = call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=evidence_id)
    assert s3.deleted == [f"{FOLDER}chat.jpg"]
    entry = result["Consent"]["Evidence"][0]
    assert entry["ImageDeletedAt"] and entry["Verification"]["Verdict"] == "contradicts"
    assert call("getMeetingConsent", user(OWNER))["Consent"]["Evidence"][0]["SignedUrl"] is None
    with pytest.raises(index.BadRequestError, match="deleted"):
        call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=evidence_id)


def test_a_failed_deletion_keeps_the_stored_check(dynamo, monkeypatch) -> None:
    monkeypatch.setattr(index, "S3", DeletingS3(fail=True))
    evidence_id = evidence_meeting(monkeypatch, FakeLambda(VERIFIED), keepEvidenceScreenshots=False)
    result = call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=evidence_id)
    entry = result["Consent"]["Evidence"][0]
    assert entry["Verification"]["Verdict"] == "contradicts"
    assert not entry.get("ImageDeletedAt")


def test_the_settings_name_the_verifier_model(dynamo) -> None:
    out = call("getMeetingConsent", user(OWNER))["Settings"]
    assert out["VerifierModelId"] == "amazon.nova-lite-v1:0"
    assert out["KeepEvidenceScreenshots"] is True


def test_an_invalid_mode_is_refused_alike_without_the_settings(dynamo, monkeypatch) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    monkeypatch.setattr(index, "_STORE", FakeStore(fail=True))
    with pytest.raises(index.BadRequestError, match="Mode must be one of"):
        call("startMeetingConsent", BACKEND, Mode="foo")


def test_a_deleted_image_whose_mark_cannot_be_written_still_answers(dynamo, monkeypatch) -> None:
    s3 = DeletingS3()
    monkeypatch.setattr(index, "S3", s3)
    evidence_id = evidence_meeting(monkeypatch, FakeLambda(VERIFIED), keepEvidenceScreenshots=False)
    real = index.write_consent
    calls = []

    def flaky(caller, call_id, change):
        calls.append(change.__name__)
        if change.__name__ == "mark_deleted":
            raise index.ConflictError("busy")
        return real(caller, call_id, change)

    monkeypatch.setattr(index, "write_consent", flaky)
    result = call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=evidence_id)
    assert calls == ["store", "mark_deleted"] and s3.deleted
    assert result["Consent"]["Evidence"][0]["Verification"]["Verdict"] == "contradicts"


# ── a meeting name with dots ────────────────────────────────────────────────

# A meeting name with a run of dots: its folder name keeps them.
DOTTED_CALL_ID = (
    "Review all the LMA new features and UI changes.. prep to release-2026-11-09-15-58-36-076"
)
DOTTED_FOLDER = (
    "lma-consent-evidence/"
    "Review_all_the_LMA_new_features_and_UI_changes.._prep_to_release_2026_11_09_15_58_36_076/"
)
OUTSIDE_DOTTED_FOLDER = [
    f"{DOTTED_FOLDER}../Another_meeting/chat.jpg",
    f"{DOTTED_FOLDER}a/../../lma-audio-recordings/x.wav",
    f"{DOTTED_FOLDER}./chat.jpg",
    f"{DOTTED_FOLDER}a//chat.jpg",
    DOTTED_FOLDER,
    "lma-consent-evidence/Another_meeting/chat.jpg",
    DOTTED_FOLDER.rstrip("/") + ".jpg",
]


@pytest.fixture
def dotted(dynamo, monkeypatch):
    """The dynamo fixture, with the meeting the calls name being DOTTED_CALL_ID."""
    dynamo.put_meeting(DOTTED_CALL_ID, SharedWith=[SHARED])
    monkeypatch.setattr(sys.modules[__name__], "CALL_ID", DOTTED_CALL_ID)
    return dynamo


def test_a_meeting_name_with_dots_has_its_evidence_added_and_signed(dotted) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    call("addMeetingConsentEvidence", BACKEND, S3Key=f"{DOTTED_FOLDER}chat.jpg")
    evidence = call("getMeetingConsent", user(SHARED))["Consent"]["Evidence"]
    assert evidence[0]["SignedUrl"] == f"https://signed/{DOTTED_FOLDER}chat.jpg?e=3600"
    assert index.sign(f"{DOTTED_FOLDER}chat.jpg", DOTTED_CALL_ID) is not None


@pytest.mark.parametrize("key", OUTSIDE_DOTTED_FOLDER)
def test_a_meeting_name_with_dots_still_has_only_keys_inside_its_folder_added(dotted, key) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    with pytest.raises(index.BadRequestError):
        call("addMeetingConsentEvidence", BACKEND, S3Key=key)
    assert index.sign(key, DOTTED_CALL_ID) is None


def test_a_meeting_name_with_dots_has_its_checked_image_deleted(dotted, monkeypatch) -> None:
    s3 = DeletingS3()
    monkeypatch.setattr(index, "S3", s3)
    settings(monkeypatch, keepEvidenceScreenshots=False)
    monkeypatch.setattr(index, "LAMBDA", FakeLambda(VERIFIED))
    monkeypatch.setattr(index, "VERIFIER_FUNCTION", "verifier")
    call("startMeetingConsent", BACKEND, Mode="notify")
    added = call("addMeetingConsentEvidence", BACKEND, S3Key=f"{DOTTED_FOLDER}chat.jpg")
    evidence_id = added["Consent"]["Evidence"][0]["EvidenceId"]
    call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=evidence_id)
    assert s3.deleted == [f"{DOTTED_FOLDER}chat.jpg"]


@pytest.mark.parametrize("key", OUTSIDE_DOTTED_FOLDER)
def test_a_meeting_name_with_dots_has_no_image_outside_its_folder_deleted(
    dotted, monkeypatch, key
) -> None:
    s3 = DeletingS3()
    monkeypatch.setattr(index, "S3", s3)
    settings(monkeypatch, keepEvidenceScreenshots=False)
    monkeypatch.setattr(index, "LAMBDA", FakeLambda(VERIFIED))
    monkeypatch.setattr(index, "VERIFIER_FUNCTION", "verifier")
    call("startMeetingConsent", BACKEND, Mode="notify")
    added = call("addMeetingConsentEvidence", BACKEND, S3Key=f"{DOTTED_FOLDER}chat.jpg")
    evidence_id = added["Consent"]["Evidence"][0]["EvidenceId"]
    # A stored entry whose key is not the one that was accepted when it was added.
    consent = dotted.consent(DOTTED_CALL_ID)
    consent["Evidence"][0]["S3Key"] = key
    dotted.items[DOTTED_CALL_ID]["Consent"] = SER.serialize(index._dynamo(consent))
    call("verifyMeetingConsentEvidence", BACKEND, EvidenceId=evidence_id)
    assert s3.deleted == []


def test_the_retention_sentences_name_shared_files_only_when_chat_attachments_are_captured(
    monkeypatch,
):
    retention = {
        "transcriptDeletionAfterSummary": "after_15_minutes",
        "transcriptDeletionScope": "raw_content",
        "recordingDeletionAfterSummary": "off",
        "meetingRecordExpirationInDays": 90,
        "transcriptionExpirationInDays": 90,
    }
    monkeypatch.setenv("AUDIO_RECORDING_EXPIRATION_IN_DAYS", "90")
    monkeypatch.setattr(index, "_STORE", FakeStore(retention=retention, attachments=True))
    assert "the shared files" in index.retention_text()
    monkeypatch.setattr(index, "_STORE", FakeStore(retention=retention, attachments=False))
    assert "shared files" not in index.retention_text()


# ── what heard a spoken reply ─────────────────────────────────────────────


def test_a_spoken_reply_is_stored_with_the_signals_that_heard_it(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo Chen",
        Decision="objection",
        Source="voice",
        Signals=["captions", "something else", "captions"],
    )
    (event,) = result["Consent"]["Events"]
    assert event["Signals"] == ["captions"]


@pytest.mark.parametrize(
    "identity, source",
    [
        # A signed-in user's entry is the page's, heard by nothing.
        (user(OWNER), "voice"),
        # A chat reply is not heard.
        (BACKEND, "chat"),
    ],
)
def test_signals_are_kept_only_for_a_spoken_reply_from_the_backend(
    dynamo, identity, source
) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    result = call(
        "recordMeetingConsentEvent",
        identity,
        ParticipantName="Bo Chen",
        Decision="objection",
        Source=source,
        Signals=["listening"],
    )
    assert "Signals" not in result["Consent"]["Events"][-1]


def _spoken(signals, name="Bo Chen", decision="consent"):
    return call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName=name,
        Decision=decision,
        Source="voice",
        Signals=signals,
    )


def test_a_second_signal_is_added_to_the_reply_it_confirms_instead_of_recording_another(
    dynamo,
) -> None:
    call("startMeetingConsent", BACKEND, Mode="opt_in", Rule="each_participant")
    (first,) = _spoken(["captions"])["Consent"]["Events"]
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="bo  chen",
        Decision="consent",
        Source="voice",
        Signals=["listening"],
        ConfirmsEventId=first["EventId"],
    )
    (event,) = result["Consent"]["Events"]
    assert event["EventId"] == first["EventId"]
    assert event["Signals"] == ["listening", "captions"]
    assert event["RecordedAt"] == first["RecordedAt"]


@pytest.mark.parametrize(
    "name, decision",
    [("Ana Silva", "consent"), ("Bo Chen", "objection")],
)
def test_signals_for_a_reply_that_does_not_match_write_nothing(dynamo, name, decision) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    (first,) = _spoken(["listening"])["Consent"]["Events"]
    writes = dynamo.updates
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName=name,
        Decision=decision,
        Source="voice",
        Signals=["captions"],
        ConfirmsEventId=first["EventId"],
    )
    assert dynamo.updates == writes
    (event,) = result["Consent"]["Events"]
    assert event["Signals"] == ["listening"]


def test_signals_already_on_the_reply_write_nothing(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    (first,) = _spoken(["listening", "captions"])["Consent"]["Events"]
    writes = dynamo.updates
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Bo Chen",
        Decision="consent",
        Source="voice",
        Signals=["captions"],
        ConfirmsEventId=first["EventId"],
    )
    assert dynamo.updates == writes


def test_a_reply_the_captions_name_differently_is_recorded_for_the_captions_participant(
    dynamo,
) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    first = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Dana Ruiz",
        Decision="objection",
        Source="voice",
        Signals=["listening"],
        SpeakerLink=LINE | {"Speaker": "Dana Ruiz (spk_0)"},
    )["Consent"]["Events"][0]
    result = call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Sam Okafor",
        Decision="objection",
        Source="voice",
        Signals=["captions"],
        ConfirmsEventId=first["EventId"],
        ListeningSpeakerDiffered=True,
    )
    (event,) = result["Consent"]["Events"]
    assert (event["EventId"], event["ParticipantName"]) == (first["EventId"], "Sam Okafor")
    assert event["Signals"] == ["listening", "captions"]
    assert event["ListeningSpeakerDiffered"] is True
    assert "SpeakerLink" not in event, "the listening's line is not Sam's"
    assert result["Consent"]["Status"] == "objected"


def test_a_reply_is_renamed_only_with_the_captions_and_the_disagreement_named(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    (first,) = _spoken(["listening"], name="Dana Ruiz")["Consent"]["Events"]
    writes = dynamo.updates
    for signals, differed in ((["listening"], True), (["captions"], False)):
        call(
            "recordMeetingConsentEvent",
            BACKEND,
            ParticipantName="Sam Okafor",
            Decision="consent",
            Source="voice",
            Signals=signals,
            ConfirmsEventId=first["EventId"],
            ListeningSpeakerDiffered=differed,
        )
    assert dynamo.updates == writes
    assert dynamo.consent()["Events"][0]["ParticipantName"] == "Dana Ruiz"


def test_a_reply_the_captions_recorded_is_never_moved_by_the_listening_signal(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    (first,) = _spoken(["captions"], name="Sam Okafor")["Consent"]["Events"]
    call(
        "recordMeetingConsentEvent",
        BACKEND,
        ParticipantName="Dana Ruiz",
        Decision="consent",
        Source="voice",
        Signals=["listening"],
        ConfirmsEventId=first["EventId"],
        ListeningSpeakerDiffered=True,
    )
    assert dynamo.consent()["Events"][0]["ParticipantName"] == "Sam Okafor"


def test_a_signed_in_user_cannot_add_signals_to_a_reply(dynamo) -> None:
    call("startMeetingConsent", BACKEND, Mode="notify")
    (first,) = _spoken(["listening"])["Consent"]["Events"]
    result = call(
        "recordMeetingConsentEvent",
        user(OWNER),
        ParticipantName="Bo Chen",
        Decision="objection",
        Signals=["captions"],
        ConfirmsEventId=first["EventId"],
    )
    events = result["Consent"]["Events"]
    assert [e.get("Signals") for e in events] == [["listening"], None]
    assert events[-1]["Source"] == "ui"


def test_the_event_an_image_was_taken_for_is_compared_however_late_it_was_recorded() -> None:
    record = {
        "Events": [
            {"EventId": "e1", "RecordedAt": "2026-11-02T10:00:09.000Z"},
            {"EventId": "e2", "RecordedAt": "2026-11-02T10:00:09.000Z"},
        ]
    }
    found = index.events_when_captured(
        record, {"CapturedAt": "2026-11-02T10:00:00.000Z", "EventId": "e1"}
    )
    assert [e["EventId"] for e in found] == ["e1"]
