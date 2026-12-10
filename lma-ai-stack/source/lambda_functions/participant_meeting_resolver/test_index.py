#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Participant's read-only view: who is answered, and with which fields.

No AWS: the table is a fake and the S3 client only signs links, which it does
offline with the placeholder credentials set here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ["EVENT_SOURCING_TABLE_NAME"] = "lma-call-events"
os.environ["RECORDINGS_BUCKET_NAME"] = "lma-recordings"

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "lambda_layers" / "configuration_layer"))
sys.path.insert(0, str(HERE))

_SPEC = importlib.util.spec_from_file_location("participant_meeting_index", HERE / "index.py")
index = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(index)
import participant_view  # noqa: E402

ME = "pat@example.com"
OTHER = "olga@example.com"
OWNER = "owner@example.com"
AUDIO = "https://lma-recordings.s3.us-east-1.amazonaws.com/lma-audio-recordings/m1.wav"
VIDEO = "https://lma-recordings.s3.us-east-1.amazonaws.com/lma-video-recordings/m1%20one.mp4"

#: Every attribute a meeting record can hold that a Participant must not be given.
OWNER_ONLY = {
    "MeetingContext": "Pricing floor is 40k; do not mention the merger.",
    "MeetingContextUpdatedBy": OWNER,
    "MeetingContextUpdatedAt": "2026-11-24T10:00:00Z",
    "Checklist": [
        {"ItemId": "c1", "Text": "Ask about budget", "Status": "covered", "Evidence": []}
    ],
    "ChecklistUpdatedAt": "2026-11-24T10:00:00Z",
    "Labels": [{"Key": "engagement", "Value": "acme-renewal"}],
    "Audience": "external",
    "SummaryProfile": "discovery-session",
    "GuidanceEnabled": True,
    "WhiteboardsEnabled": True,
    "SharedWith": [ME, OTHER],
    "AutoSharedWith": [ME],
    "Sentiment": {"OverallSentiment": {"REMOTE": 2}},
    "Metadatajson": "{}",
    "AgentId": OWNER,
    "RecordingUrl": AUDIO,
    "AgendaSource": "ui",
    "AgendaUpdatedBy": OWNER,
    "CaptureSource": "VIRTUAL_PARTICIPANT",
    "TranscriptionEngine": "TRANSCRIBE",
    "ParticipantsUpdatedBy": OWNER,
}


def _meeting(**overrides):
    item = {
        "PK": "c#m1",
        "SK": "c#m1",
        "CallId": "m1",
        "CreatedAt": "2026-11-24T10:00:00.000Z",
        "UpdatedAt": "2026-11-24T11:00:00.000Z",
        "Status": "ENDED",
        "Owner": OWNER,
        "MeetingPlatform": "Zoom",
        "Agenda": "Intro\nBudget",
        "CallSummaryText": "We agreed the plan.",
        "CallSummaryState": json.dumps({"source": "generated", "status": "idle", "profile": "x"}),
        "ActionItems": [{"Text": "Send deck", "Owner": "Olga", "Internal": "x"}],
        "SpeakerIdentities": json.dumps(
            {
                "identities": {
                    "REMOTE#spk_0": {"name": "Olga", "status": "confirmed", "source": "x"}
                },
                "merges": {},
                "segmentOverrides": {},
                "candidates": ["Olga", "Secret Person"],
                "rejected": {"REMOTE#spk_1": ["Wrong"]},
                "lastPass": {"at": "x"},
            }
        ),
        "CustomerPhoneNumber": "Others",
        "Participants": [{"name": "Pat", "email": ME}, {"name": "Olga", "email": OTHER}],
        "Consent": {
            "Mode": "opt_in",
            "Status": "granted",
            "CaptureAllowed": True,
            "NoticeText": "This meeting is recorded.",
            "Events": [
                {
                    "ParticipantName": "Olga",
                    "Decision": "consent",
                    "Source": "chat",
                    "RecordedBy": "LMA",
                }
            ],
            "Attestation": {"Statement": "owner says so"},
            "Evidence": [{"S3Key": "lma-consent-evidence/m1/a.png"}],
            "StatusHistory": [{"Status": "granted"}],
        },
        "RecordingUrls": [AUDIO],
        "RecordingUrlSessions": [1],
        "VideoRecordingUrl": VIDEO,
        **OWNER_ONLY,
    }
    item.update(overrides)
    return item


