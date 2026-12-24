#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""End-to-end tests for Kinesis partial batch reporting (no AWS calls).

The handler is driven over the *real* batch processor from the transcript
enrichment layer: only the AWS clients, the AppSync session and the per-record
mutation are replaced. That is the point of this file — record decoding, the
failure bookkeeping and the mapping between a failing mutation and its record all
come from the layer, so stubbing the layer would leave nothing under test.

It therefore needs the Lambda's runtime dependencies (Powertools, gql and the
layer's own imports) to be importable, and skips itself where they are not — the
lint/test environment the root Makefile's setup-python target builds installs the
lint tooling only. ``test_batch_item_failures.py`` covers the same module's
decision logic with no such requirement, so the contract stays verified
everywhere.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

HERE = Path(__file__).parent
# The function imports appsync_utils / transcript_batch_processor from the
# transcript enrichment Lambda layer, which is on the path at runtime only.
LAYER = HERE.parents[1] / "lambda_layers" / "transcript_enrichment_layer"
CONFIG_LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"
for path in (str(HERE), str(LAYER), str(CONFIG_LAYER)):
    if path not in sys.path:
        sys.path.insert(0, path)

os.environ.setdefault("LMA_API_URL", "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod")
os.environ.setdefault("STATE_DYNAMODB_TABLE_NAME", "event-sourcing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")

_BOTO3_SESSION = mock.MagicMock()

try:
    with mock.patch("boto3.Session", return_value=_BOTO3_SESSION):
        import lambda_function  # noqa: E402
except ModuleNotFoundError as exc:  # pragma: no cover - depends on the environment
    pytest.skip(
        f"needs the Lambda's runtime dependencies; {exc.name} is not installed. "
        "test_batch_item_failures.py covers the reporting contract without them.",
        allow_module_level=True,
    )


class _FakeAppsyncClient:
    """Stands in for AppsyncAioGqlClient; yields an unused session."""

    async def __aenter__(self):
        return mock.MagicMock()

    async def __aexit__(self, *_args):
        return False


class _RecordingSqsClient:
    """Captures send_message calls; optionally fails them."""

    def __init__(self, error: Exception | None = None) -> None:
        self.messages: List[Dict[str, Any]] = []
        self._error = error

    def send_message(self, QueueUrl: str, MessageBody: str) -> Dict:  # noqa: N803
        if self._error:
            raise self._error
        self.messages.append({"queue_url": QueueUrl, "body": json.loads(MessageBody)})
        return {"MessageId": "test-message-id"}


def kinesis_event(sequence_numbers: List[str], payloads: List[Any] | None = None) -> Dict:
    """Builds a Kinesis batch, one record per sequence number."""
    if payloads is None:
        payloads = [{"EventType": "END", "CallId": f"call-{number}"} for number in sequence_numbers]
    records = []
    for sequence_number, payload in zip(sequence_numbers, payloads):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        records.append(
            {
                "eventSource": "aws:kinesis",
                "eventID": f"shardId-000000000000:{sequence_number}",
                "kinesis": {
                    "kinesisSchemaVersion": "1.0",
                    "partitionKey": "pk",
                    "sequenceNumber": sequence_number,
                    "data": base64.b64encode(raw).decode("ascii"),
                    "approximateArrivalTimestamp": 1700000000.0,
                },
            }
        )
    return {"Records": records}


def invoke(event: Dict, failing_call_ids: set[str] | None = None) -> Dict:
    """Runs the handler, failing the mutation for the given CallIds."""
    failing = failing_call_ids or set()

    async def fake_mutation(*, message, **_kwargs):
        if message.get("CallId") in failing:
            raise RuntimeError(f"mutation failed for {message.get('CallId')}")
        return {"ok": True}

    context = mock.MagicMock()
    context.function_name = "CallEventProcessor"
    context.memory_limit_in_mb = 3000
    context.invoked_function_arn = (
        "arn:aws:lambda:us-east-1:123456789012:function:CallEventProcessor"
    )
    context.aws_request_id = "test-request-id"

    with (
        mock.patch.object(lambda_function, "APPSYNC_CLIENT", _FakeAppsyncClient()),
        mock.patch.object(lambda_function, "execute_process_event_api_mutation", fake_mutation),
    ):
        return lambda_function.handler(event, context)


def test_a_fully_successful_batch_reports_no_failures() -> None:
    response = invoke(kinesis_event(["100", "200", "300"]))

    assert response == {"batchItemFailures": []}


def test_a_single_failure_reports_that_record_sequence_number() -> None:
    event = kinesis_event(["100", "200", "300"])

    response = invoke(event, failing_call_ids={"call-200"})

    assert response == {"batchItemFailures": [{"itemIdentifier": "200"}]}


