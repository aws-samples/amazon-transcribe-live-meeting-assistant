# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Upload media types, meeting dates and recording-link headers, on a deployed stack.

See docs/upload-audio.md (Supported File Formats, and the paragraph on
``meetingDateTime``). Default run: no Amazon Transcribe job, a few seconds,
self-cleaning. One throwaway User is created with a permanent password and no
invitation message and signed in through SRP, as in test_upload_meeting_id.py.

- ``createUploadMeeting`` refuses a content type outside the supported list and
  a ``meetingDateTime`` outside 1970-01-01 to one day ahead, and accepts a
  supported type with parameters and a QuickTime movie (keyed as mp4),
  signing and returning the media type alone and keying the pending file with
  its format's extension. Nothing is PUT.
- A meeting the User owns is stored through the CallDataStream, with an audio
  recording whose object was stored with a different Content-Type and a
  Content-Disposition of its own. The link ``getMeetingRecordingLinks`` signs
  for it serves the recording with the type of its extension and an inline
  disposition naming the key's file.

Teardown deletes the user, the upload job, the
recording object and the meeting. Needs pycognito and graphql-core
(requirements.txt).
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone

import meeting_cleanup
import pytest
import role_access_probe as probe
import security_access_probe as access
from kds_pipeline_probe import _stream_name

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

CREATE_UPLOAD = """
mutation CreateUploadMeeting($input: CreateUploadMeetingInput!) {
  createUploadMeeting(input: $input) { callId uploadKey contentType }
}
"""
STORE_TIMEOUT_S = 90


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def uploader(deployment):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = probe.create_role_users(deployment, stamp, accounts=(("mediaupload", "User"),))
    try:
        (user,) = made
        probe.sign_in(deployment, user)
        yield user
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _upload_input(**overrides) -> dict:
    values = {
        "meetingTopic": "Integ upload media",
        "localSpeakerName": "Integ Uploader",
        "filename": "recording",
        "contentType": "audio/mpeg",
        "languageCode": "en-US",
    }
    values.update(overrides)
    return {"input": values}


def _key(prefix: str, call_id: str) -> dict:
    return {"PK": {"S": f"{prefix}{call_id}"}, "SK": {"S": f"{prefix}{call_id}"}}


@pytest.mark.parametrize(
    "overrides",
    [
        {"contentType": "audio/aac"},
        {"contentType": "audio/x-unlisted"},
        {"meetingDateTime": "9999-12-31T23:59:59.999Z"},
        {"meetingDateTime": "1969-12-31T00:00:00.000Z"},
    ],
    ids=["raw-aac", "unlisted-audio", "far-future-date", "date-before-1970"],
)
def test_rejects_upload_outside_the_supported_range(deployment, uploader, overrides) -> None:
    response = probe.call(deployment, uploader, CREATE_UPLOAD, _upload_input(**overrides))
    assert response.get("errors"), response
    assert not (response.get("data") or {}).get("createUploadMeeting"), response


@pytest.mark.parametrize(
    ("content_type", "signed_type", "extension"),
    [
        ("audio/webm;codecs=opus", "audio/webm", ".webm"),
        # A QuickTime recording is accepted and keyed as mp4, the format
        # Amazon Transcribe reads it as (docs/upload-audio.md).
        ("video/quicktime", "video/quicktime", ".mp4"),
    ],
    ids=["webm-with-parameters", "quicktime"],
)
def test_accepts_supported_type_and_keys_it_with_its_format(
    deployment, uploader, content_type, signed_type, extension
) -> None:
    created: dict = {}
    try:
        response = probe.call(
            deployment,
            uploader,
            CREATE_UPLOAD,
            _upload_input(
                contentType=content_type,
                meetingDateTime="2001-02-03T04:05:06.000Z",
            ),
        )
        assert not response.get("errors"), response.get("errors")
        created = response["data"]["createUploadMeeting"]
        assert created["contentType"] == signed_type
        assert created["uploadKey"].endswith(extension), created["uploadKey"]
    finally:
        if created.get("callId"):
            ddb = deployment.session.client("dynamodb")
            table = deployment.ai_resources["EventSourcingTable"]
            ddb.delete_item(TableName=table, Key=_key("uj#", created["callId"]))


def _store_owned_meeting(deployment, call_id: str, owner: str) -> None:
    stream = _stream_name(deployment.session.client("cloudformation"), deployment.stack_name)
    start = {
        "EventType": "START",
        "CallId": call_id,
        "CustomerPhoneNumber": "Integ Test Participant",
        "SystemPhoneNumber": "LMA Integ Test",
        "AgentId": owner,
        "CreatedAt": datetime.now(timezone.utc).isoformat(),
        "AccessToken": "",
        "IdToken": "",
        "RefreshToken": "",
    }
    deployment.session.client("kinesis").put_record(
        StreamName=stream, Data=json.dumps(start).encode("utf-8"), PartitionKey=call_id
    )
    meeting_cleanup.track(call_id)
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    deadline = time.monotonic() + STORE_TIMEOUT_S
    while time.monotonic() < deadline:
        found = ddb.get_item(TableName=table, Key=_key("c#", call_id), ConsistentRead=True)
        if found.get("Item"):
            return
        time.sleep(1)
    pytest.fail(f"{call_id} was not stored within {STORE_TIMEOUT_S} s")


def test_recording_links_set_the_response_content_type_and_disposition(
    deployment, uploader
) -> None:
    if not deployment.recordings_bucket:
        pytest.skip("the stack names no recordings bucket")
    call_id = f"integ-media-link-{uuid.uuid4().hex[:8]}"
    key = f"lma-audio-recordings/{call_id}.wav"
    bucket = deployment.recordings_bucket
    s3 = deployment.session.client("s3")
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    try:
        _store_owned_meeting(deployment, call_id, uploader.username)
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=b"RIFF integ media link",
            ContentType="audio/x-stored-type",
            ContentDisposition='attachment; filename="stored-name.bin"',
        )
        url = f"https://{bucket}.s3.{deployment.session.region_name}.amazonaws.com/{key}"
        ddb.update_item(
            TableName=table,
            Key=_key("c#", call_id),
            UpdateExpression="SET RecordingUrl = :a, RecordingUrls = :al",
            ExpressionAttributeValues={":a": {"S": url}, ":al": {"L": [{"S": url}]}},
        )
        response = probe.call(deployment, uploader, access.GET_RECORDING_LINKS, {"id": call_id})
        assert not response.get("errors"), response.get("errors")
        links = response["data"]["getMeetingRecordingLinks"]
        assert len(links) == 1, links
        status, headers, _ = access.http("GET", links[0]["Url"])
        assert status == 200
        lowered = {name.lower(): value for name, value in headers.items()}
        assert lowered.get("content-type") == "audio/wav", lowered
        assert lowered.get("content-disposition", "").startswith(
            f'inline; filename="{call_id}.wav"'
        ), lowered
    finally:
        s3.delete_object(Bucket=bucket, Key=key)
        meeting_cleanup.delete_meeting(deployment.stack_name, call_id, session=deployment.session)