class FakeTable:
    def __init__(self, meetings=(), segments=(), list_rows=()):
        self.meetings = {m["PK"]: m for m in meetings}
        self.segments = list(segments)
        self.list_rows = list(list_rows)
        self.queries = []

    def get_item(self, Key, ConsistentRead=False):  # noqa: N803
        item = self.meetings.get(Key["PK"])
        return {"Item": item} if item else {}

    def query(self, **kwargs):
        self.queries.append(kwargs)
        if kwargs.get("IndexName"):
            return {"Items": list(self.list_rows)}
        return {"Items": list(self.segments), "LastEvaluatedKey": {"PK": "trs#m1", "SK": "s9"}}


@pytest.fixture
def table(monkeypatch):
    fake = FakeTable([_meeting()])

    class Resource:
        def Table(self, _name):  # noqa: N802
            return fake

    monkeypatch.setattr(index, "DYNAMODB", Resource())
    return fake


def _event(field, username=ME, groups=("Participant",), **arguments):
    return {
        "info": {"fieldName": field},
        "identity": {"username": username, "groups": list(groups)},
        "arguments": arguments,
    }


# ── who is answered ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "field",
    [
        "getParticipantMeeting",
        "getParticipantMeetingTranscript",
        "getParticipantMeetingRecordings",
    ],
)
def test_a_meeting_not_shared_with_the_participant_is_refused(table, field) -> None:
    with pytest.raises(PermissionError, match="Unauthorized"):
        index.handler(_event(field, username="stranger@example.com", CallId="m1"), None)


@pytest.mark.parametrize("field", ["getParticipantMeeting", "getParticipantMeetingTranscript"])
def test_a_meeting_that_does_not_exist_is_refused_in_the_same_words(table, field) -> None:
    with pytest.raises(PermissionError, match="is not authorized to read this meeting"):
        index.handler(_event(field, CallId="no-such-meeting"), None)


def test_owning_a_meeting_is_not_enough_a_participant_reads_shared_meetings_only(table) -> None:
    table.meetings["c#m2"] = _meeting(
        PK="c#m2", SK="c#m2", CallId="m2", Owner=ME, SharedWith=[OTHER]
    )
    with pytest.raises(PermissionError):
        index.handler(_event("getParticipantMeeting", CallId="m2"), None)


@pytest.mark.parametrize("groups", [(), ("User",), ("Admin", "Participant")])
def test_only_the_participant_role_is_answered(table, groups) -> None:
    with pytest.raises(PermissionError):
        index.handler(_event("getParticipantMeeting", groups=groups, CallId="m1"), None)


def test_shared_with_is_compared_entry_by_entry(table) -> None:
    table.meetings["c#m1"] = _meeting(SharedWith=f"[x{ME}, {OTHER}]")
    with pytest.raises(PermissionError):
        index.handler(_event("getParticipantMeeting", CallId="m1"), None)
    table.meetings["c#m1"] = _meeting(SharedWith=f"[{OTHER}, {ME}]")
    assert index.handler(_event("getParticipantMeeting", CallId="m1"), None)["CallId"] == "m1"


# ── what they are given ─────────────────────────────────────────────────────


def test_the_meeting_holds_only_the_fields_of_the_participant_view(table) -> None:
    meeting = index.handler(_event("getParticipantMeeting", CallId="m1"), None)
    assert set(meeting) <= set(participant_view.MEETING_FIELDS)
    for field in OWNER_ONLY:
        assert field not in meeting, field
    text = json.dumps(meeting)
    for secret in (
        "Pricing floor",
        "acme-renewal",
        OTHER,
        "Secret Person",
        "Wrong",
        "owner says so",
        "a.png",
    ):
        assert secret not in text, secret
    assert meeting["Agenda"] == "Intro\nBudget"
    assert meeting["CallSummaryText"] == "We agreed the plan."
    assert meeting["SummaryStatus"] == "idle"
    assert meeting["ActionItems"] == [{"Text": "Send deck", "Owner": "Olga"}]
    assert meeting["ParticipantNames"] == ["Pat", "Olga"]
    assert meeting["Owner"] == OWNER
    assert meeting["HasAudioRecording"] is True and meeting["HasVideoRecording"] is True


