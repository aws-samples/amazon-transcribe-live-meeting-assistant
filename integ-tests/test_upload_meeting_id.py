# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An upload is always given a meeting ID of its own, on a deployed stack.

See docs/upload-audio.md (the paragraph on the meeting ID). Default run: no
meeting, no Amazon Transcribe job (nothing is uploaded to the presigned URL),
a few seconds, self-cleaning. One throwaway User is created with a permanent
password and no invitation message and signed in through SRP, as in
test_upload_failure_reason.py. A meeting owned by someone else is stored
through the CallDataStream (a START, as the capture clients send), and the User
then starts an upload whose request names that meeting's ID as ``callId``:

- the answer's ``callId`` is a new ID, and the upload job and the presigned key
  are under that ID;
- the other meeting's CallId, Owner and CreatedAt are unchanged, and no upload job is
  stored under its ID.

Teardown deletes the user, both upload jobs if any, and the other meeting.
Needs pycognito and graphql-core (requirements.txt).
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone

import meeting_cleanup
import pytest
import role_access_probe as probe
from kds_pipeline_probe import _stream_name

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

CREATE_UPLOAD = """
mutation CreateUploadMeeting($input: CreateUploadMeetingInput!) {
  createUploadMeeting(input: $input) { callId uploadKey }
}
"""
STORE_TIMEOUT_S = 90


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def uploader(deployment):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = probe.create_role_users(deployment, stamp, accounts=(("idupload", "User"),))
    try:
        (user,) = made
        probe.sign_in(deployment, user)
        yield user
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _key(prefix: str, call_id: str) -> dict:
    return {"PK": {"S": f"{prefix}{call_id}"}, "SK": {"S": f"{prefix}{call_id}"}}


def _item(deployment, prefix: str, call_id: str) -> dict:
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    found = ddb.get_item(TableName=table, Key=_key(prefix, call_id), ConsistentRead=True)
    return found.get("Item") or {}


def _store_meeting(deployment, call_id: str) -> dict:
    """A meeting another account owns, stored as the capture clients store one."""
    stream = _stream_name(deployment.session.client("cloudformation"), deployment.stack_name)
    start = {
        "EventType": "START",
        "CallId": call_id,
        "CustomerPhoneNumber": "Integ Test Participant",
        "SystemPhoneNumber": "LMA Integ Test",
        "AgentId": "integ-test@lma.aws",
        "CreatedAt": datetime.now(timezone.utc).isoformat(),
        "AccessToken": "",
        "IdToken": "",
        "RefreshToken": "",
    }
    deployment.session.client("kinesis").put_record(
        StreamName=stream, Data=json.dumps(start).encode("utf-8"), PartitionKey=call_id
    )
    meeting_cleanup.track(call_id)
    deadline = time.monotonic() + STORE_TIMEOUT_S
    while time.monotonic() < deadline:
        record = _item(deployment, "c#", call_id)
        if record:
            return record
        time.sleep(1)
    pytest.fail(f"{call_id} was not stored within {STORE_TIMEOUT_S} s")


def test_upload_ignores_call_id_from_any_caller(deployment, uploader) -> None:
    existing = f"integ-upload-id-{uuid.uuid4().hex[:8]}"
    created: dict = {}
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    try:
        before = _store_meeting(deployment, existing)
        response = probe.call(
            deployment,
            uploader,
            CREATE_UPLOAD,
            {
                "input": {
                    "callId": existing,
                    "meetingTopic": "Integ upload id",
                    "localSpeakerName": "Integ Uploader",
                    "filename": "recording.mp3",
                    "contentType": "audio/mpeg",
                    "languageCode": "en-US",
                }
            },
        )
        assert not response.get("errors"), response.get("errors")
        created = response["data"]["createUploadMeeting"]
        assert created["callId"] != existing
        assert created["callId"].startswith("Integ-upload-id-"), created["callId"]
        assert f"/{created['callId']}/" in created["uploadKey"]
        assert _item(deployment, "uj#", created["callId"]), "no upload job under the new ID"
        assert not _item(deployment, "uj#", existing), "an upload job was stored under the given ID"
        after = _item(deployment, "c#", existing)
        for field in ("CallId", "Owner", "CreatedAt"):
            assert after.get(field) == before.get(field), f"the other meeting's {field} changed"
    finally:
        for call_id in (created.get("callId"), existing):
            if call_id:
                ddb.delete_item(TableName=table, Key=_key("uj#", call_id))
        meeting_cleanup.delete_meeting(deployment.stack_name, existing, session=deployment.session)
