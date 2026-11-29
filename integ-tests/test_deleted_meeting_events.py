# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Events that arrive for a meeting already deleted, against a live stack.

A meeting can be deleted while its last events are still on the CallDataStream:
its owner deletes it as it ends, or an integration test removes the meeting it
has just checked. Those events can never be applied. The Call Event Processor
drops them, logging that the meeting is not stored, rather than failing their
records, because a failed Kinesis record holds its shard's checkpoint and every
later record of the meetings that share it until its retries run out.

The test stores a meeting, deletes it, and puts its END and recording link on
the stream. It then puts the START of a second meeting with the first one's
partition key, which Kinesis and the event source mapping deliver in order on
the same shard and in the same one of its concurrent batches, behind the
deleted meeting's records. The START is put a moment after them so that it
reaches a later batch than theirs (likely, not guaranteed: a START processed in
the same batch is never held up, and the test then passes whatever the
processor does), and the test measures how long the second meeting takes to be
stored. No
Cognito user and no model call of its own (the END may queue a summary for the
deleted meeting, which finds nothing to store). Self-cleaning.

    AWS_PROFILE=default .venv/bin/python -m pytest \
        integ-tests/test_deleted_meeting_events.py --stack-name <stack> -s
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import boto3
from kds_pipeline_probe import (
    _event_sourcing_table,
    _stack_resources,
    _stream_name,
    cleanup,
)

# How long the second meeting may take to be stored. Processing a START takes
# about a second, and a cold Lambda environment a few more. A record reported as
# failing holds the shard for three deliveries of several seconds each, so two
# of them put the second meeting well past this.
SECOND_MEETING_BUDGET_S = 12.0

# How long to wait for the deleted meeting's records to be picked up before the
# second meeting's START is put, so that it is not delivered in the same batch.
IN_FLIGHT_WAIT_S = 1.5

# How long the processor's log lines take to be searchable.
LOG_WAIT_S = 90


def _meeting_record(ddb: Any, table: str, call_id: str) -> dict[str, Any] | None:
    pk = f"c#{call_id}"
    return ddb.get_item(
        TableName=table, Key={"PK": {"S": pk}, "SK": {"S": pk}}, ConsistentRead=True
    ).get("Item")


def _wait_for_meeting(
    ddb: Any, table: str, call_id: str, timeout_s: float
) -> float | None:
    """Seconds until the meeting record exists, or None if it did not within the timeout."""
    started = time.monotonic()
    while time.monotonic() - started < timeout_s:
        if _meeting_record(ddb, table, call_id):
            return time.monotonic() - started
        time.sleep(0.5)
    return None


def _processor_log_group(session: Any, stack_name: str) -> str:
    cfn = session.client("cloudformation")
    ai_stack = next(
        r["PhysicalResourceId"]
        for r in _stack_resources(cfn, stack_name)
        if r["LogicalResourceId"] == "AISTACK"
    )
    resources = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in _stack_resources(cfn, ai_stack)
    }
    return resources["CallEventProcessorFunctionLogGroup"]


def _log_messages(logs: Any, group: str, start_ms: int, pattern: str) -> list[str]:
    messages: list[str] = []
    paginator = logs.get_paginator("filter_log_events")
    for page in paginator.paginate(
        logGroupName=group, startTime=start_ms, filterPattern=pattern
    ):
        messages.extend(event["message"] for event in page.get("events", []))
    return messages


def _start_event(call_id: str) -> dict[str, Any]:
    return {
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


def test_events_for_a_deleted_meeting_do_not_hold_up_other_meetings(
    stack_name: str, region: str | None
) -> None:
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    kinesis = session.client("kinesis")
    ddb = session.client("dynamodb")
    logs = session.client("logs")
    stream = _stream_name(cfn, stack_name)
    table = _event_sourcing_table(cfn, ddb, stack_name)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    deleted = f"integ-test-deleted-meeting-{stamp}-{suffix}"
    following = f"integ-test-following-meeting-{stamp}-{suffix}"

    def put(record: dict[str, Any]) -> str:
        # Both meetings use the deleted meeting's CallId as the partition key,
        # so every record is on one shard, in this order.
        return kinesis.put_record(
            StreamName=stream,
            Data=json.dumps(record).encode("utf-8"),
            PartitionKey=deleted,
        )["SequenceNumber"]

    try:
        put(_start_event(deleted))
        assert _wait_for_meeting(ddb, table, deleted, 90) is not None, (
            f"the first meeting ({deleted}) was not stored within 90 s; the "
            "Kinesis -> CallEventProcessor pipeline itself is not working"
        )
        cleanup(stack_name, deleted, region=region)
        assert _meeting_record(ddb, table, deleted) is None

        start_ms = int(time.time() * 1000)
        deleted_sequence_numbers = [
            put({"EventType": "END", "CallId": deleted}),
            put(
                {
                    "EventType": "ADD_S3_RECORDING_URL",
                    "CallId": deleted,
                    "RecordingUrl": f"https://example.invalid/lma-audio-recordings/{deleted}.wav",
                }
            ),
        ]
        time.sleep(IN_FLIGHT_WAIT_S)
        put(_start_event(following))

        waited = _wait_for_meeting(ddb, table, following, 120)
        assert waited is not None, (
            f"the meeting put after the deleted meeting's events ({following}) was not "
            "stored within 120 s"
        )
        assert waited <= SECOND_MEETING_BUDGET_S, (
            f"the meeting put after the deleted meeting's events took {waited:.1f} s to be "
            f"stored (budget {SECOND_MEETING_BUDGET_S:.0f} s): the deleted meeting's records "
            "held the shard. Read the CallEventProcessor log for "
            "'reporting Kinesis batch item failures'."
        )
        assert _meeting_record(ddb, table, deleted) is None, (
            "the deleted meeting came back"
        )

        # The processor says why it dropped the records, and reports neither of them.
        group = _processor_log_group(session, stack_name)
        dropped: list[str] = []
        deadline = time.monotonic() + LOG_WAIT_S
        while time.monotonic() < deadline and len(dropped) < 2:
            dropped = [
                m
                for m in _log_messages(logs, group, start_ms, f'"{deleted}"')
                if "for a meeting that is not stored" in m
            ]
            if len(dropped) < 2:
                time.sleep(5)
        assert len(dropped) >= 2, (
            f"expected the END and the recording link of {deleted} to be logged as dropped "
            f"for a meeting that is not stored; found {len(dropped)} such lines (the stack's "
            "LogLevel must be INFO or DEBUG for them to be written)"
        )
        reported = [
            m
            for m in _log_messages(
                logs, group, start_ms, '"reporting Kinesis batch item failures"'
            )
            if any(number in m for number in deleted_sequence_numbers)
        ]
        assert reported == [], (
            f"the deleted meeting's records were reported as failing: {reported}"
        )
    finally:
        # Best effort, and never in place of the assertion that failed.
        for call_id in (following, deleted):
            try:
                cleanup(stack_name, call_id, region=region)
            except Exception as error:  # noqa: BLE001
                print(f"could not remove {call_id}: {error}")
