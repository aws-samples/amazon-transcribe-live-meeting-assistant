# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting deletes the stored files it names, by their exact keys.

The transcript files by the keys the summary step and the upload processor
give them, the recordings by the keys the meeting record's links name, and
nothing else in the recordings or transcripts prefixes. Same setup as
test_video_recordings.py: no AWS, and a fake versioned bucket. The test
environment's prefixes are ``rec/`` and ``trs/`` (test_delete_metering_records.py).
"""

from __future__ import annotations

import types

import pytest
from botocore.exceptions import ClientError
from test_delete_metering_records import index
from test_video_recordings import FakeS3, _url

OWN_TRANSCRIPT_FILES = [
    "trs/m1-TRANSCRIPT.txt",
    "trs/m1-TRANSCRIPT.txt.metadata.json",
    "trs/m1-SUMMARY.txt",
    "trs/m1-SUMMARY.txt.metadata.json",
    "trs/m1.transcribe.json",
]
# Files of meetings whose ids begin with "m1", and other objects whose keys do.
OTHER_FILES = [
    "trs/m10-TRANSCRIPT.txt",
    "trs/m10-SUMMARY.txt.metadata.json",
    "trs/m1_b-TRANSCRIPT.txt",
    "trs/m10.transcribe.json",
    "trs/m1-TRANSCRIPT.txt.bak",
    "rec/m10.wav",
    "rec/m10.raw",
    "rec/m1_b.wav",
    "rec/m1_2026-11-07T13-00-00-000Z.wav",
]


class StampTable:
    """Records the update_item calls; ``exists`` says whether the meeting record is there."""

    def __init__(self, exists=True):
        self.exists = exists
        self.updates = []

    def update_item(self, **kwargs):
        self.updates.append(kwargs)
        if not self.exists:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}},
                "UpdateItem",
            )
        return {}


class _Field:
    def __getattr__(self, _name):
        return self

    def args(self, **_kwargs):
        return self

    def select(self, *_args):
        return self


def _delete_meeting(monkeypatch, s3, details, table=None, executed=None):
    """Run delete_meeting with the real S3 steps and the table steps stubbed out.

    Returns the GraphQL mutations it executed (``executed``, when given, is
    filled in place, so a test can read it after a raise).
    """
    monkeypatch.setattr(index, "s3_client", s3)
    monkeypatch.setattr(index, "ddbTable", table or StampTable())
    for step in (
        "cleanup_virtual_participants",
        "delete_transcript_items",
        "delete_metering_records",
        "delete_keyframes",
        "delete_consent_evidence",
        "delete_chat_attachments",
        "delete_assistant_attachments",
        "delete_meeting_notifications",
        "delete_meeting_whiteboards",
        "delete_meeting_consents",
        "release_storage_name",
    ):
        monkeypatch.setattr(index, step, lambda callid: 0)
    monkeypatch.setattr(index, "get_call_details", lambda *a: {"getCall": details})
    monkeypatch.setattr(index, "delete_listed_row", lambda *a: False)
    monkeypatch.setattr(index, "dsl_gql", lambda *a: None)
    monkeypatch.setattr(index, "DSLMutation", lambda *a: None)
    executed = [] if executed is None else executed
    session = types.SimpleNamespace(execute=executed.append)
    index.delete_meeting(session, _Field(), "m1", "cls#x", "x", "owner@example.com")
    return executed


def test_deleting_a_meeting_removes_only_its_own_objects(monkeypatch) -> None:
    s3 = FakeS3(OWN_TRANSCRIPT_FILES + ["rec/m1.wav", "rec/m1.raw"] + OTHER_FILES)
    executed = _delete_meeting(monkeypatch, s3, {"RecordingUrl": _url("rec/m1.wav")})
    assert sorted(s3.versions) == sorted(OTHER_FILES)
    assert sorted(s3.deleted) == sorted(OWN_TRANSCRIPT_FILES + ["rec/m1.wav", "rec/m1.raw"])
    # The meeting record is deleted after its files.
    assert len(executed) == 1


def test_meeting_deletion_keeps_recordings_of_a_meeting_whose_id_extends_it(monkeypatch) -> None:
    s3 = FakeS3(["rec/m1.wav", "rec/m10.wav", "rec/m10.raw", "rec/m1_b.wav"])
    _delete_meeting(monkeypatch, s3, {"RecordingUrl": _url("rec/m1.wav")})
    assert sorted(s3.versions) == ["rec/m10.raw", "rec/m10.wav", "rec/m1_b.wav"]


def test_meeting_deletion_removes_only_keys_named_by_the_record(monkeypatch) -> None:
    """A recording whose name is the meeting's but which the record does not link is kept."""
    vp_file = "rec/Team_sync_2026_11_07T13_52_15_023Z.wav"
    s3 = FakeS3([vp_file, "rec/m1.wav", "rec/m1.raw"])
    _delete_meeting(monkeypatch, s3, {"RecordingUrl": _url(vp_file)})
    assert sorted(s3.versions) == ["rec/m1.raw", "rec/m1.wav"]


