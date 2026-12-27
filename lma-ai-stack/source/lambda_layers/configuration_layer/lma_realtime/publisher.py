# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Publishing a mutation's result to its subscribers, right after the write.

``Publisher.publish(mutation, result)`` (or ``publish_batch`` for several
results of one mutation, as the call event processor writes them):

1. finds the subscription fields the mutation feeds (``subscription_map.json``);
2. projects the result onto each field's return type (for the Participant
   transcript, onto the fields its resolver allowed);
3. records it in the journal: the meeting's (``j#m#<CallId>``) and, for
   list-level fields, the owner's and each SharedWith entry's (``j#l#...``)
   and the Admins' (``j#a#all``), so a list-level message costs two writes plus
   one per SharedWith entry (list-level fields are the low-rate ones: meetings
   and Virtual Participants created, shared, deleted); transcript partials and
   the chat tokens before an answer's completion marker are not recorded. An
   entry holds a reference to the item each message was made from, not the
   message (``references``), so what changesSince answers is read from the
   item as it is then, and nothing deleted is answered;
4. reads the subscriptions naming the meeting and those naming none, keeps the
   ones the message reaches (``filters.matches``), and sends each one frame:
   ``{"type": "data", "id", "seq", "data"}``, or ``"batch"`` when several
   messages of one call reach it (split into as many frames as keep each
   under 120 KB). A message over 120 KB on its own is sent as a ``stub``
   naming the item, for the client to read it again.

Within a batch only the last partial of each transcript segment is sent
(finals always are). A subscription whose token expired more than five minutes
ago is sent ``reauth`` and its connection's items are deleted; a connection
that has gone has its items deleted.

Publishing never fails the write that preceded it: errors are logged and
counted in the ``RealtimePublishFailures`` metric. Every result is journaled;
sending stops at the time budget (1.5 s by default), and what was not sent by
then is counted as failed and left for the clients to read with changesSince.

``revoke_meeting`` closes subscriptions to a meeting whose sharing changed or
which was deleted; ``revoke_user`` closes a user's connections after a role
change or deletion.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Iterable

from lma_access import published_shared_with, shared_with_entries
from lma_api import specs

from . import keys, references
from .filters import matches
from .sender import ConnectionGone, Sender
from .store import Store
from .subscribe import still_allowed

LOGGER = logging.getLogger(__name__)

MAX_FRAME_BYTES = 120_000
MAX_JOURNAL_PAYLOAD_BYTES = 64_000
TOKEN_GRACE_SECONDS = 300
#: The metric each failure is counted in (metrics_utils.catalogue holds the same name).
FAILURE_METRIC = "RealtimePublishFailures"


@dataclass
class Report:
    """What one publish did. Updated from the sending threads under ``lock``."""

    sent: int = 0
    journaled: int = 0
    failures: int = 0
    #: Connections whose send was still running at the time budget: delivered
    #: later if the process keeps running, and never if it is frozen first (a
    #: Lambda that returns); logged, not counted as failures.
    late: int = 0
    gone: list = field(default_factory=list)
    reauth: list = field(default_factory=list)
    over_budget: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, name: str, amount: int = 1) -> None:
        with self.lock:
            setattr(self, name, getattr(self, name) + amount)


def _dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _stub_ref(message: dict) -> dict:
    return references.stub_ref(message)


def _twice(work):
    """``work()``, tried a second time if the first raises; None if both do."""
    for attempt in (1, 2):
        try:
            return work()
        except Exception:  # noqa: BLE001
            if attempt == 2:
                LOGGER.exception("realtime store call failed twice")
    return None


def coalesce(mutation: str, results: list) -> list:
    """The results of a batch worth sending: for transcript segments, only the
    last partial of each segment, and every final, in their order."""
    if mutation != "addTranscriptSegment":
        return list(results)
    last_partial: dict = {}
    for index, result in enumerate(results):
        if isinstance(result, dict) and result.get("IsPartial"):
            last_partial[(result.get("CallId"), result.get("SegmentId"))] = index
    return [
        result
        for index, result in enumerate(results)
        if not (isinstance(result, dict) and result.get("IsPartial"))
        or last_partial.get((result.get("CallId"), result.get("SegmentId"))) == index
    ]


