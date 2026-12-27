# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The keys of RealtimeTable's items, and the journal's sequence numbers.

====================  ==============================  ==================================
Item                  PK                              SK
====================  ==============================  ==================================
connection            ``c#<connectionId>``            ``meta``
subscription          ``s#<field>#m#<CallId>``, or    ``<connectionId>#<subscriptionId>``
                      ``s#<field>#*`` (no meeting)
back-reference        ``c#<connectionId>``            ``s#<field>#<subscriptionId>#<scope>``
subscription id       ``c#<connectionId>``            ``id#<subscriptionId>``
meeting journal       ``j#m#<CallId>``                ``<seq>``
list journal          ``j#l#<username>``              ``<seq>``
Admins' list journal  ``j#a#all``                     ``<seq>``
user revocation       ``u#<username>``                ``revoked``
VP command            ``vpcmd#<callIdHash>``          ``<seq>``
====================  ==============================  ==================================

A sequence number is ``<13-digit epoch milliseconds>-<6-character writer
id>-<6-digit counter>``: it sorts as text in time order (to the millisecond;
writers' clocks may differ, which changesSince allows for by overlapping), and
two writers never produce the same one.

A subscription id is chosen by the client and must match ``SUBSCRIPTION_ID``
(it is part of keys); a CallId may hold any character, so it is the last part
of every key that holds it.
"""

from __future__ import annotations

import itertools
import re
import secrets
import threading
import time

ANY_MEETING = "*"
SUBSCRIPTION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
#: The Admins' list journal has a partition of its own, outside the per-user
#: ``j#l#<username>`` space.
ADMIN_JOURNAL = "j#a#all"

CONNECTION_TTL_SECONDS = 2 * 3600 + 15 * 60
JOURNAL_TTL_SECONDS = 24 * 3600
#: An assistant answer's completion marker, the one journal entry that holds
#: content (references.SHORT_LIVED): long enough for the page to recover an
#: answer whose last chunks were not delivered (ANSWER_QUIET_MS times
#: ANSWER_CATCH_UPS in use-strands-chat-bridge.js is two minutes).
CHAT_ANSWER_TTL_SECONDS = 15 * 60
REVOCATION_TTL_SECONDS = 2 * 3600
VP_COMMAND_TTL_SECONDS = 10 * 60


def connection(connection_id: str) -> dict:
    return {"PK": f"c#{connection_id}", "SK": "meta"}


def _scope(call_id: str | None) -> str:
    """A meeting's scope is ``m#<CallId>``, so no CallId (``*`` included) can be
    the scope of the subscriptions that name no meeting."""
    return f"m#{call_id}" if call_id else ANY_MEETING


def subscription_partition(field: str, call_id: str | None) -> str:
    return f"s#{field}#{_scope(call_id)}"


def subscription(field: str, call_id: str | None, connection_id: str, subscription_id: str) -> dict:
    return {
        "PK": subscription_partition(field, call_id),
        "SK": f"{connection_id}#{subscription_id}",
    }


def back_reference(
    connection_id: str, field: str, call_id: str | None, subscription_id: str
) -> dict:
    return {
        "PK": f"c#{connection_id}",
        "SK": f"s#{field}#{subscription_id}#{_scope(call_id)}",
    }


def subscription_claim(connection_id: str, subscription_id: str) -> dict:
    return {"PK": f"c#{connection_id}", "SK": f"id#{subscription_id}"}


def meeting_journal(call_id: str) -> str:
    return f"j#m#{call_id}"


def list_journal(username: str) -> str:
    return f"j#l#{username}"


def revocation(username: str) -> dict:
    return {"PK": f"u#{username}", "SK": "revoked"}


def vp_commands(call_id_hash: str) -> str:
    return f"vpcmd#{call_id_hash}"


class SequenceSource:
    """Sequence numbers for one writer (one process)."""

    def __init__(self, writer_id: str | None = None, clock=time.time) -> None:
        self.writer_id = (writer_id or secrets.token_hex(3))[:6]
        self._clock = clock
        self._counter = itertools.count()
        self._lock = threading.Lock()

    def next(self) -> str:
        with self._lock:
            count = next(self._counter) % 1_000_000
        millis = int(self._clock() * 1000)
        return f"{millis:013d}-{self.writer_id}-{count:06d}"


def seq_millis(seq: str) -> int | None:
    head = (seq or "").split("-", 1)[0]
    return int(head) if head.isdigit() else None


def seq_floor(millis: int) -> str:
    """The lowest sequence number at ``millis``: every seq of that millisecond
    or later sorts after it."""
    return f"{max(millis, 0):013d}-"