def test_a_meeting_with_no_recording_links_keeps_every_recording(monkeypatch) -> None:
    s3 = FakeS3(["rec/m1.wav", "rec/m1.raw"])
    _delete_meeting(monkeypatch, s3, {})
    assert sorted(s3.versions) == ["rec/m1.raw", "rec/m1.wav"]


def test_transcript_files_are_deleted_by_their_exact_keys_in_every_version(monkeypatch) -> None:
    s3 = FakeS3(
        OTHER_FILES,
        versions={
            "trs/m1-TRANSCRIPT.txt": ["v2", "v1", "dm1"],
            "trs/m1-SUMMARY.txt": ["dm1", "v0"],
            "trs/m1.transcribe.json": ["v0"],
        },
    )
    monkeypatch.setattr(index, "s3_client", s3)
    index.delete_recordings_transcripts("m1")
    assert sorted(s3.versions) == sorted(OTHER_FILES)
    assert ("trs/m1-TRANSCRIPT.txt", "dm1") in s3.deleted_versions


def test_transcript_file_keys_name_the_files_of_that_meeting_only() -> None:
    assert index.transcript_file_keys("m 1:a") == [
        "trs/m_1_a-TRANSCRIPT.txt",
        "trs/m_1_a-TRANSCRIPT.txt.metadata.json",
        "trs/m_1_a-SUMMARY.txt",
        "trs/m_1_a-SUMMARY.txt.metadata.json",
        "trs/m 1:a.transcribe.json",
    ]


def test_a_transcript_file_s3_did_not_delete_raises(monkeypatch) -> None:
    s3 = FakeS3(
        OWN_TRANSCRIPT_FILES, errors=[{"Key": "trs/m1-SUMMARY.txt", "Code": "AccessDenied"}]
    )
    monkeypatch.setattr(index, "s3_client", s3)
    with pytest.raises(RuntimeError, match="AccessDenied"):
        index.delete_recordings_transcripts("m1")


def test_a_wav_recording_goes_with_its_raw_audio(monkeypatch) -> None:
    s3 = FakeS3(["rec/m1.wav", "rec/m1.raw", "rec/m1.raw.bak"])
    monkeypatch.setattr(index, "s3_client", s3)
    assert index.delete_audio_recording("m1", _url("rec/m1.wav")) == 2
    assert sorted(s3.versions) == ["rec/m1.raw.bak"]


def test_an_uploaded_meetings_recording_link_is_followed(monkeypatch) -> None:
    """The upload finalizer stores ``s3://<bucket>/<key>``."""
    s3 = FakeS3(["rec/up-1.mp3", "rec/up-10.mp3"])
    monkeypatch.setattr(index, "s3_client", s3)
    assert index.delete_audio_recording("up-1", "s3://bucket/rec/up-1.mp3") == 1
    assert sorted(s3.versions) == ["rec/up-10.mp3"]


