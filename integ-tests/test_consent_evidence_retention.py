# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Consent evidence images are kept as long as their meeting record, on a deployed stack.

See docs/meeting-consent.md (how evidence images are stored and kept). Three
checks:

1. The meetings table's stream passes the REMOVE records DynamoDB's time to
   live makes for meeting records to the meeting controls function (the
   deployed event source mapping and its filter).
2. The ``ConsentEvidenceRetention`` lifecycle rule on the recordings bucket, the
   backstop, is longer than the stack's ``MeetingRecordExpirationInDays``.
3. The meeting controls function, given such a REMOVE record for a meeting that
   no longer exists, deletes every version and delete marker in the meeting's
   evidence folder and nothing outside it. The record is a synthetic one,
   shaped as DynamoDB sends it, and the function is invoked with it directly.

What this does not cover: an actual expiry. DynamoDB removes an expired item
within a few days of its ``ExpiresAfter``, at a time no test can choose, so the
step from the expiry to the stream record is covered by check 1 (the filter)
and not by watching a record expire. Deleting a meeting deletes its images
before its record, as before; the unit tests in
lma-ai-stack/source/lambda_functions/meeting_controls_resolver cover both paths.

Runs by default: it writes only a few small objects under a synthetic
meeting's evidence folder, which no meeting record names, and removes every
version of them afterwards.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
import uuid

import meeting_consent_probe
import pytest

#: The meeting controls function, named after the main stack (lma-ai-stack.yaml).
MEETING_CONTROLS_FUNCTION = "{stack}-MeetingControlsLambda-img"
TTL_IDENTITY = {"type": "Service", "principalId": "dynamodb.amazonaws.com"}
#: Days past the meeting record's retention the backstop allows at the least
#: (EVIDENCE_BACKSTOP_MARGIN_DAYS in lma-main.yaml is 14).
MIN_MARGIN_DAYS = 7
IMAGE = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


def _posix(name: str) -> str:
    return re.sub(r"_+$", "", re.sub(r"^_+", "", re.sub(r"[^a-zA-Z0-9_.]", "_", name)))


@pytest.fixture(scope="module")
def stack(stack_name, region):
    return meeting_consent_probe.Stack.find(stack_name, region)


def _parameter(stack, name: str) -> str:
    [described] = stack.session.client("cloudformation").describe_stacks(StackName=stack.name)[
        "Stacks"
    ]
    values = {p["ParameterKey"]: p.get("ParameterValue") for p in described.get("Parameters", [])}
    assert name in values, f"{stack.name} has no {name} parameter"
    return values[name]


def _versions_under(stack, prefix: str) -> list[tuple[str, str]]:
    """Every version and delete marker under ``prefix``, as (key, version)."""
    s3 = stack.session.client("s3")
    found = []
    for page in s3.get_paginator("list_object_versions").paginate(
        Bucket=stack.recordings_bucket, Prefix=prefix
    ):
        for entry in page.get("Versions", []) + page.get("DeleteMarkers", []):
            found.append((entry["Key"], entry["VersionId"]))
    return found


def _remove_all(stack, prefix: str) -> None:
    s3 = stack.session.client("s3")
    for key, version in _versions_under(stack, prefix):
        with contextlib.suppress(Exception):
            s3.delete_object(Bucket=stack.recordings_bucket, Key=key, VersionId=version)


def test_the_meetings_stream_passes_expired_meeting_records_to_meeting_controls(stack) -> None:
    stream_arn = stack.session.client("dynamodb").describe_table(TableName=stack.event_table)[
        "Table"
    ]["LatestStreamArn"]
    function = MEETING_CONTROLS_FUNCTION.format(stack=stack.name)
    mappings = stack.session.client("lambda").list_event_source_mappings(
        EventSourceArn=stream_arn, FunctionName=function
    )["EventSourceMappings"]
    assert len(mappings) == 1, (
        f"expected one mapping of the meetings stream to {function}: {mappings}"
    )
    [mapping] = mappings
    assert mapping["State"] in ("Enabled", "Enabling", "Updating"), mapping["State"]
    patterns = [
        json.loads(f["Pattern"]) for f in (mapping.get("FilterCriteria") or {}).get("Filters", [])
    ]
    expected = {
        "eventName": ["REMOVE"],
        "userIdentity": {"type": ["Service"], "principalId": [{"prefix": "dynamodb."}]},
        "dynamodb": {"Keys": {"PK": {"S": [{"prefix": "c#"}]}, "SK": {"S": [{"prefix": "c#"}]}}},
    }
    assert expected in patterns, (
        f"no filter passes time-to-live removals of meeting records (a stack deployed "
        f"before evidence followed the meeting record has none): {patterns}"
    )


