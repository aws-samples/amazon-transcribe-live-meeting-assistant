# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""``changesSince``: what was published after a cursor, for catch-up and polling.

A client that reconnects asks for what it missed since the cursor its last
``ack`` gave it; a client that polls (where WebSockets are not available) asks
every few seconds. Both read the journal the publisher writes:

* ``call_id`` given: the meeting's journal, after the same access check as
  subscribing (``subscribe.check``'s meeting rule for the fields asked for);
* otherwise ``scope="list"``: the caller's list journal (``j#a#all`` for an
  Admin, ``j#l#<username>`` otherwise), which holds the list-level messages
  that reached them.

Each entry is filtered and projected as a live message would have been, for
each requested field the caller's role may subscribe to. ``since`` is opaque
to the client; entries from five seconds before it are read again, to allow
for clock differences between writers, and the client drops the sequence
numbers it has already seen. ``since=None`` answers only the current cursor.

A page that stops short (``more``) answers a continuation cursor
(``CONTINUE_PREFIX`` + the last sequence number read), from which the next page
reads strictly after that entry, without the overlap: otherwise more than a
page of entries within five seconds would be read again page after page.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Mapping

from lma_access import can_read_meeting, is_admin
from lma_api import errors, specs

from . import keys
from .filters import matches

OVERLAP_MILLIS = 5_000
PAGE_LIMIT = 500
CONTINUE_PREFIX = "after:"


def _head(store, partition: str, now: float) -> str:
    last = store.last(partition)
    return last["SK"] if last else keys.seq_floor(int(now * 1000))


def changes_since(
    store,
    identity: Mapping[str, Any],
    role: str | None,
    *,
    call_id: str | None = None,
    scope: str | None = None,
    since: str | None = None,
    fields: list | None = None,
    read_meeting: Callable[[str], dict | None] | None = None,
    limit: int = PAGE_LIMIT,
    clock=time.time,
) -> dict:
    """``{"items": [{"field", "seq", "data" | "stub"}], "cursor", "more"}``."""
    plans = specs.subscription_map()["subscriptions"]
    wanted = [name for name in (fields or list(plans)) if name in plans]
    wanted = [name for name in wanted if role in plans[name]["roles"]]
    username = identity.get("username")
    if call_id:
        meeting = read_meeting(call_id) if read_meeting else None
        participant_only = role == "Participant"
        if meeting is None or not can_read_meeting(
            identity, meeting, participant_as_entry_only=participant_only
        ):
            raise errors.unauthorized("changesSince", "Query", "meeting-access")
        partition = keys.meeting_journal(call_id)
    elif scope == "list":
        partition = keys.ADMIN_JOURNAL if is_admin(identity) else keys.list_journal(str(username))
    else:
        raise errors.ApiError(
            "changesSince needs CallId or Scope list", "ValidationError", status=400
        )

    now = clock()
    if since is None:
        return {"items": [], "cursor": _head(store, partition, now), "more": False}
    continuing = since.startswith(CONTINUE_PREFIX)
    last_read = since[len(CONTINUE_PREFIX) :] if continuing else since
    millis = keys.seq_millis(last_read)
    if millis is None:
        raise errors.ApiError(
            "Since is not a cursor this API issued", "ValidationError", status=400
        )
    after = last_read if continuing else keys.seq_floor(millis - OVERLAP_MILLIS)
    entries = store.journal(partition, after, limit + 1)
    more = len(entries) > limit
    entries = entries[:limit]
    subscriber = {
        "Username": username,
        "Role": role,
        "Args": {"CallId": call_id} if call_id else {},
    }
    items = []
    for entry in entries:
        payload = json.loads(entry["Payload"]) if entry.get("Payload") else None
        stub = entry.get("Stub") or {}
        for name in entry.get("Fields") or []:
            if name not in wanted:
                continue
            if payload is not None:
                message = payload.get(name)
                if not isinstance(message, dict):
                    continue
                view = {
                    "Owner": entry.get("Owner"),
                    "SharedWith": entry.get("SharedWith"),
                    "Channel": entry.get("Channel"),
                    "CallId": call_id,
                    **message,
                }
                if not matches(plans[name], subscriber, view):
                    continue
                items.append({"field": name, "seq": entry["SK"], "data": message})
            elif name in stub:
                # Too large to keep: name the item, for the client to read it.
                summary = {
                    "Owner": entry.get("Owner"),
                    "SharedWith": entry.get("SharedWith"),
                    **stub[name],
                }
                if matches(plans[name], subscriber, summary):
                    items.append({"field": name, "seq": entry["SK"], "stub": stub[name]})
    if more:
        cursor = CONTINUE_PREFIX + entries[-1]["SK"]
    else:
        cursor = entries[-1]["SK"] if entries else last_read
    return {"items": items, "cursor": cursor, "more": more}