def test_the_speaker_names_keep_the_name_map_and_nothing_else(table) -> None:
    names = json.loads(
        index.handler(_event("getParticipantMeeting", CallId="m1"), None)["SpeakerIdentities"]
    )
    assert names == {
        "version": 1,
        "identities": {"REMOTE#spk_0": {"name": "Olga", "status": "confirmed"}},
        "merges": {},
        "segmentOverrides": {},
        "speakerModes": {},
    }


def test_the_consent_record_is_its_status_notice_and_replies(table) -> None:
    consent = index.handler(_event("getParticipantMeeting", CallId="m1"), None)["Consent"]
    assert consent == {
        "Mode": "opt_in",
        "Status": "granted",
        "CaptureAllowed": True,
        "NoticeText": "This meeting is recorded.",
        "Replies": [{"ParticipantName": "Olga", "Decision": "consent", "Source": "chat"}],
    }


def test_the_transcript_is_speech_and_meeting_chat_only_and_each_line_is_allowlisted(table) -> None:
    table.segments = [
        {
            "PK": "trs#m1",
            "SK": "s1",
            "CallId": "m1",
            "SegmentId": "s1",
            "Channel": "REMOTE",
            "Transcript": "Hello",
            "Speaker": "spk_0",
            "StartTime": 1,
            "EndTime": 2,
            "IsPartial": False,
            "Owner": OWNER,
            "SharedWith": f"[{ME}, {OTHER}]",
            "Sentiment": "POSITIVE",
        }
    ]
    page = index.handler(_event("getParticipantMeetingTranscript", CallId="m1"), None)
    (segment,) = page["Segments"]
    assert set(segment) <= set(participant_view.TRANSCRIPT_SEGMENT_FIELDS)
    assert "SharedWith" not in segment and "Owner" not in segment and "Sentiment" not in segment
    (query,) = table.queries
    (channels,) = (
        query["FilterExpression"].get_expression()["values"][1].get_expression()["values"][1:]
    )
    assert sorted(channels) == sorted(["REMOTE", "LOCAL", "CALLER", "AGENT", "MEETING_CHAT"])
    assert "CHAT_ASSISTANT" not in channels and "AGENT_ASSISTANT" not in channels
    # The next page resumes this meeting's transcript, and no other.
    token = page["nextToken"]
    index.handler(_event("getParticipantMeetingTranscript", CallId="m1", nextToken=token), None)
    assert table.queries[-1]["ExclusiveStartKey"] == {"PK": "trs#m1", "SK": "s9"}
    table.meetings["c#m2"] = _meeting(PK="c#m2", SK="c#m2", CallId="m2")
    with pytest.raises(PermissionError, match="invalid nextToken"):
        index.handler(_event("getParticipantMeetingTranscript", CallId="m2", nextToken=token), None)


def test_recordings_are_signed_links_to_the_two_recording_prefixes_only(table) -> None:
    table.meetings["c#m1"] = _meeting(
        RecordingUrls=[
            AUDIO,
            "https://lma-recordings.s3.us-east-1.amazonaws.com/lma-transcripts/m1.txt",
        ],
        RecordingUrlSessions=[1, 2],
    )
    links = index.handler(_event("getParticipantMeetingRecordings", CallId="m1"), None)
    assert [(link["Kind"], link["SessionNumber"]) for link in links] == [
        ("AUDIO", 1),
        ("VIDEO", None),
    ]
    audio = urlparse(links[0]["Url"])
    # The Region's own endpoint, which the web UI's Content-Security-Policy admits for media.
    assert audio.hostname == f"lma-recordings.s3.{index.S3_CLIENT.meta.region_name}.amazonaws.com"
    assert audio.path == "/lma-audio-recordings/m1.wav"
    query = parse_qs(audio.query)
    assert query["X-Amz-Expires"] == [str(index.RECORDING_LINK_SECONDS)]
    assert urlparse(links[1]["Url"]).path == "/lma-video-recordings/m1%20one.mp4"
    # A Participant is not given the stored links (RecordingUrl is owner-only).
    assert all("RecordingUrl" not in link for link in links)


