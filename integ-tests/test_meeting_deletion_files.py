# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting deletes its own stored files, and only those, on a deployed stack.

Two meetings are stored through the CallDataStream (START, then the recording
link the transcriber sends), the second with an id that is the first one's
followed by one more character, so that each of the first meeting's file names
begins the second meeting's. Each gets a recording (a WAV and its raw audio)
and the transcript and summary files the summary step writes, written straight
to the recordings bucket under the names the producers use. The first meeting
is then deleted through the meeting controls function's ``deleteMeetings``, as
the meetings list deletes it (meeting_cleanup.py), and the test reads back:

- no version of any of the first meeting's files is left;
- every file of the second meeting is still there.

See docs/privacy-and-data-handling.md (Deleting a meeting). Runs by default: no
Cognito user, no model call, and a few small objects that the test removes,
with both meetings, whatever happens.

    AWS_PROFILE=default .venv/bin/python -m pytest \
        integ-tests/test_meeting_deletion_files.py --stack-name <stack> -s
"""

from __future__ import annotations

import contextlib
import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import meeting_cleanup
import pytest
from kds_pipeline_probe import _stream_name
from meeting_consent_probe import Stack

MEETING_CONTROLS_FUNCTION = "{stack}-MeetingControlsLambda-img"
STORE_TIMEOUT_S = 90
WAV = b"RIFF" + b"\x00" * 40
RAW = b"\x00" * 64


def _posix(name: str) -> str:
    return re.sub(r"_+$", "", re.sub(r"^_+", "", re.sub(r"[^a-zA-Z0-9_.]", "_", name)))


@pytest.fixture(scope="module")
def stack(stack_name, region):
    return Stack.find(stack_name, region)


@pytest.fixture(scope="module")
def prefixes(stack) -> dict[str, str]:
    """The recordings and transcripts prefixes the meeting controls function deletes under."""
    function = MEETING_CONTROLS_FUNCTION.format(stack=stack.name)
    env = stack.session.client("lambda").get_function_configuration(FunctionName=function)[
        "Environment"
    ]["Variables"]
    return {"recordings": env["S3_RECORDINGS_PREFIX"], "transcripts": env["S3_TRANSCRIPTS_PREFIX"]}


def _files(prefixes: dict[str, str], call_id: str) -> dict[str, str]:
    """The keys the producers give the meeting's files: recording link -> key."""
    name = _posix(call_id)
    recordings, transcripts = prefixes["recordings"], prefixes["transcripts"]
    return {
        "wav": f"{recordings}{name}.wav",
        "raw": f"{recordings}{name}.raw",
        "transcript": f"{transcripts}{name}-TRANSCRIPT.txt",
        "transcript metadata": f"{transcripts}{name}-TRANSCRIPT.txt.metadata.json",
        "summary": f"{transcripts}{name}-SUMMARY.txt",
    }


def _versions(stack, key: str) -> list[str]:
    """Every version and delete marker of exactly ``key``."""
    found = []
    for page in (
        stack.session.client("s3")
        .get_paginator("list_object_versions")
        .paginate(Bucket=stack.recordings_bucket, Prefix=key)
    ):
        for entry in page.get("Versions", []) + page.get("DeleteMarkers", []):
            if entry["Key"] == key:
                found.append(entry["VersionId"])
    return found


def _remove(stack, keys) -> None:
    s3 = stack.session.client("s3")
    for key in keys:
        for version in _versions(stack, key):
            with contextlib.suppress(Exception):
                s3.delete_object(Bucket=stack.recordings_bucket, Key=key, VersionId=version)


def _record(stack, call_id: str) -> dict[str, Any] | None:
    pk = {"S": f"c#{call_id}"}
    return (
        stack.session.client("dynamodb")
        .get_item(TableName=stack.event_table, Key={"PK": pk, "SK": pk}, ConsistentRead=True)
        .get("Item")
    )


def _store_meeting(stack, stream: str, call_id: str, recording_key: str) -> None:
    """START the meeting, then link its recording as the transcriber does; wait for both."""
    kinesis = stack.session.client("kinesis")
    url = f"https://{stack.recordings_bucket}.s3.{stack.region}.amazonaws.com/{recording_key}"
    for record in (
        {
            "EventType": "START",
            "CallId": call_id,
            "CustomerPhoneNumber": "Integ Test Participant",
            "SystemPhoneNumber": "LMA Integ Test",
            "AgentId": "integ-test@lma.aws",
            "CreatedAt": datetime.now(UTC).isoformat(),
            "AccessToken": "",
            "IdToken": "",
            "RefreshToken": "",
        },
        {"EventType": "ADD_S3_RECORDING_URL", "CallId": call_id, "RecordingUrl": url},
    ):
        kinesis.put_record(
            StreamName=stream, Data=json.dumps(record).encode("utf-8"), PartitionKey=call_id
        )
    deadline = time.monotonic() + STORE_TIMEOUT_S
    while time.monotonic() < deadline:
        record = _record(stack, call_id) or {}
        if (record.get("RecordingUrl") or {}).get("S") == url:
            return
        time.sleep(1)
    pytest.fail(
        f"{call_id} was not stored with its recording link within {STORE_TIMEOUT_S} s; "
        "the Kinesis -> CallEventProcessor pipeline itself is not working"
    )


def test_deleting_a_meeting_keeps_the_files_of_a_meeting_whose_id_extends_its_own(
    stack, prefixes
) -> None:
    stream = _stream_name(stack.session.client("cloudformation"), stack.name)
    base = f"LMA integ delete {uuid.uuid4().hex[:8]}"
    deleted, kept = base, f"{base}0"
    deleted_files, kept_files = _files(prefixes, deleted), _files(prefixes, kept)
    # Each file name of the deleted meeting begins the other meeting's.
    assert _posix(kept).startswith(_posix(deleted)) and _posix(kept) != _posix(deleted)
    s3 = stack.session.client("s3")
    try:
        for key in [*deleted_files.values(), *kept_files.values()]:
            s3.put_object(
                Bucket=stack.recordings_bucket,
                Key=key,
                Body=WAV if key.endswith(".wav") else RAW,
            )
        _store_meeting(stack, stream, deleted, deleted_files["wav"])
        _store_meeting(stack, stream, kept, kept_files["wav"])

        meeting_cleanup.delete_meeting(stack.name, deleted, region=stack.region, strict=True)

        left = {kind: key for kind, key in deleted_files.items() if _versions(stack, key)}
        assert not left, f"files of the deleted meeting were kept: {left}"
        gone = {kind: key for kind, key in kept_files.items() if not _versions(stack, key)}
        assert not gone, f"files of the other meeting were deleted with it: {gone}"
        assert _record(stack, kept) is not None, "the other meeting's record was deleted"
    finally:
        meeting_cleanup.delete_meeting(stack.name, deleted, region=stack.region)
        meeting_cleanup.delete_meeting(stack.name, kept, region=stack.region)
        _remove(stack, [*deleted_files.values(), *kept_files.values()])
