# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An uploaded meeting that cannot be transcribed ends with the reason the meeting page shows.

See docs/upload-audio.md#troubleshooting for the behaviour asserted.

Default run (no meeting needed, a few minutes, self-cleaning). One throwaway User
is created with a permanent password and no invitation message and signed in
through SRP as the web UI signs in. Each test starts an upload with
``createUploadMeeting`` as that user and PUTs the file to the presigned URL, as
the Upload Audio page does:

``test_a_damaged_file_ends_the_meeting_with_its_reason``
    The file is text named ``.mp3``. Amazon Transcribe starts the job and
    the job fails; the Upload Meeting Finalizer ends the meeting with the
    sentence for a damaged or unsupported file as the record's FailureReason.
``test_a_job_that_cannot_start_ends_the_meeting_with_its_reason``
    Before the PUT, the UploadJob row's language is replaced with one Amazon
    Transcribe does not accept, which the initiator would refuse from a caller.
    StartTranscriptionJob is refused, and the Upload Meeting Processor ends the
    meeting at once with the sentence for a language that could not be used.

In both, the meeting is ENDED, getCall answers the reason to its owner, and the
reason is one of the sentences in ``lma_upload_failures`` and never quotes the
service's text, which stays in the UploadJob row's ErrorMessage.

Teardown deletes the user, each meeting (record, list row, transcript items and
files), its UploadJob row, the pending upload and the failed transcription job.
Needs pycognito and graphql-core (requirements.txt).
"""

from __future__ import annotations

import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import meeting_cleanup
import pytest
import role_access_probe as probe
from botocore.exceptions import ClientError
from live_meeting import read_meeting, wait_for

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

# The sentences, from the configuration layer the two upload functions use.
sys.path.insert(
    0,
    str(
        Path(__file__).resolve().parents[1]
        / "lma-ai-stack"
        / "source"
        / "lambda_layers"
        / "configuration_layer"
    ),
)
import lma_upload_failures as upload_failures  # noqa: E402

#: How long the meeting may take to end: Amazon Transcribe fails a job over a
#: damaged file within a minute or two, and the END then crosses Kinesis.
END_TIMEOUT_S = float(os.environ.get("LMA_TEST_UPLOAD_FAILURE_TIMEOUT_S", "600"))
#: The uploaded "recording": text, with no byte an audio or video container or an
#: MP3 frame starts with, so Amazon Transcribe cannot read any media from it.
NOT_MEDIA = b"This file is not a recording. " * 2048
#: A language code Amazon Transcribe does not accept.
UNACCEPTED_LANGUAGE = "xx-XX"

CREATE_UPLOAD = """
mutation CreateUploadMeeting($input: CreateUploadMeetingInput!) {
  createUploadMeeting(input: $input) { callId uploadUrl uploadKey contentType }
}
"""
GET_CALL = """
query GetCall($CallId: ID!) {
  getCall(CallId: $CallId) { CallId Status FailureReason }
}
"""


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")


@pytest.fixture(scope="module")
def uploader(deployment, stamp):
    made = probe.create_role_users(deployment, stamp, accounts=(("uploader", "User"),))
    try:
        (user,) = made
        probe.sign_in(deployment, user)
        yield user
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _data(response: dict, field: str) -> Any:
    assert not response.get("errors"), response.get("errors")
    return (response.get("data") or {})[field]


def _put(url: str, content_type: str, body: bytes) -> int:
    request = urllib.request.Request(  # noqa: S310 -- the presigned https URL the stack issued
        url, data=body, method="PUT", headers={"Content-Type": content_type}
    )
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        return response.status


def _upload_job_key(call_id: str) -> dict:
    return {"PK": {"S": f"uj#{call_id}"}, "SK": {"S": f"uj#{call_id}"}}


def _upload_job(ddb, table: str, call_id: str) -> dict:
    item = ddb.get_item(TableName=table, Key=_upload_job_key(call_id), ConsistentRead=True)
    return item.get("Item") or {}


def _clean_up(deployment, call_id: str, upload_key: str) -> None:
    session = deployment.session
    table = deployment.ai_resources["EventSourcingTable"]
    meeting_cleanup.delete_meeting(deployment.stack_name, call_id, session=session)
    session.client("dynamodb").delete_item(TableName=table, Key=_upload_job_key(call_id))
    if upload_key and deployment.recordings_bucket:
        session.client("s3").delete_object(Bucket=deployment.recordings_bucket, Key=upload_key)
    transcribe = session.client("transcribe")
    try:
        transcribe.delete_transcription_job(TranscriptionJobName=call_id)
    except ClientError:
        pass  # never started, or already removed


def _start_upload(deployment, uploader, topic: str) -> dict:
    created = _data(
        probe.call(
            deployment,
            uploader,
            CREATE_UPLOAD,
            {
                "input": {
                    "meetingTopic": topic,
                    "localSpeakerName": "Integ Uploader",
                    "filename": "damaged-recording.mp3",
                    "contentType": "audio/mpeg",
                    "fileSize": len(NOT_MEDIA),
                    # A fixed language, so the Configuration page's settings
                    # cannot refuse the upload.
                    "languageCode": "en-US",
                }
            },
        ),
        "createUploadMeeting",
    )
    meeting_cleanup.track(created["callId"])
    return created


def _ended_with_reason(deployment, uploader, call_id: str) -> tuple[dict, dict]:
    """The meeting record once it is ENDED with a FailureReason, and getCall's answer."""
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]

    def ended():
        record = read_meeting(ddb, table, call_id)
        if record and record.get("Status") == "ENDED" and record.get("FailureReason"):
            return record
        return None

    record = wait_for(ended, timeout=END_TIMEOUT_S, interval=10.0)
    last = read_meeting(ddb, table, call_id) or {}
    job = _upload_job(ddb, table, call_id)
    assert record, (
        f"meeting {call_id} did not end with a FailureReason within {END_TIMEOUT_S:.0f}s: "
        f"meeting Status={last.get('Status')!r}, FailureReason set={bool(last.get('FailureReason'))}, "
        f"UploadJob Status={job.get('Status', {}).get('S')!r} "
        "(the service's text is in the UploadJob row's ErrorMessage)"
    )
    answer = _data(probe.call(deployment, uploader, GET_CALL, {"CallId": call_id}), "getCall")
    return record, answer