@pytest.mark.parametrize("field", ["getParticipantMeetingRecordings", "getMeetingRecordingLinks"])
def test_recording_links_set_the_response_content_type_and_disposition(table, field) -> None:
    """Every recording link states the response's Content-Type and
    Content-Disposition itself, from the key, so the object's stored
    metadata never decides them."""
    table.meetings["c#m1"] = _meeting(
        RecordingUrls=[
            AUDIO,
            f"{BUCKET_HOST}/lma-audio-recordings/m1_upload.html",
        ],
        RecordingUrlSessions=[1, 2],
    )
    if field == "getParticipantMeetingRecordings":
        event = _event(field, CallId="m1")
    else:
        event = _links_event(OWNER)
    links = index.handler(event, None)
    headers = {
        urlparse(link["Url"]).path.rsplit("/", 1)[-1]: parse_qs(urlparse(link["Url"]).query)
        for link in links
    }
    assert headers["m1.wav"]["response-content-type"] == ["audio/wav"]
    assert headers["m1.wav"]["response-content-disposition"][0].startswith(
        'inline; filename="m1.wav"'
    )
    assert headers["m1%20one.mp4"]["response-content-type"] == ["video/mp4"]
    assert headers["m1_upload.html"]["response-content-type"] == ["application/octet-stream"]
    assert headers["m1_upload.html"]["response-content-disposition"][0].startswith("inline;")


def test_a_link_to_another_bucket_is_not_signed(table) -> None:
    table.meetings["c#m1"] = _meeting(
        RecordingUrls=[
            "https://someone-else.s3.us-east-1.amazonaws.com/lma-audio-recordings/m1.wav"
        ],
        RecordingUrl=None,
        VideoRecordingUrl=None,
    )
    assert index.handler(_event("getParticipantMeetingRecordings", CallId="m1"), None) == []


def test_no_recording_is_offered_once_the_recordings_were_deleted(table) -> None:
    table.meetings["c#m1"] = _meeting(RecordingsDeletedAt="2026-11-24T12:00:00Z")
    assert index.handler(_event("getParticipantMeetingRecordings", CallId="m1"), None) == []
    meeting = index.handler(_event("getParticipantMeeting", CallId="m1"), None)
    assert meeting["HasAudioRecording"] is False


# ── recording links for Admins and Users (getMeetingRecordingLinks) ─────────

SHARED_USER = "sam@example.com"
STRANGER = "stranger@example.com"
BUCKET_HOST = "https://lma-recordings.s3.us-east-1.amazonaws.com"


def _links_event(username, groups=("User",), call_id="m1"):
    return _event("getMeetingRecordingLinks", username=username, groups=groups, CallId=call_id)


def _signed_paths(links):
    return sorted(urlparse(link["Url"]).path for link in links)


@pytest.fixture
def user_meeting(table):
    """m1 owned by OWNER and shared with SHARED_USER, with audio for two sessions and video for both."""
    table.meetings["c#m1"] = _meeting(
        SharedWith=[SHARED_USER],
        RecordingUrls=[AUDIO, f"{BUCKET_HOST}/lma-audio-recordings/m1_s2.wav"],
        RecordingUrlSessions=[1, 2],
        RecordingUrl=f"{BUCKET_HOST}/lma-audio-recordings/m1_s2.wav",
        VideoRecordingUrls=[VIDEO, f"{BUCKET_HOST}/lma-video-recordings/m1_s2_2026.mp4"],
        VideoRecordingUrlSessions=[1, 2],
        VideoRecordingUrl=f"{BUCKET_HOST}/lma-video-recordings/m1_s2_2026.mp4",
    )
    return table


@pytest.mark.parametrize(
    "username, groups",
    [(OWNER, ("User",)), (SHARED_USER, ("User",)), ("admin@example.com", ("Admin",))],
)
def test_recording_links_are_issued_to_the_owner_a_shared_user_and_an_admin(
    user_meeting, username, groups
) -> None:
    links = index.handler(_links_event(username, groups), None)
    assert [(link["Kind"], link["SessionNumber"]) for link in links] == [
        ("AUDIO", 1),
        ("AUDIO", 2),
        ("VIDEO", 1),
        ("VIDEO", 2),
    ]
    assert _signed_paths(links) == [
        "/lma-audio-recordings/m1.wav",
        "/lma-audio-recordings/m1_s2.wav",
        "/lma-video-recordings/m1%20one.mp4",
        "/lma-video-recordings/m1_s2_2026.mp4",
    ]
    for link in links:
        query = parse_qs(urlparse(link["Url"]).query)
        assert query["X-Amz-Expires"] == [str(index.RECORDING_LINK_SECONDS)]
        assert link["ExpiresInSeconds"] == index.RECORDING_LINK_SECONDS
    # Each link names the stored link it plays, as the meeting record holds it.
    assert [link["RecordingUrl"] for link in links][:2] == [
        AUDIO,
        f"{BUCKET_HOST}/lma-audio-recordings/m1_s2.wav",
    ]