def test_an_s3_link_outside_this_stacks_audio_recordings_is_not_followed(monkeypatch) -> None:
    s3 = FakeS3(["rec/m1.wav"])
    monkeypatch.setattr(index, "s3_client", s3)
    for url in (
        "s3://other-bucket/rec/m1.wav",
        "s3://bucket/trs/m1-TRANSCRIPT.txt",
        "s3://bucket/rec/nested/m1.wav",
        "s3://bucket/rec/..",
        "s3://bucket/rec/",
    ):
        assert index.delete_audio_recording("m1", url) == 0, url
    assert s3.deleted == []


def test_video_segments_of_a_meeting_whose_id_continues_with_a_slash_are_kept(monkeypatch) -> None:
    s3 = FakeS3(["lma-video-chunks/m1/segment_000.ts", "lma-video-chunks/m1/b/segment_000.ts"])
    monkeypatch.setattr(index, "s3_client", s3)
    index.delete_video_recordings("m1")
    assert sorted(s3.versions) == ["lma-video-chunks/m1/b/segment_000.ts"]


def test_the_record_says_its_recordings_are_deleted_before_it_is_deleted(monkeypatch) -> None:
    table = StampTable()
    s3 = FakeS3(["rec/m1.wav", "rec/m1.raw"])
    _delete_meeting(monkeypatch, s3, {"RecordingUrl": _url("rec/m1.wav")}, table)
    [update] = table.updates
    assert update["Key"] == {"PK": "c#m1", "SK": "c#m1"}
    assert update["ConditionExpression"] == "attribute_exists(PK)"
    assert (
        "RecordingsDeletedAt = if_not_exists(RecordingsDeletedAt, :now)"
        in (update["UpdateExpression"])
    )
    assert update["ExpressionAttributeValues"][":files"] == 2
    assert update["ExpressionAttributeValues"][":trigger"] == "meeting-deleted"


def test_the_record_is_not_stamped_when_a_recording_is_not_deleted(monkeypatch) -> None:
    table = StampTable()
    s3 = FakeS3(["rec/m1.wav"], errors=[{"Key": "rec/m1.wav", "Code": "AccessDenied"}])
    with pytest.raises(RuntimeError):
        _delete_meeting(monkeypatch, s3, {"RecordingUrl": _url("rec/m1.wav")}, table)
    assert table.updates == []


def test_a_meeting_with_no_record_is_not_stamped(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", StampTable(exists=False))
    assert index.record_recordings_deleted("m1", 0) is False


def test_a_failed_stamp_keeps_the_meeting_record(monkeypatch) -> None:
    class Throttled(StampTable):
        def update_item(self, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}},
                "UpdateItem",
            )

    s3 = FakeS3(["rec/m1.wav"])
    executed = []
    with pytest.raises(ClientError):
        _delete_meeting(
            monkeypatch, s3, {"RecordingUrl": _url("rec/m1.wav")}, Throttled(), executed
        )
    assert executed == []


def _transcript_deletion_module():
    """The transcript deletion function's module, loaded under a name of its own."""
    import importlib.util
    import sys
    from pathlib import Path

    functions = Path(__file__).resolve().parents[1]
    layer = functions.parent / "lambda_layers" / "configuration_layer"
    if str(layer) not in sys.path:
        sys.path.insert(0, str(layer))
    spec = importlib.util.spec_from_file_location(
        "transcript_deletion_function", functions / "transcript_deletion" / "lambda_function.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("callid", ["m1", "m 1:a", "_Weekly sync-2026-11-03-14-05-09-123_"])
def test_meeting_deletion_names_every_transcript_file_the_transcript_deletion_does(callid) -> None:
    """A meeting's deletion removes at least the transcript files the Retention deletion does."""
    deletion = _transcript_deletion_module()
    own = {
        key.removeprefix(index.S3_TRANSCRIPTS_PREFIX) for key in index.transcript_file_keys(callid)
    }
    retention = {
        key.removeprefix(deletion.TRANSCRIPT_PREFIX)
        for key in deletion.transcript_file_keys(callid)
    }
    assert retention, "the transcript deletion names no file"
    assert retention <= own