def _assert_reason_in_words(record: dict, answer: dict, expected: str, job: dict) -> None:
    reason = record["FailureReason"]
    assert reason == expected, f"FailureReason {reason!r}, expected {expected!r}"
    assert reason in upload_failures.USER_MESSAGES
    assert answer["Status"] == "ENDED" and answer["FailureReason"] == reason
    raw = job.get("ErrorMessage", {}).get("S", "")
    assert raw, "the UploadJob row keeps the service's text for an operator"
    assert raw not in reason
    assert job.get("FailureReason", {}).get("S") == reason


def test_a_damaged_file_ends_the_meeting_with_its_reason(deployment, uploader, stamp) -> None:
    created = _start_upload(deployment, uploader, f"integ upload damaged {stamp}")
    call_id = created["callId"]
    try:
        assert _put(created["uploadUrl"], created["contentType"], NOT_MEDIA) == 200
        record, answer = _ended_with_reason(deployment, uploader, call_id)
        ddb = deployment.session.client("dynamodb")
        job = _upload_job(ddb, deployment.ai_resources["EventSourcingTable"], call_id)
        # The job was started, and failed: the finalizer's path.
        assert job.get("TranscriptionJobName", {}).get("S") == call_id
        _assert_reason_in_words(record, answer, upload_failures.FORMAT, job)
    finally:
        _clean_up(deployment, call_id, created.get("uploadKey", ""))


def test_a_job_that_cannot_start_ends_the_meeting_with_its_reason(
    deployment, uploader, stamp
) -> None:
    created = _start_upload(deployment, uploader, f"integ upload not started {stamp}")
    call_id = created["callId"]
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    try:
        ddb.update_item(
            TableName=table,
            Key=_upload_job_key(call_id),
            UpdateExpression="SET LanguageCode = :language",
            ExpressionAttributeValues={":language": {"S": UNACCEPTED_LANGUAGE}},
        )
        assert _put(created["uploadUrl"], created["contentType"], NOT_MEDIA) == 200
        record, answer = _ended_with_reason(deployment, uploader, call_id)
        job = _upload_job(ddb, table, call_id)
        # Never started: the processor's path.
        assert "TranscriptionJobName" not in job
        _assert_reason_in_words(record, answer, upload_failures.LANGUAGE, job)
        assert UNACCEPTED_LANGUAGE not in record["FailureReason"]
    finally:
        _clean_up(deployment, call_id, created.get("uploadKey", ""))