def test_recording_links_are_short_lived() -> None:
    assert 0 < index.RECORDING_LINK_SECONDS <= 900


@pytest.mark.parametrize(
    "username, groups",
    [
        (STRANGER, ("User",)),
        # A Participant the meeting is not shared with, and one it is: a
        # Participant reads recordings through getParticipantMeetingRecordings.
        (STRANGER, ("Participant",)),
        (SHARED_USER, ("Participant",)),
        # No role group, or no username, is nobody.
        (OWNER, ()),
        ("", ("User",)),
    ],
)
def test_recording_links_are_refused_to_a_caller_who_cannot_open_the_meeting(
    user_meeting, username, groups
) -> None:
    with pytest.raises(PermissionError, match="Unauthorized"):
        index.handler(_links_event(username, groups), None)


def test_a_missing_meeting_is_refused_to_a_user_in_the_same_words(user_meeting) -> None:
    with pytest.raises(PermissionError, match="is not authorized to read this meeting"):
        index.handler(_links_event(OWNER, call_id="no-such-meeting"), None)
    with pytest.raises(PermissionError, match="is not authorized to read this meeting"):
        index.handler(_links_event(STRANGER), None)
    # An Admin can open every meeting; one that does not exist has no recordings.
    assert (
        index.handler(_links_event("admin@example.com", ("Admin",), "no-such-meeting"), None) == []
    )


def test_recording_links_name_only_the_keys_the_requested_meeting_record_holds(
    user_meeting,
) -> None:
    """Another meeting's recordings are reached only through that meeting, by its own access check."""
    user_meeting.meetings["c#m2"] = _meeting(
        PK="c#m2",
        SK="c#m2",
        CallId="m2",
        Owner=STRANGER,
        SharedWith=[],
        RecordingUrls=[f"{BUCKET_HOST}/lma-audio-recordings/m2.wav"],
        RecordingUrlSessions=[1],
        RecordingUrl=f"{BUCKET_HOST}/lma-audio-recordings/m2.wav",
        VideoRecordingUrl=None,
    )
    # A key named in the arguments is not read: only CallId is.
    event = _links_event(OWNER)
    event["arguments"]["RecordingUrl"] = f"{BUCKET_HOST}/lma-audio-recordings/m2.wav"
    paths = _signed_paths(index.handler(event, None))
    assert "/lma-audio-recordings/m2.wav" not in paths
    with pytest.raises(PermissionError):
        index.handler(_links_event(OWNER, call_id="m2"), None)
    assert _signed_paths(index.handler(_links_event(STRANGER, call_id="m2"), None)) == [
        "/lma-audio-recordings/m2.wav"
    ]


@pytest.mark.parametrize(
    "stored",
    [
        f"{BUCKET_HOST}/lma-transcripts/m1.txt",
        f"{BUCKET_HOST}/lma-audio-recordings/",
        f"{BUCKET_HOST}/lma-audio-recordings/nested/m1.wav",
        f"{BUCKET_HOST}/lma-audio-recordings/nested%2Fm1.wav",
        f"{BUCKET_HOST}/lma-audio-recordings/..",
        f"{BUCKET_HOST}/lma-video-recordings/m1.mp4",
        "https://someone-else.s3.us-east-1.amazonaws.com/lma-audio-recordings/m1.wav",
        "https://lma-recordings-other.s3.us-east-1.amazonaws.com/lma-audio-recordings/m1.wav",
        "lma-audio-recordings/m1.wav",
        "",
    ],
)
def test_a_stored_link_outside_its_recordings_prefix_is_not_signed(table, stored) -> None:
    # Audio links must be under the audio prefix: a video key stored as audio is left out too.
    table.meetings["c#m1"] = _meeting(
        RecordingUrls=[stored], RecordingUrl=stored, VideoRecordingUrl=None
    )
    assert index.handler(_links_event(OWNER), None) == []


def test_no_recording_link_is_issued_once_the_recordings_were_deleted(user_meeting) -> None:
    user_meeting.meetings["c#m1"]["RecordingsDeletedAt"] = "2026-11-24T12:00:00Z"
    assert index.handler(_links_event(OWNER), None) == []


def test_the_recording_link_type_declares_the_fields_the_resolver_returns(user_meeting) -> None:
    (link, *_rest) = index.handler(_links_event(OWNER), None)
    assert _type_fields("MeetingRecordingLink") == set(link)


