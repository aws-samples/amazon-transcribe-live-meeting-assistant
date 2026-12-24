# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A session's further recording is linked on the meeting and deleted with it.

When a second connection reaches a capture session that already has its
recording, the WebSocket transcriber stores that connection's audio under a
name of its own (``<name>_<timestamp>.wav``, with its ``.raw``;
``utils/recording-upload.ts``) and links it with an ``ADD_S3_RECORDING_URL``
event that carries ``AdditionalRecording``. The call event processor passes the
flag to ``updateRecordingUrl``, whose resolver (``updateCall.request.vtl``)
appends the link to ``RecordingUrls`` and its session to
``RecordingUrlSessions`` and leaves ``RecordingUrl`` naming the session's first
recording.

Two tests:

- ``test_an_additional_recording_link_is_listed_without_replacing_the_meetings``
  sends the events straight to the CallDataStream, as the transcriber sends
  them, with small WAV and raw files put in the recordings bucket under the
  transcriber's names. It checks the record (``RecordingUrl`` unchanged, both
  links listed under session 1), then deletes the meeting with the meeting
  controls function's ``deleteMeetings``, as the meetings list does, and checks
  no version of any of the four files is left. Runs by default: no Cognito
  user, no model call, seconds.
- ``test_a_second_connection_to_a_session_has_its_recording_linked`` streams
  the bundled two-speaker call twice to one meeting through the live
  transcriber (``ws_stream_probe``), with ``shouldRecordCall`` on each START,
  and checks the same of the record and of the deletion, for the files the
  transcriber stored. Needs a Cognito test user (``cognito_test_user.py``),
  pycognito and websockets (``requirements.txt``), and Meeting Consent off for
  the test user's meetings (a mode that asks for consent refuses a START with
  no consent step). About a minute.

Both need credentials with CloudFormation read, Kinesis put on the
CallDataStream, DynamoDB read on the EventSourcing table, S3 read, write and
delete on the recordings bucket, and invoke on the meeting controls function.
The meetings and every file are removed whatever happens.

    AWS_PROFILE=default .venv/bin/python -m pytest \
        integ-tests/test_session_recording_links.py --stack-name <stack> -s
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlparse

import cognito_test_user
import meeting_cleanup
import pytest
from kds_pipeline_probe import _stream_name
from meeting_consent_probe import Stack, read_meeting, wait_for

STORE_TIMEOUT_S = 90
#: The transcriber's link is written after the recording is uploaded at END.
LINK_TIMEOUT_S = 150
STREAM_SECONDS = 6.0
WAV = b"RIFF" + b"\x00" * 40
RAW = b"\x00" * 64


def _posix(name: str) -> str:
    return re.sub(r"_+$", "", re.sub(r"^_+", "", re.sub(r"[^a-zA-Z0-9_.]", "_", name)))


@pytest.fixture(scope="module")
def stack(stack_name, region):
    return Stack.find(stack_name, region)


def _recordings_prefix(stack) -> str:
    function = f"{stack.name}-MeetingControlsLambda-img"
    env = stack.session.client("lambda").get_function_configuration(FunctionName=function)[
        "Environment"
    ]["Variables"]
    return env["S3_RECORDINGS_PREFIX"]


def _url(stack, key: str) -> str:
    return f"https://{stack.recordings_bucket}.s3.{stack.region}.amazonaws.com/{key}"


def _key(url: str) -> str:
    return unquote(urlparse(url).path.lstrip("/"))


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


def _with_raw(keys) -> list[str]:
    """Each WAV key with the raw audio the transcriber stores beside it."""
    return [k for key in keys for k in (key, key[: -len(".wav")] + ".raw")]


def _put(stack, stream: str, record: dict[str, Any]) -> None:
    stack.session.client("kinesis").put_record(
        StreamName=stream,
        Data=json.dumps(record).encode("utf-8"),
        PartitionKey=record["CallId"],
    )


def _listed(meeting: dict[str, Any] | None, count: int) -> dict[str, Any] | None:
    """The meeting once it lists ``count`` recording links, else None."""
    if meeting and len(meeting.get("RecordingUrls") or []) >= count:
        return meeting
    return None


def _assert_linked_under_session_one(meeting: dict[str, Any], own: str, further: str) -> None:
    assert meeting.get("RecordingUrl") == own, (
        f"RecordingUrl is {meeting.get('RecordingUrl')!r}; the session's first recording "
        f"{own!r} should have stayed the meeting's recording"
    )
    links = meeting.get("RecordingUrls") or []
    sessions = meeting.get("RecordingUrlSessions") or []
    assert len(links) == len(sessions), f"links {links} and sessions {sessions} are out of step"
    paired = dict(zip(links, sessions))
    assert own in paired and further in paired, f"RecordingUrls {links} lacks one of the two"
    assert paired[own] == 1 and paired[further] == 1, f"sessions {paired}"