def test_an_all_failing_batch_reports_the_lowest_sequence_number() -> None:
    event = kinesis_event(["100", "200", "300"])

    response = invoke(event, failing_call_ids={"call-100", "call-200", "call-300"})

    assert response == {"batchItemFailures": [{"itemIdentifier": "100"}]}


def test_several_failures_report_only_the_earliest_of_them() -> None:
    """Kinesis resumes from the lowest reported number, so one entry suffices."""
    event = kinesis_event(["100", "200", "300", "400"])

    response = invoke(event, failing_call_ids={"call-200", "call-400"})

    assert response == {"batchItemFailures": [{"itemIdentifier": "200"}]}


def test_an_undecodable_record_is_not_reported_as_a_failure() -> None:
    """A record that will never decode must not hold up the rest of the shard."""
    event = kinesis_event(
        ["100", "200", "300"],
        payloads=[
            {"EventType": "END", "CallId": "call-100"},
            b"this is not json",
            {"EventType": "END", "CallId": "call-300"},
        ],
    )

    response = invoke(event)

    assert response == {"batchItemFailures": []}


def test_an_undecodable_record_does_not_mask_a_later_transient_failure() -> None:
    event = kinesis_event(
        ["100", "200", "300"],
        payloads=[
            b"this is not json",
            {"EventType": "END", "CallId": "call-200"},
            {"EventType": "END", "CallId": "call-300"},
        ],
    )

    response = invoke(event, failing_call_ids={"call-300"})

    assert response == {"batchItemFailures": [{"itemIdentifier": "300"}]}


def test_an_undecodable_record_is_copied_to_the_discarded_records_queue() -> None:
    """The skip is durable: the shard, sequence number and raw payload are kept."""
    event = kinesis_event(
        ["100", "200"],
        payloads=[b"this is not json", {"EventType": "END", "CallId": "call-200"}],
    )
    sqs = _RecordingSqsClient()

    with (
        mock.patch.object(lambda_function, "SQS_CLIENT", sqs),
        mock.patch.object(
            lambda_function, "DISCARDED_RECORDS_QUEUE_URL", "https://sqs.invalid/queue"
        ),
    ):
        response = invoke(event)

    assert response == {"batchItemFailures": []}
    assert len(sqs.messages) == 1
    message = sqs.messages[0]
    assert message["queue_url"] == "https://sqs.invalid/queue"
    assert message["body"]["sequenceNumber"] == "100"
    assert message["body"]["shardId"] == "shardId-000000000000"
    assert base64.b64decode(message["body"]["data"]) == b"this is not json"


def test_a_discarded_records_queue_failure_does_not_fail_the_invocation() -> None:
    """The record was already skipped; failing would redeliver good records."""
    from botocore.exceptions import ClientError

    event = kinesis_event(["100", "200"], payloads=[b"not json", {"CallId": "call-200"}])
    sqs = _RecordingSqsClient(
        error=ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "SendMessage")
    )

    with (
        mock.patch.object(lambda_function, "SQS_CLIENT", sqs),
        mock.patch.object(
            lambda_function, "DISCARDED_RECORDS_QUEUE_URL", "https://sqs.invalid/queue"
        ),
    ):
        response = invoke(event)

    assert response == {"batchItemFailures": []}


def test_a_batch_level_failure_reports_the_first_record_in_the_batch() -> None:
    """An error that belongs to no single record retries the whole batch."""
    event = kinesis_event(["100", "200", "300"])

    class _FailingAppsyncClient:
        async def __aenter__(self):
            raise RuntimeError("cannot reach AppSync")

        async def __aexit__(self, *_args):
            return False

    context = mock.MagicMock()
    with mock.patch.object(lambda_function, "APPSYNC_CLIENT", _FailingAppsyncClient()):
        response = lambda_function.handler(event, context)

    assert response == {"batchItemFailures": [{"itemIdentifier": "100"}]}


def test_an_empty_batch_reports_no_failures() -> None:
    assert invoke({"Records": []}) == {"batchItemFailures": []}


def test_the_runs_a_batch_queued_are_invoked_after_all_its_records_are_processed() -> None:
    """A live run reads the stored segments, so it waits for the whole batch."""
    order: List[str] = []

    async def mutation(*, message, **_kwargs):
        order.append(f"processed {message.get('CallId')}")
        return {"ok": True}

    context = mock.MagicMock()
    context.function_name = "CallEventProcessor"
    context.invoked_function_arn = (
        "arn:aws:lambda:us-east-1:123456789012:function:CallEventProcessor"
    )
    with (
        mock.patch.object(lambda_function, "APPSYNC_CLIENT", _FakeAppsyncClient()),
        mock.patch.object(lambda_function, "execute_process_event_api_mutation", mutation),
        mock.patch.object(
            lambda_function, "queue_pending_live_runs", lambda: order.append("runs queued")
        ),
    ):
        lambda_function.handler(kinesis_event(["100", "200"]), context)
    assert order[-1] == "runs queued" and order.count("runs queued") == 1
    assert sorted(order[:-1]) == ["processed call-100", "processed call-200"]