# ── the list ────────────────────────────────────────────────────────────────


def test_the_list_holds_the_meetings_shared_with_the_participant_and_only_their_summary(
    table,
) -> None:
    table.meetings["c#m2"] = _meeting(PK="c#m2", SK="c#m2", CallId="m2", SharedWith=[OTHER])
    table.list_rows = [
        {
            "ItemType": "call",
            "PK": "cls#a",
            "SK": "ts#2",
            "CallId": "m1",
            "SharedWith": [ME, OTHER],
        },
        {"ItemType": "call", "PK": "cls#a", "SK": "ts#1", "CallId": "m2", "SharedWith": f"[x{ME}]"},
    ]
    result = index.handler(_event("listParticipantMeetings"), None)
    assert [m["CallId"] for m in result["Meetings"]] == ["m1"]
    assert set(result["Meetings"][0]) <= set(participant_view.MEETING_SUMMARY_FIELDS)
    assert result["nextToken"] is None
    (query,) = table.queries
    assert query["IndexName"] == "TypeDateIndex" and query["ScanIndexForward"] is False


def test_the_list_resumes_after_the_last_row_it_returned(table) -> None:
    table.meetings["c#m2"] = _meeting(PK="c#m2", SK="c#m2", CallId="m2")
    table.list_rows = [
        {"ItemType": "call", "PK": "cls#a", "SK": "ts#2", "CallId": "m1", "SharedWith": [ME]},
        {"ItemType": "call", "PK": "cls#a", "SK": "ts#1", "CallId": "m2", "SharedWith": [ME]},
    ]
    result = index.handler(_event("listParticipantMeetings", limit=1), None)
    assert [m["CallId"] for m in result["Meetings"]] == ["m1"]
    assert json.loads(__import__("base64").urlsafe_b64decode(result["nextToken"])) == {
        "ItemType": "call",
        "PK": "cls#a",
        "SK": "ts#2",
    }


# ── the allowlist, the schema and the documentation agree ───────────────────

REPO = HERE.parents[3]
SCHEMA = (REPO / "lma-ai-stack" / "source" / "appsync" / "schema.graphql").read_text()
DOC = (REPO / "docs" / "user-based-access-control.md").read_text()


def _type_fields(name):
    import re

    body = SCHEMA[SCHEMA.index(f"type {name} ") :]
    body = body[body.index("{") + 1 : body.index("\n}")]
    return {m.group(1) for m in re.finditer(r"^\s*(\w+)\s*:", body, re.M)}


@pytest.mark.parametrize(
    "type_name,fields",
    [
        ("ParticipantMeeting", participant_view.MEETING_FIELDS),
        ("ParticipantTranscriptSegment", participant_view.TRANSCRIPT_SEGMENT_FIELDS),
        ("ParticipantConsentReply", participant_view.CONSENT_REPLY_FIELDS),
    ],
)
def test_each_participant_type_declares_exactly_the_fields_the_view_builds(
    type_name, fields
) -> None:
    assert _type_fields(type_name) == set(fields)


def test_the_consent_type_declares_the_consent_fields_and_the_replies() -> None:
    assert _type_fields("ParticipantMeetingConsent") == set(participant_view.CONSENT_FIELDS) | {
        "Replies"
    }


def test_the_documentation_names_every_field_the_view_builds_beyond_the_meeting_basics() -> None:
    section = DOC[DOC.index("### What a Participant sees of a shared meeting") :]
    section = section[: section.index("### The meeting assistant for a Participant")]
    named = set(participant_view.MEETING_FIELDS) - set(participant_view.MEETING_SUMMARY_FIELDS)
    for field in sorted(named | {"CallId", "Owner"}):
        assert f"`{field}`" in section, field
    for owner_only in ("meeting context", "checklist", "labels", "sharing list", "whiteboards"):
        assert owner_only in section, owner_only


def test_the_owner_only_attributes_are_in_no_participant_type() -> None:
    declared = set()
    for name in (
        "ParticipantMeeting",
        "ParticipantTranscriptSegment",
        "ParticipantMeetingConsent",
        "ParticipantConsentReply",
        "ParticipantMeetingRecording",
    ):
        declared |= _type_fields(name)
    assert not declared & set(OWNER_ONLY), sorted(declared & set(OWNER_ONLY))
