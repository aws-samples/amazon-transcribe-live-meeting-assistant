# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Commands for a meeting's Virtual Participant browser, queued in RealtimeTable.

The meeting assistant's browser control tool (``control_vp_browser``) queues a
command for the meeting's Virtual Participant with ``enqueue``; the Virtual
Participant reads its queue every half second while its MCP command handler
runs (``lma-virtual-participant-stack/backend/src/vp-command-queue.ts``), runs
each command once with its Chrome DevTools MCP client and deletes it.

Items: PK ``vpcmd#<callIdHash>``, SK a sequence number (``keys.SequenceSource``,
so the queue reads in time order), ``Command`` (the command as JSON text),
``CreatedAt`` (epoch seconds) and ``ExpiresAt`` (TTL, ten minutes later). A
command is fire and forget: the tool answers as soon as it is queued, and the
Virtual Participant drops one it finds older than ``STALE_SECONDS``.

``call_id_hash`` is the first 16 hex characters of the CallId's SHA-256, the
same name the earlier channel per meeting used, so the producer and the
consumer agree on it (the TypeScript consumer computes it the same way).
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from . import keys

#: A command the Virtual Participant finds older than this is not run.
STALE_SECONDS = 60
#: The two commands the browser control tool sends (Chrome DevTools MCP tools).
TOOL_NAMES = frozenset({"new_page", "take_screenshot"})

_SEQUENCE = keys.SequenceSource()


def call_id_hash(call_id: str) -> str:
    """The queue's name for a meeting: 16 hex characters of SHA-256(CallId)."""
    return hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:16]


def partition(call_id: str) -> str:
    return keys.vp_commands(call_id_hash(call_id))


def enqueue(
    store: Any,
    call_id: str,
    command: dict,
    *,
    now: float | None = None,
    sequence: keys.SequenceSource | None = None,
) -> str:
    """Queue ``command`` (``commandId``, ``toolName``, ``arguments``) for the
    meeting's Virtual Participant; returns the item's sequence number."""
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("a command names its meeting")
    if command.get("toolName") not in TOOL_NAMES:
        raise ValueError(f"unknown browser command {command.get('toolName')!r}")
    now = time.time() if now is None else now
    seq = (sequence or _SEQUENCE).next()
    store.put(
        {
            "PK": partition(call_id),
            "SK": seq,
            "Command": json.dumps({**command, "CallId": call_id}, separators=(",", ":")),
            "CreatedAt": int(now),
            "ExpiresAt": int(now) + keys.VP_COMMAND_TTL_SECONDS,
        }
    )
    return seq


def pending(store: Any, call_id: str, after: str | None = None) -> list:
    """The meeting's queued commands after ``after`` (all when None), oldest first."""
    return store.query(partition(call_id), after=after)


def remove(store: Any, call_id: str, seq: str) -> None:
    store.delete(partition(call_id), seq)


__all__ = [
    "STALE_SECONDS",
    "TOOL_NAMES",
    "call_id_hash",
    "enqueue",
    "partition",
    "pending",
    "remove",
]
