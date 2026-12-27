# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The local deployment's stand-in for the call data stream (Amazon Kinesis).

On a stack, the WebSocket transcriber and the meeting assistant's and
summary's orchestrators put meeting events on a Kinesis data stream, and
Lambda hands batches of them to the call event processor. Locally,
``StreamQueue`` holds the records in memory and one thread hands them to the
call event processor in order, in batches of up to ``batch_size``, in the
event shape Lambda's Kinesis event source mapping uses. Records the processor
reports in ``batchItemFailures`` are handed to it again from the first one
(as Lambda does for a shard), up to ``max_attempts`` times, then dropped with
a log line.

``kinesis_response`` answers the Kinesis JSON protocol (``PutRecord``,
``PutRecords``) for a client in another container, such as the transcriber,
whose ``AWS_ENDPOINT_URL_KINESIS`` names this server's internal listener.
"""

from __future__ import annotations

import base64
import itertools
import json
import logging
import threading
import time
from collections import deque
from typing import Any, Callable

LOGGER = logging.getLogger("lma.local.stream")

SHARD_ID = "shardId-000000000000"
#: Kinesis sequence numbers are large decimal strings that increase within a shard.
_SEQUENCE_BASE = 49_650_000_000_000_000_000_000_000_000_000_000_000_000_000_000


class StreamQueue:
    """Records in, batches of Kinesis events out (see the module docstring)."""

    def __init__(
        self,
        consume: Callable[[dict], Any],
        *,
        stream_name: str,
        region: str,
        account: str = "000000000000",
        batch_size: int = 100,
        batch_window: float = 0.2,
        max_attempts: int = 3,
    ) -> None:
        self.consume = consume
        self.stream_arn = f"arn:aws:kinesis:{region}:{account}:stream/{stream_name}"
        self.region = region
        self.batch_size = batch_size
        self.batch_window = batch_window
        self.max_attempts = max_attempts
        self._records: deque = deque()
        self._counter = itertools.count(1)
        self._ready = threading.Condition()
        self._stopped = False
        self._thread: threading.Thread | None = None
        self.delivered = 0
        self.dropped = 0

    def put(self, records: list) -> list:
        """Queue ``[{"Data": bytes, "PartitionKey": str}]``; their sequence numbers."""
        numbers = []
        with self._ready:
            for record in records:
                sequence = str(_SEQUENCE_BASE + next(self._counter))
                self._records.append(
                    {
                        "sequence": sequence,
                        "data": bytes(record.get("Data") or b""),
                        "key": str(record.get("PartitionKey") or ""),
                        "arrived": time.time(),
                        "attempts": 0,
                    }
                )
                numbers.append(sequence)
            self._ready.notify_all()
        return numbers

    def event(self, batch: list) -> dict:
        """Lambda's Kinesis event for ``batch``."""
        return {
            "Records": [
                {
                    "kinesis": {
                        "kinesisSchemaVersion": "1.0",
                        "partitionKey": r["key"],
                        "sequenceNumber": r["sequence"],
                        "data": base64.b64encode(r["data"]).decode("ascii"),
                        "approximateArrivalTimestamp": r["arrived"],
                    },
                    "eventSource": "aws:kinesis",
                    "eventVersion": "1.0",
                    "eventID": f"{SHARD_ID}:{r['sequence']}",
                    "eventName": "aws:kinesis:record",
                    "awsRegion": self.region,
                    "eventSourceARN": self.stream_arn,
                }
                for r in batch
            ]
        }

    def _take(self) -> list:
        with self._ready:
            while not self._records and not self._stopped:
                self._ready.wait()
            if self._stopped:
                return []
        # A short window, so one batch carries a burst rather than one record each.
        time.sleep(self.batch_window)
        with self._ready:
            batch = []
            while self._records and len(batch) < self.batch_size:
                batch.append(self._records.popleft())
            return batch

    def process(self, batch: list) -> None:
        """Hand one batch to the consumer, retrying what it reports failed."""
        while batch:
            for record in batch:
                record["attempts"] += 1
            try:
                answer = self.consume(self.event(batch)) or {}
                failures = [
                    f.get("itemIdentifier")
                    for f in (answer.get("batchItemFailures") or [])
                    if isinstance(f, dict)
                ]
            except Exception:  # noqa: BLE001 - the whole batch is retried, as Lambda does
                LOGGER.exception("the call event processor failed on a batch of %d", len(batch))
                failures = [batch[0]["sequence"]]
            if not failures:
                self.delivered += len(batch)
                return
            first = next((i for i, r in enumerate(batch) if r["sequence"] in failures), 0)
            self.delivered += first
            batch = batch[first:]
            if batch[0]["attempts"] >= self.max_attempts:
                LOGGER.error(
                    "dropping record %s (partition %s) after %d attempts",
                    batch[0]["sequence"],
                    batch[0]["key"],
                    batch[0]["attempts"],
                )
                self.dropped += 1
                batch = batch[1:]

    def run(self) -> None:
        while not self._stopped:
            batch = self._take()
            if batch:
                self.process(batch)

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="lma-local-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._ready:
            self._stopped = True
            self._ready.notify_all()

    def pending(self) -> int:
        with self._ready:
            return len(self._records)


JSON_CONTENT_TYPE = "application/x-amz-json-1.1"


def kinesis_response(queue: StreamQueue, target: str, body: bytes) -> tuple:
    """(status, JSON body) for one Kinesis JSON-protocol request."""
    operation = (target or "").rpartition(".")[2]
    try:
        request = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return 400, {"__type": "SerializationException", "message": "body is not JSON"}
    try:
        if operation == "PutRecord":
            (sequence,) = queue.put(
                [
                    {
                        "Data": base64.b64decode(request.get("Data") or ""),
                        "PartitionKey": request.get("PartitionKey"),
                    }
                ]
            )
            return 200, {"ShardId": SHARD_ID, "SequenceNumber": sequence}
        if operation == "PutRecords":
            numbers = queue.put(
                [
                    {
                        "Data": base64.b64decode(r.get("Data") or ""),
                        "PartitionKey": r.get("PartitionKey"),
                    }
                    for r in request.get("Records") or []
                ]
            )
            return 200, {
                "FailedRecordCount": 0,
                "Records": [{"ShardId": SHARD_ID, "SequenceNumber": n} for n in numbers],
            }
    except (ValueError, TypeError):
        return 400, {"__type": "InvalidArgumentException", "message": "Data is not base64"}
    return 400, {
        "__type": "UnknownOperationException",
        "message": f"{operation or 'the operation'} is not available in the local deployment",
    }


__all__ = ["JSON_CONTENT_TYPE", "SHARD_ID", "StreamQueue", "kinesis_response"]