class Publisher:
    def __init__(
        self,
        store: Store,
        sender: Sender,
        *,
        sequence: keys.SequenceSource | None = None,
        clock=time.time,
        workers: int = 16,
        budget_seconds: float = 1.5,
        journal: bool = True,
    ) -> None:
        self.store = store
        self.sender = sender
        self.sequence = sequence or keys.SequenceSource(clock=clock)
        self.clock = clock
        self.workers = workers
        self.budget_seconds = budget_seconds
        self.journal_enabled = journal

    # ── messages ────────────────────────────────────────────────────────────

    @staticmethod
    def message(field_name: str, plan: dict, result: Any) -> Any:
        return references.project(field_name, plan, result)

    def _journal(self, mutation: str, seq: str, result: dict, messages: dict, plans: dict) -> int:
        """Record the result in its journals: a reference to each field's item
        (``references``), not the message, except for the fields whose
        messages are only identifiers and an answer's completion marker."""
        if not self.journal_enabled or mutation in specs.subscription_map().get(
            "not_journaled", []
        ):
            return 0
        partitions: dict = {}
        for field_name, message in messages.items():
            plan = plans[field_name]
            if plan.get("journal_finals_only") and result.get("IsPartial"):
                continue
            if plan.get("journal_complete_only") and not result.get("IsComplete"):
                continue
            if not plan.get("journal"):
                continue
            recorded = references.reference(field_name, result, message)
            if recorded is None:
                LOGGER.warning("realtime: %s has nothing to journal for %s", mutation, field_name)
                continue
            for scope in plan.get("journal", []):
                if scope == "meeting" and result.get("CallId"):
                    partitions.setdefault(keys.meeting_journal(result["CallId"]), {})[
                        field_name
                    ] = recorded
                elif scope == "list":
                    partitions.setdefault(keys.ADMIN_JOURNAL, {})[field_name] = recorded
                    readers = set(shared_with_entries(result.get("SharedWith")))
                    if isinstance(result.get("Owner"), str) and result["Owner"]:
                        readers.add(result["Owner"])
                    for user in readers:
                        partitions.setdefault(keys.list_journal(user), {})[field_name] = recorded
        written = 0
        now = self.clock()
        for partition, recorded in partitions.items():
            body = _dumps(recorded)
            if len(body) > MAX_JOURNAL_PAYLOAD_BYTES:
                # An inline message too large to keep: its keys only.
                recorded = {
                    name: ({"stub": references.stub_ref(ref["inline"])} if "inline" in ref else ref)
                    for name, ref in recorded.items()
                }
                body = _dumps(recorded)
            attributes: dict = {
                "Fields": sorted(recorded),
                "Owner": result.get("Owner"),
                "SharedWith": published_shared_with(result.get("SharedWith")),
                "Channel": result.get("Channel"),
                "Mutation": mutation,
                "Refs": body.decode("utf-8"),
            }
            self.store.put_journal(
                partition,
                seq,
                attributes,
                now=now,
                ttl_seconds=references.ttl_seconds(recorded),
            )
            written += 1
        return written

    # ── publishing ──────────────────────────────────────────────────────────

    def publish(self, mutation: str, result: Any) -> Report:
        return self.publish_batch(mutation, [result])

    def publish_batch(self, mutation: str, results: Iterable[Any]) -> Report:
        report = Report()
        started = self.clock()
        try:
            self._publish(mutation, coalesce(mutation, list(results)), report, started)
        except Exception:  # noqa: BLE001 - never fail the write that preceded
            LOGGER.exception("realtime publish of %s failed", mutation)
            report.add("failures")
        self._metric(report.failures)
        return report

    def _publish(self, mutation: str, results: list, report: Report, started: float) -> None:
        subscription_map = specs.subscription_map()
        fields = subscription_map["mutations"].get(mutation) or []
        if not fields or not results:
            return
        plans = {name: subscription_map["subscriptions"][name] for name in fields}
        # (connection, subscription id) -> [{"seq", "data"}, ...]
        outgoing: dict = {}
        cache: dict = {}
        now = self.clock()
        expired: set = set()
        skipped = 0
        for result in results:
            if not isinstance(result, dict):
                continue
            seq = self.sequence.next()
            messages = {name: self.message(name, plans[name], result) for name in fields}
            # Every result is journaled, whatever the time: a client that missed
            # a message reads it from there.
            report.add("journaled", self._journal(mutation, seq, result, messages, plans))
            if self.clock() - started > self.budget_seconds:
                skipped += 1
                continue
            call_id = result.get("CallId")
            for name in fields:
                message = messages[name]
                if not isinstance(message, dict):
                    continue
                # Filtered on the whole result (the Participant transcript is
                # matched on a SharedWith it does not carry), sent as projected.
                view = {**result, **message}
                key = (name, call_id)
                if key not in cache:
                    cache[key] = self.store.subscriptions(name, call_id)
                for subscription in cache[key]:
                    connection = subscription.get("ConnId")
                    token_exp = subscription.get("TokenExp")
                    if (
                        isinstance(token_exp, (int, float))
                        and token_exp + TOKEN_GRACE_SECONDS < now
                    ):
                        expired.add(connection)
                        continue
                    if not matches(plans[name], subscription, view):
                        continue
                    target = (connection, subscription.get("SubId"))
                    outgoing.setdefault(target, []).append({"seq": seq, "data": message})
        if skipped:
            # Journaled, not sent live: the clients read them with changesSince.
            report.over_budget = True
            report.add("failures", skipped)
            LOGGER.warning(
                "realtime publish of %s: %d results journaled but not sent, at the time budget",
                mutation,
                skipped,
            )
        report.reauth.extend(sorted(expired))
        self._send_all(outgoing, report, started, expired)

    def _frames(self, subscription_id: str, items: list) -> list:
        """The frames that carry ``items`` to one subscription: as few as fit
        MAX_FRAME_BYTES each, in order; an item too large on its own is a stub."""
        frames: list = []
        batch: list = []

        def flush() -> None:
            if not batch:
                return
            if len(batch) == 1:
                frames.append({"type": "data", "id": subscription_id, **batch[0]})
            else:
                frames.append({"type": "data", "id": subscription_id, "batch": list(batch)})
            batch.clear()

        for item in items:
            single = {"type": "data", "id": subscription_id, **item}
            if len(_dumps(single)) > MAX_FRAME_BYTES:
                flush()
                frames.append(
                    {
                        "type": "stub",
                        "id": subscription_id,
                        "seq": item["seq"],
                        "ref": _stub_ref(item["data"]),
                    }
                )
                continue
            candidate = {"type": "data", "id": subscription_id, "batch": [*batch, item]}
            if batch and len(_dumps(candidate)) > MAX_FRAME_BYTES:
                flush()
            batch.append(item)
        flush()
        return frames

    def _send_frame(self, connection: str, frame: dict, report: Report) -> None:
        try:
            self.sender.post(connection, _dumps(frame))
            report.add("sent")
        except ConnectionGone:
            with report.lock:
                report.gone.append(connection)
        except Exception:  # noqa: BLE001
            LOGGER.exception("realtime post to a connection failed")
            report.add("failures")

    def _send_all(self, outgoing: dict, report: Report, started: float, expired: set) -> None:
        if not outgoing and not expired:
            return
        by_connection: dict = {}
        for (connection, subscription_id), items in outgoing.items():
            by_connection.setdefault(connection, []).extend(self._frames(subscription_id, items))
        for connection in expired:
            # Sent with the data frames, under the same deadline.
            by_connection.setdefault(connection, []).append({"type": "reauth"})

        self._deliver(by_connection, report, started)
        for connection in expired:
            try:
                self.store.delete_connection(connection)
            except Exception:  # noqa: BLE001
                LOGGER.exception("deleting an expired connection failed")
        self._forget(report.gone)

    def _forget(self, gone: list) -> None:
        """Delete the items of connections that have gone."""
        if gone:
            # Normal for a page that has just closed; logged so that a
            # subscriber that stops receiving can be traced to it.
            LOGGER.info(
                "realtime: %d connections had gone; their subscriptions were removed",
                len(set(gone)),
            )
        for connection in set(gone):
            try:
                self.store.delete_connection(connection)
            except Exception:  # noqa: BLE001
                LOGGER.exception("deleting a gone connection failed")

    def _deliver(self, by_connection: dict, report: Report, started: float) -> None:
        """Send each connection its frames, in parallel, until the time budget."""
        if not by_connection:
            return

        def send(connection: str, frames: list) -> None:
            for frame in frames:
                self._send_frame(connection, frame, report)

        remaining = max(self.budget_seconds - (self.clock() - started), 0.05)
        # Not a `with` block: leaving one waits for every send, which would hold
        # the write past its budget. Sends not started by the deadline are
        # cancelled and counted as failures. Ones already running finish on
        # their own after this returns: a late failure is only logged, and a
        # connection found gone then is left to its TTL.
        pool = ThreadPoolExecutor(max_workers=min(self.workers, len(by_connection)))
        futures = [pool.submit(send, c, f) for c, f in by_connection.items()]
        _, pending = wait(futures, timeout=remaining)
        pool.shutdown(wait=False, cancel_futures=True)
        if pending:
            report.over_budget = True
            cancelled = sum(1 for future in pending if future.cancelled())
            if cancelled:
                report.add("failures", cancelled)
                LOGGER.warning("realtime: %d sends cancelled at the time budget", cancelled)
            running = len(pending) - cancelled
            if running:
                report.add("late", running)
                LOGGER.warning(
                    "realtime: %d sends still running at the time budget; "
                    "they are not delivered if this process is frozen first",
                    running,
                )

    @staticmethod
    def _metric(failures: int, sink=print) -> None:
        """One CloudWatch embedded-metric record of ``RealtimePublishFailures``,
        in the namespace every LMA metric uses (``METRIC_NAMESPACE``, as
        ``lma_events`` writes its metrics; nothing when it is unset), with no
        dimensions, so a dashboard reads one series per stack. Never raises.

        Printed rather than written with Powertools: the configuration layer has
        no third-party dependencies (it serves functions of both architectures).
        """
        namespace = os.environ.get("METRIC_NAMESPACE", "").strip()
        if not namespace or failures <= 0:
            return
        try:
            sink(
                json.dumps(
                    {
                        "_aws": {
                            "Timestamp": int(time.time() * 1000),
                            "CloudWatchMetrics": [
                                {
                                    "Namespace": namespace,
                                    "Dimensions": [[]],
                                    "Metrics": [{"Name": FAILURE_METRIC, "Unit": "Count"}],
                                }
                            ],
                        },
                        FAILURE_METRIC: failures,
                    }
                )
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning("could not write the RealtimePublishFailures metric record")

    def count_failures(self, failures: int = 1) -> None:
        """Count realtime work that failed outside a publish (for callers)."""
        self._metric(failures)

    # ── revocation ──────────────────────────────────────────────────────────

    def revoke_meeting(self, call_id: str, meeting: dict | None) -> list:
        """Close the subscriptions to ``call_id`` that its sharing no longer allows
        (all of them when ``meeting`` is None: deleted). Returns the closed ones."""
        return self.revoke_meetings([(call_id, meeting)])

    def revoke_meetings(self, meetings: list) -> list:
        """``revoke_meeting`` for several (call_id, meeting) pairs at once.

        The subscriptions are deleted first, so nothing more reaches them; the
        ``complete`` frames for all of them are then sent under one time budget,
        as a publish's are. A failure with one meeting or subscription is
        counted and the others are still handled; the frames collected are
        always sent."""
        started = self.clock()
        subscription_map = specs.subscription_map()["subscriptions"]
        closed = []
        frames: dict = {}
        report = Report()
        for call_id, meeting in meetings:
            reason = "deleted" if meeting is None else "revoked"
            for name, plan in subscription_map.items():
                if not any(arg["name"] == "CallId" for arg in plan["args"]):
                    continue
                partition = keys.subscription_partition(name, call_id)
                subscriptions = _twice(lambda: self.store.query(partition))
                if subscriptions is None:
                    LOGGER.error("reading subscriptions to revoke failed twice")
                    report.add("failures")
                    continue
                for subscription in subscriptions:
                    if meeting is not None and still_allowed(plan, subscription, meeting):
                        continue
                    connection, subscription_id = subscription["ConnId"], subscription["SubId"]
                    deleted = _twice(
                        lambda: (
                            self.store.delete_subscription_of(
                                connection, subscription_id, name, call_id
                            )
                            or True
                        )
                    )
                    if deleted is None:
                        # The subscription could not be removed: the whole
                        # connection is closed instead, so it receives nothing
                        # more; the client reconnects and subscribes again,
                        # which checks the meeting afresh.
                        LOGGER.error(
                            "deleting a revoked subscription failed twice; closing its connection"
                        )
                        report.add("failures")
                        if not self._close_connection(connection):
                            report.add("failures")
                        continue
                    frames.setdefault(connection, []).append(
                        {"type": "complete", "id": subscription_id, "reason": reason}
                    )
                    closed.append((name, connection, subscription_id))
        self._deliver(frames, report, started)
        self._forget(report.gone)
        self._metric(report.failures)
        return closed

    def _close_connection(self, connection: str) -> bool:
        """Close a connection and delete its items; False if either failed."""
        ok = True
        try:
            self.sender.close(connection)
        except Exception:  # noqa: BLE001
            LOGGER.exception("closing a connection failed")
            ok = False
        try:
            self.store.delete_connection(connection)
        except Exception:  # noqa: BLE001
            LOGGER.exception("deleting a closed connection failed")
            ok = False
        return ok

    def revoke_user(self, username: str) -> list:
        """Record that ``username``'s tokens issued until now are refused, and close
        their connections (the client reconnects with a new token). A failure
        with one connection is counted and the others are still closed."""
        self.store.revoke_user(username, now=self.clock())
        closed = []
        failures = 0
        for connection in self.store.connections_of(username):
            try:
                self.sender.close(connection)
            except Exception:  # noqa: BLE001
                LOGGER.exception("closing a connection failed")
                failures += 1
            try:
                self.store.delete_connection(connection)
            except Exception:  # noqa: BLE001
                LOGGER.exception("deleting a closed connection failed")
                failures += 1
            closed.append(connection)
        self._metric(failures)
        return closed