def _delete_and_assert_files_gone(stack, call_id: str, keys: list[str]) -> None:
    meeting_cleanup.delete_meeting(stack.name, call_id, region=stack.region, strict=True)
    left = [key for key in keys if _versions(stack, key)]
    assert not left, f"files of the deleted meeting were kept: {left}"


def test_an_additional_recording_link_is_listed_without_replacing_the_meetings(stack) -> None:
    stream = _stream_name(stack.session.client("cloudformation"), stack.name)
    prefix = _recordings_prefix(stack)
    call_id = f"LMA integ recording links {uuid.uuid4().hex[:8]}"
    name = _posix(call_id)
    own_key = f"{prefix}{name}.wav"
    further_key = f"{prefix}{name}_{datetime.now(UTC).strftime('%Y-%m-%dT%H-%M-%S-000Z')}.wav"
    keys = _with_raw([own_key, further_key])
    own, further = _url(stack, own_key), _url(stack, further_key)
    s3 = stack.session.client("s3")
    try:
        for key in keys:
            s3.put_object(
                Bucket=stack.recordings_bucket,
                Key=key,
                Body=WAV if key.endswith(".wav") else RAW,
            )
        _put(
            stack,
            stream,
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
        )
        _put(
            stack,
            stream,
            {"EventType": "ADD_S3_RECORDING_URL", "CallId": call_id, "RecordingUrl": own},
        )
        if not wait_for(
            lambda: (read_meeting(stack, call_id) or {}).get("RecordingUrl") == own,
            timeout=STORE_TIMEOUT_S,
            interval=1,
        ):
            pytest.fail(
                f"{call_id} was not stored with its recording link within {STORE_TIMEOUT_S} s; "
                "the Kinesis -> CallEventProcessor pipeline itself is not working"
            )
        # The transcriber's event for a session's further recording.
        _put(
            stack,
            stream,
            {
                "EventType": "ADD_S3_RECORDING_URL",
                "CallId": call_id,
                "RecordingUrl": further,
                "AdditionalRecording": True,
            },
        )
        meeting = wait_for(
            lambda: _listed(read_meeting(stack, call_id), 2), timeout=STORE_TIMEOUT_S, interval=1
        )
        assert meeting, f"{call_id} did not list the further recording within {STORE_TIMEOUT_S} s"
        _assert_linked_under_session_one(meeting, own, further)

        _delete_and_assert_files_gone(stack, call_id, keys)
    finally:
        meeting_cleanup.delete_meeting(stack.name, call_id, region=stack.region)
        _remove(stack, keys)


def _require_streaming(region) -> None:
    if not cognito_test_user.available(region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    for module in ("pycognito", "websockets"):
        try:
            importlib.import_module(module)
        except ImportError:
            pytest.skip(f"{module} not installed (pip install -r integ-tests/requirements.txt)")


def test_a_second_connection_to_a_session_has_its_recording_linked(stack) -> None:
    _require_streaming(stack.region)
    from ws_stream_probe import run_probe

    stream_args = {
        "region": stack.region,
        "verify_transcription": False,
        "stream_seconds": STREAM_SECONDS,
        "start_fields": {"shouldRecordCall": True},
    }
    first = run_probe(stack.name, call_id_prefix="recording-links-probe", **stream_args)
    call_id = first["call_id"]
    keys: list[str] = []
    try:
        assert first["connected"], f"the first stream for {call_id} did not stay open"
        meeting = wait_for(
            lambda: (m := read_meeting(stack, call_id)) and m.get("RecordingUrl") and m,
            timeout=LINK_TIMEOUT_S,
        )
        assert meeting, (
            f"{call_id} has no RecordingUrl after its first connection; the START may have been "
            "refused (a Meeting Consent mode other than off refuses a START without a consent step)"
        )
        own = meeting["RecordingUrl"]
        keys = _with_raw([_key(own)])

        second = run_probe(stack.name, call_id=call_id, **stream_args)
        assert second["connected"], f"the second stream for {call_id} did not stay open"
        meeting = wait_for(lambda: _listed(read_meeting(stack, call_id), 2), timeout=LINK_TIMEOUT_S)
        assert meeting, (
            f"{call_id} did not list the second connection's recording within {LINK_TIMEOUT_S} s: "
            f"RecordingUrls is {(read_meeting(stack, call_id) or {}).get('RecordingUrls')}"
        )
        further = next(url for url in meeting["RecordingUrls"] if url != own)
        keys = _with_raw([_key(own), _key(further)])
        own_name = _key(own)[: -len(".wav")]
        assert _key(further).startswith(f"{own_name}_"), (
            f"the second recording {_key(further)} is not stored beside {_key(own)}"
        )
        _assert_linked_under_session_one(meeting, own, further)
        stored = [key for key in keys if _versions(stack, key)]
        assert stored == keys, f"the transcriber stored only {stored} of {keys}"

        # Removed after both links are written, so a link write does not
        # re-create the meeting row.
        time.sleep(2)
        _delete_and_assert_files_gone(stack, call_id, keys)
    finally:
        meeting_cleanup.delete_meeting(stack.name, call_id, region=stack.region)
        _remove(stack, keys)
