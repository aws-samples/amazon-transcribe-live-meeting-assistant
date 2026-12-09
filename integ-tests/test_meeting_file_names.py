# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""One meeting at a time holds the file name of its stored files, on a deployed stack.

A meeting's files in S3 are named from its CallId by a rule two CallIds can
share. The meeting table holds each file name for one meeting, in the row
``PK = SK = sn#<file name>`` with the meeting's CallId and the record's
ExpiresAfter (docs/privacy-and-data-handling.md). Two meetings are stored
through the CallDataStream, as the capture clients store one: the first, then a
second whose CallId differs from the first's but has the same file name. The
test reads back:

- the row names the first meeting, with the first meeting's ExpiresAfter;
- storing the second meeting (a backend writer, which is never refused for it)
  leaves the row naming the first;
- deleting the second meeting through ``deleteMeetings`` leaves the row, and
  deleting the first removes it.

A START from a streaming client that would create the second meeting is refused
instead; test_security_access.py checks that, as it needs signed-in users.
Runs by default: no Cognito user, no model call, a few seconds; both meetings
are deleted whatever happens.

    AWS_PROFILE=default .venv/bin/python -m pytest \
        integ-tests/test_meeting_file_names.py --stack-name <stack> -s
"""

from __future__ import annotations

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

STORE_TIMEOUT_S = 90


def _posix(name: str) -> str:
    return re.sub(r"_+$", "", re.sub(r"^_+", "", re.sub(r"[^a-zA-Z0-9_.]", "_", name)))


@pytest.fixture(scope="module")
def stack(stack_name, region):
    return Stack.find(stack_name, region)


def _item(stack, key: str) -> dict[str, Any] | None:
    pk = {"S": key}
    return (
        stack.session.client("dynamodb")
        .get_item(TableName=stack.event_table, Key={"PK": pk, "SK": pk}, ConsistentRead=True)
        .get("Item")
    )


def _store_meeting(stack, stream: str, call_id: str) -> dict[str, Any]:
    start = {
        "EventType": "START",
        "CallId": call_id,
        "CustomerPhoneNumber": "Integ Test Participant",
        "SystemPhoneNumber": "LMA Integ Test",
        "AgentId": "integ-test@lma.aws",
        "CreatedAt": datetime.now(UTC).isoformat(),
        "AccessToken": "",
        "IdToken": "",
        "RefreshToken": "",
    }
    meeting_cleanup.track(call_id)
    stack.session.client("kinesis").put_record(
        StreamName=stream, Data=json.dumps(start).encode("utf-8"), PartitionKey=call_id
    )
    deadline = time.monotonic() + STORE_TIMEOUT_S
    while time.monotonic() < deadline:
        record = _item(stack, f"c#{call_id}")
        if record:
            return record
        time.sleep(1)
    pytest.fail(
        f"{call_id} was not stored within {STORE_TIMEOUT_S} s; "
        "the Kinesis -> CallEventProcessor pipeline itself is not working"
    )


def test_a_file_name_is_held_by_the_first_meeting_until_it_is_deleted(stack) -> None:
    stream = _stream_name(stack.session.client("cloudformation"), stack.name)
    first = f"LMA integ file name {uuid.uuid4().hex[:8]} - 1"
    second = _posix(first)
    assert second != first
    name_key = f"sn#{_posix(first)}"
    try:
        record = _store_meeting(stack, stream, first)
        row = _item(stack, name_key)
        assert row, f"no row holds the file name of {first}"
        assert row["CallId"] == {"S": first}
        assert row.get("ExpiresAfter") == record.get("ExpiresAfter")

        _store_meeting(stack, stream, second)
        assert _item(stack, name_key)["CallId"] == {"S": first}

        meeting_cleanup.delete_meeting(stack.name, second, region=stack.region, strict=True)
        assert _item(stack, name_key)["CallId"] == {"S": first}

        meeting_cleanup.delete_meeting(stack.name, first, region=stack.region, strict=True)
        assert _item(stack, name_key) is None, "the deleted meeting's file name is still held"
    finally:
        meeting_cleanup.delete_meeting(stack.name, second, region=stack.region)
        meeting_cleanup.delete_meeting(stack.name, first, region=stack.region)