def test_the_evidence_lifecycle_rule_outlasts_the_meeting_record(stack) -> None:
    record_days = float(_parameter(stack, "MeetingRecordExpirationInDays"))
    rules = stack.session.client("s3").get_bucket_lifecycle_configuration(
        Bucket=stack.recordings_bucket
    )["Rules"]
    found = [r for r in rules if r.get("ID") == "ConsentEvidenceRetention"]
    assert len(found) == 1, f"no ConsentEvidenceRetention rule on {stack.recordings_bucket}"
    [rule] = found
    assert rule["Status"] == "Enabled", rule
    days = rule["Expiration"]["Days"]
    assert days >= math.ceil(record_days) + MIN_MARGIN_DAYS, (
        f"evidence expires after {days} days, meeting records are kept {record_days}; "
        "a stack deployed before evidence followed the meeting record still has the "
        "TranscriptionExpirationInDays rule"
    )


def test_an_expired_meeting_record_deletes_every_version_of_its_evidence(stack) -> None:
    call_id = f"LMA integ evidence ttl {uuid.uuid4().hex[:8]}"
    folder = f"lma-consent-evidence/{_posix(call_id)}/"
    # A meeting whose id begins the same way: its folder must be left alone.
    neighbour = f"lma-consent-evidence/{_posix(call_id)}0/"
    s3 = stack.session.client("s3")
    bucket = stack.recordings_bucket
    try:
        for body in (IMAGE, IMAGE + b"\x00"):
            s3.put_object(
                Bucket=bucket, Key=f"{folder}chat-0001.jpg", Body=body, ContentType="image/jpeg"
            )
        s3.put_object(
            Bucket=bucket, Key=f"{folder}chat-0002.jpg", Body=IMAGE, ContentType="image/jpeg"
        )
        s3.delete_object(Bucket=bucket, Key=f"{folder}chat-0002.jpg")
        s3.put_object(
            Bucket=bucket, Key=f"{neighbour}chat-0001.jpg", Body=IMAGE, ContentType="image/jpeg"
        )
        written = _versions_under(stack, folder)
        assert len(written) == 4, f"expected 3 versions and a delete marker, found {written}"

        pk = f"c#{call_id}"
        event = {
            "Records": [
                {
                    "eventName": "REMOVE",
                    "eventSource": "aws:dynamodb",
                    "userIdentity": TTL_IDENTITY,
                    "dynamodb": {
                        "Keys": {"PK": {"S": pk}, "SK": {"S": pk}},
                        "SequenceNumber": "1",
                        "StreamViewType": "NEW_IMAGE",
                    },
                }
            ]
        }
        function = MEETING_CONTROLS_FUNCTION.format(stack=stack.name)
        response = stack.session.client("lambda").invoke(
            FunctionName=function,
            InvocationType="RequestResponse",
            Payload=json.dumps(event).encode("utf-8"),
        )
        body = json.loads(response["Payload"].read() or b"null")
        assert not response.get("FunctionError"), f"{function} failed: {body}"
        assert body == {"batchItemFailures": []}, body

        left = _versions_under(stack, folder)
        assert left == [], f"{len(left)} version(s) kept, e.g. {left[:2]}"
        assert len(_versions_under(stack, neighbour)) == 1, "another meeting's evidence was deleted"
    finally:
        _remove_all(stack, folder)
        _remove_all(stack, neighbour)
