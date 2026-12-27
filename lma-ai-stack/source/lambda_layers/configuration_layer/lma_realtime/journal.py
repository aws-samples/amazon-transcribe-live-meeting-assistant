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

The journal holds references, not content (``references``): for each
requested field the caller's role may subscribe to, the item an entry names is
read from its table at the time of the read (``read_items``, consistently),
and projected and filtered as a live message would have been. An item that has
been deleted since -- with its meeting, by the transcript deletion, by its
retention period (``ExpiresAfter`` passed, whether or not DynamoDB has removed
it yet) -- is not answered, and an item named by several entries of a page is
answered once, at the last of them, as it is now. Whiteboards and the consent
record are answered as a ``stub`` the client reads again with the field's
query. The few fields kept inline are identifiers, and an assistant answer's
completion marker, which is answered for ``keys.CHAT_ANSWER_TTL_SECONDS``
after it was written and not after the meeting's transcript was deleted. An
entry past its own ``ExpiresAt`` is not answered either. ``since`` is opaque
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
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from lma_access import can_read_meeting, is_admin
from lma_api import errors, specs

from . import keys, references
from .filters import matches

LOGGER = logging.getLogger(__name__)

OVERLAP_MILLIS = 5_000
PAGE_LIMIT = 500
#: The largest item answered as data; a larger one is answered as a stub
#: (the same limit as publisher.MAX_JOURNAL_PAYLOAD_BYTES on an inline message).
MAX_ITEM_BYTES = 64_000
#: The most an answer holds: well under Lambda's 6 MB response.
PAGE_BYTES = 4_000_000
CONTINUE_PREFIX = "after:"


def _dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _page_cut(items: list, entries: list) -> tuple | None:
    """Where an answer over PAGE_BYTES stops: (how many items are kept, the
    index of the last entry the page covers), or None when it fits.

    Items are in the order of the entries that gave them, so the cut is made
    at an entry boundary and the next page, which reads after that entry,
    answers the rest. The first entry's items are always kept."""
    position = {entry["SK"]: index for index, entry in enumerate(entries)}
    total = 0
    for item in items:
        total += len(_dumps(item))
        if total <= PAGE_BYTES:
            continue
        stop = max(position.get(item["seq"], 0), 1)
        kept = sum(1 for each in items if position.get(each["seq"], 0) < stop)
        return (kept, stop - 1) if kept < len(items) else None
    return None


def _past(value: Any, now: float) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value <= now