def test_the_runs_a_batch_queued_are_invoked_when_the_batch_fails() -> None:
    queued: List[str] = []

    async def failing(**_kwargs):
        raise RuntimeError("the batch failed")

    with (
        mock.patch.object(lambda_function, "process_event", failing),
        mock.patch.object(
            lambda_function, "queue_pending_live_runs", lambda: queued.append("runs queued")
        ),
        pytest.raises(RuntimeError),
    ):
        lambda_function._handle(kinesis_event(["100"]))  # noqa: SLF001 - the handler's body
    assert queued == ["runs queued"]


# ── events for a meeting that is not stored ──────────────────────────────────


def invoke_real_dispatch(
    event: Dict, failing_call_ids: set[str], not_stored: set[str]
) -> tuple[Dict, List[Any]]:
    """Runs the handler through the real per-record wrapper.

    Only the event body and the read that confirms a meeting is gone are
    replaced: the body fails for ``failing_call_ids``, and the read says the
    meeting is not stored for ``not_stored``. The batch processor, the set of
    meetings the batch starts and the drop decision are the deployed ones.
    Returns the response and, per record, its CallId and whether its meeting
    writes keep their retries.
    """
    cep = sys.modules["event_processor.call_event_processor"]
    seen_started: List[Any] = []

    async def body(*, message, retry_put_condition, **_kwargs):
        seen_started.append((message.get("CallId"), retry_put_condition))
        if message.get("CallId") in failing_call_ids:
            raise RuntimeError(f"write failed for {message.get('CallId')}")
        return {"successes": [{"ok": True}], "errors": []}

    async def not_stored_read(call_id, _session):
        return call_id in not_stored

    context = mock.MagicMock()
    context.function_name = "CallEventProcessor"
    context.invoked_function_arn = (
        "arn:aws:lambda:us-east-1:123456789012:function:CallEventProcessor"
    )
    with (
        mock.patch.object(lambda_function, "APPSYNC_CLIENT", _FakeAppsyncClient()),
        mock.patch.object(cep, "_process_event_api_mutation", body),
        mock.patch.object(cep, "is_meeting_not_stored", not_stored_read),
    ):
        response = lambda_function.handler(event, context)
    return response, seen_started


def test_events_for_a_deleted_meeting_do_not_hold_up_the_rest_of_the_batch() -> None:
    """The END of a meeting already deleted is dropped; nothing is reported."""
    event = kinesis_event(
        ["100", "200", "300"],
        payloads=[
            {"EventType": "END", "CallId": "deleted"},
            {"EventType": "ADD_TRANSCRIPT_SEGMENT", "CallId": "live"},
            {"EventType": "END", "CallId": "live"},
        ],
    )

    response, _seen = invoke_real_dispatch(
        event, failing_call_ids={"deleted"}, not_stored={"deleted"}
    )

    assert response == {"batchItemFailures": []}


def test_a_failure_for_a_stored_meeting_is_still_reported() -> None:
    """Only a meeting confirmed absent is dropped; a stored one is redelivered."""
    event = kinesis_event(
        ["100", "200"],
        payloads=[
            {"EventType": "END", "CallId": "deleted"},
            {"EventType": "END", "CallId": "stored"},
        ],
    )

    response, _seen = invoke_real_dispatch(
        event, failing_call_ids={"deleted", "stored"}, not_stored={"deleted"}
    )

    assert response == {"batchItemFailures": [{"itemIdentifier": "200"}]}


def test_an_event_for_a_meeting_the_batch_starts_is_reported_and_keeps_its_retries() -> None:
    """Its record may simply not be written yet: START runs concurrently with it.

    The START is written in camelCase, as some producers send it, and succeeds;
    the END fails and is reported even though a read finds no meeting.
    """
    event = kinesis_event(
        ["100", "200"],
        payloads=[
            {"eventType": "START", "callId": "new"},
            {"EventType": "END", "CallId": "new"},
        ],
    )

    response, seen = invoke_real_dispatch(event, failing_call_ids={"new"}, not_stored={"new"})

    assert response == {"batchItemFailures": [{"itemIdentifier": "200"}]}
    assert seen and all(keeps_retries for _call_id, keeps_retries in seen), seen


def test_writes_for_a_meeting_started_earlier_are_not_retried_on_their_condition() -> None:
    event = kinesis_event(["100"], payloads=[{"EventType": "END", "CallId": "earlier"}])

    _response, seen = invoke_real_dispatch(event, failing_call_ids=set(), not_stored=set())

    assert seen == [("earlier", False)]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