def _iso_millis(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _transcript_deleted_millis(meeting: Mapping[str, Any] | None) -> int | None:
    """When the meeting's transcript was last deleted (transcript_deletion's
    ``TranscriptDeletionLastRunAt``, or ``TranscriptDeletedAt``), in epoch ms."""
    if not isinstance(meeting, Mapping):
        return None
    stamps = [
        _iso_millis(meeting.get(name))
        for name in ("TranscriptDeletionLastRunAt", "TranscriptDeletedAt")
    ]
    stamps = [stamp for stamp in stamps if stamp is not None]
    return max(stamps) if stamps else None


def _references(entry: Mapping[str, Any]) -> dict:
    """field -> what the entry recorded for it (``references.reference``).

    An entry in the format of pre-release builds of the realtime API (on
    development and staging stacks only; no release wrote it) carries the
    messages (``Payload``) or their keys (``Stub``): only their keys are used,
    except for the inline fields, so it is answered as a new entry is. Such
    entries expire within 24 hours of the update, after which this branch can
    be removed."""
    if entry.get("Refs"):
        try:
            refs = json.loads(entry["Refs"])
        except ValueError:
            return {}
        return refs if isinstance(refs, dict) else {}
    try:
        payload = json.loads(entry["Payload"]) if entry.get("Payload") else {}
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    stubs = entry.get("Stub") if isinstance(entry.get("Stub"), Mapping) else {}
    found = {}
    for name in entry.get("Fields") or []:
        if isinstance(payload.get(name), Mapping):
            ref = references.reference(name, payload[name], payload[name])
        elif isinstance(stubs.get(name), Mapping):
            ref = references.reference(name, stubs[name], stubs[name])
            if ref is not None and "inline" in ref:
                ref = {"stub": stubs[name]}
        else:
            ref = None
        if ref is not None:
            found[name] = ref
    return found


def _read_rows(read_items: Callable[[str, list], list] | None, wanted: dict) -> dict:
    """key_id -> the item, read now, for every key in ``wanted`` (table -> key_id -> key)."""
    found: dict = {}
    if not wanted:
        return found
    if read_items is None:
        LOGGER.warning("changesSince has no source tables to read; referenced items are left out")
        return found
    for table, by_id in wanted.items():
        names = None
        for item in read_items(table, list(by_id.values())) or []:
            if not isinstance(item, Mapping):
                continue
            names = names or sorted(next(iter(by_id.values())))
            if all(name in item for name in names):
                found[references.key_id(table, {n: item[n] for n in names})] = item
    return found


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
    read_items: Callable[[str, list], list] | None = None,
    limit: int = PAGE_LIMIT,
    clock=time.time,
) -> dict:
    """``{"items": [{"field", "seq", "data" | "stub"}], "cursor", "more"}``."""
    plans = specs.subscription_map()["subscriptions"]
    wanted = [name for name in (fields or list(plans)) if name in plans]
    wanted = [name for name in wanted if role in plans[name]["roles"]]
    username = identity.get("username")
    meeting = None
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
    deleted_until = _transcript_deleted_millis(meeting) if call_id else None
    # First pass: what each entry recorded for the fields asked for, and the
    # items to read.
    recorded = []
    wanted_rows: dict = {}

    def want(table: str, key: dict) -> None:
        wanted_rows.setdefault(table, {})[references.key_id(table, key)] = key

    for entry in entries:
        if _past(entry.get("ExpiresAt"), now):
            # Past its retention; DynamoDB removes it some time later.
            continue
        written = keys.seq_millis(entry["SK"]) or 0
        for name, ref in _references(entry).items():
            if name not in wanted:
                continue
            if name in references.SHORT_LIVED and (
                written / 1000 + references.SHORT_LIVED[name] <= now
                or (deleted_until is not None and written <= deleted_until)
            ):
                continue
            row = ref.get("row") if isinstance(ref, dict) else None
            if isinstance(row, dict) and isinstance(row.get("key"), dict):
                want(row.get("table"), row["key"])
                meeting_key = references.meeting_of(name, row["key"])
                if meeting_key and not call_id:
                    want(references.EVENT_SOURCING, meeting_key)
            recorded.append((entry, name, ref))
    found = _read_rows(read_items, wanted_rows)
    # Second pass: each reference answered as a live message would have been.
    items = []
    latest: dict = {}
    for entry, name, ref in recorded:
        plan = plans[name]
        row = ref.get("row") if isinstance(ref, dict) else None
        if isinstance(row, dict):
            if not isinstance(row.get("key"), dict):
                continue
            identity_of = references.key_id(row["table"], row["key"])
            item = found.get(identity_of)
            if item is None or references.expired(item, now):
                continue  # deleted, or past its retention
            if plan.get("journal_finals_only") and item.get("IsPartial"):
                continue
            owner_meeting = None
            meeting_key = references.meeting_of(name, row["key"])
            if meeting_key:
                owner_meeting = (
                    meeting
                    if call_id
                    else found.get(references.key_id(references.EVENT_SOURCING, meeting_key))
                )
                if owner_meeting is None:
                    continue  # the meeting is gone
            prepared = references.prepare(name, item, owner_meeting)
            message = references.project(name, plan, prepared)
            if not isinstance(message, dict):
                continue
            view = {**prepared, **({"CallId": call_id} if call_id else {}), **message}
            if not matches(plan, subscriber, view):
                continue
            answer: dict = {"field": name, "seq": entry["SK"], "data": message}
            if len(_dumps(message)) > MAX_ITEM_BYTES:
                # Too large for one item of the answer: named, for the client
                # to read it with the field's query.
                answer = {"field": name, "seq": entry["SK"], "stub": references.stub_ref(message)}
            # The item as it is now, once: at the last entry that named it.
            latest[(name, identity_of)] = len(items)
            items.append(((name, identity_of), answer))
        elif isinstance(ref, dict) and isinstance(ref.get("stub"), dict):
            # Read again by the client, with the field's query.
            summary = {
                "Owner": entry.get("Owner"),
                "SharedWith": entry.get("SharedWith"),
                **ref["stub"],
            }
            if matches(plan, subscriber, summary):
                once = (name, references.key_id("stub", ref["stub"]))
                latest[once] = len(items)
                items.append((once, {"field": name, "seq": entry["SK"], "stub": ref["stub"]}))
        elif isinstance(ref, dict) and isinstance(ref.get("inline"), dict):
            message = ref["inline"]
            view = {
                "Owner": entry.get("Owner"),
                "SharedWith": entry.get("SharedWith"),
                "Channel": entry.get("Channel"),
                "CallId": call_id,
                **message,
            }
            if matches(plan, subscriber, view):
                items.append((None, {"field": name, "seq": entry["SK"], "data": message}))
    items = [item for index, (key, item) in enumerate(items) if key is None or latest[key] == index]
    # An answer of at most PAGE_BYTES: one that would be larger stops before the
    # entry that takes it over, and the next page continues from there.
    cut = _page_cut(items, entries)
    if cut is not None:
        index, last_kept = cut
        items, more, entries = items[:index], True, entries[: last_kept + 1]
    if more:
        cursor = CONTINUE_PREFIX + entries[-1]["SK"]
    else:
        cursor = entries[-1]["SK"] if entries else last_read
    return {"items": items, "cursor": cursor, "more": more}
