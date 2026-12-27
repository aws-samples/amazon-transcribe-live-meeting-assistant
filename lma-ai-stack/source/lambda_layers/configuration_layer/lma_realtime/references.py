# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the journal records of each message, and how changesSince reads it back.

The journal holds references, not content. For each subscription field it
records one of:

``row``
    The key of the item the message was made from, in the table that holds it
    (``ROWS``): a meeting's record, a transcript segment, a key frame, a
    notification, a Virtual Participant. ``changesSince`` reads the item as it
    is at the time of the read and projects it as the live message was
    projected, so an item that has since been deleted -- with the meeting, by
    the transcript deletion, by a retention period -- is not answered at all.
``stub``
    The item's keys only (``STUB_FIELDS``), answered as a ``stub`` that the client
    reads again with the field's query, through the API's own access checks:
    whiteboards and the consent record, whose reads are served by their
    resolver functions.
``inline``
    The message itself (``INLINE_FIELDS``), for the fields whose messages are only
    identifiers and user names (a meeting created, deleted, shared or
    unshared), a whiteboard's deletion marker (reduced to its keys), and an
    assistant answer's completion marker, which carries the whole answer and
    exists nowhere else for a Participant's question. That marker is kept for
    ``keys.CHAT_ANSWER_TTL_SECONDS`` only, long enough for the page to
    recover an answer whose last chunks were not delivered, and is not
    answered once the meeting's transcript has been deleted.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from lma_access import published_shared_with, shared_with_entries
from lma_api import projection, specs

from . import keys

EVENT_SOURCING = "EventSourcingTable"
VIRTUAL_PARTICIPANTS = "VirtualParticipantTable"

ROW = "row"
STUB = "stub"
INLINE = "inline"

#: The keys a stub (or a message too large for one frame) names its item by.
STUB_KEYS = (
    "CallId",
    "SegmentId",
    "WhiteboardId",
    "MessageId",
    "NotificationId",
    "FrameId",
    "id",
)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _meeting_key(message: Mapping[str, Any]) -> dict | None:
    call_id = _text(message.get("CallId"))
    return {"PK": f"c#{call_id}", "SK": f"c#{call_id}"} if call_id else None


def _segment_key(message: Mapping[str, Any]) -> dict | None:
    call_id, segment_id = _text(message.get("CallId")), _text(message.get("SegmentId"))
    if not (call_id and segment_id):
        return None
    return {"PK": f"trs#{call_id}", "SK": f"s#{segment_id}"}


def _keyframe_key(message: Mapping[str, Any]) -> dict | None:
    call_id, frame_id = _text(message.get("CallId")), _text(message.get("FrameId"))
    if not (call_id and frame_id):
        return None
    return {"PK": f"kf#{call_id}", "SK": f"f#{frame_id}"}


def _notification_key(message: Mapping[str, Any]) -> dict | None:
    """``nt#<CallId>`` / ``n#<created>#<NotificationId>``.

    The write's sort key is made from the time the notification was first
    written (``notificationSK``), and its ``CreatedAt`` is set to that same time
    and kept (``if_not_exists``); a dedup update writes to the sort key its
    dedup row recorded, which was made the same way. Were the two ever to
    differ (a notification row removed and written again under an older dedup
    row), the key named here finds no item and the notification is left out of
    the answer, never answered from another item."""
    call_id = _text(message.get("CallId"))
    notification_id = _text(message.get("NotificationId"))
    created = _text(message.get("CreatedAt"))
    if not (call_id and notification_id and created):
        return None
    return {"PK": f"nt#{call_id}", "SK": f"n#{created}#{notification_id}"}


def _vp_key(message: Mapping[str, Any]) -> dict | None:
    vp_id = _text(message.get("id"))
    return {"id": vp_id} if vp_id else None


#: field -> (table, the key of the item a message was made from)
ROWS: dict[str, tuple[str, Callable[[Mapping[str, Any]], dict | None]]] = {
    "onUpdateCall": (EVENT_SOURCING, _meeting_key),
    "onAddTranscriptSegment": (EVENT_SOURCING, _segment_key),
    "onAddParticipantTranscriptSegment": (EVENT_SOURCING, _segment_key),
    "onAddVideoKeyframe": (EVENT_SOURCING, _keyframe_key),
    "onMeetingNotification": (EVENT_SOURCING, _notification_key),
    "onCreateVirtualParticipant": (VIRTUAL_PARTICIPANTS, _vp_key),
    "onUpdateVirtualParticipant": (VIRTUAL_PARTICIPANTS, _vp_key),
}
STUB_FIELDS = frozenset({"onMeetingWhiteboard", "onUpdateMeetingConsent"})
INLINE_FIELDS = frozenset(
    {"onCreateCall", "onDeleteCall", "onShareMeetings", "onUnshareCall", "onAddChatToken"}
)
#: Fields whose inline entries are kept for less than the journal's 24 hours.
SHORT_LIVED = {"onAddChatToken": keys.CHAT_ANSWER_TTL_SECONDS}
#: What a whiteboard's deletion marker keeps.
WHITEBOARD_MARKER = ("CallId", "WhiteboardId", "Deleted", "Owner", "SharedWith")


def kind(field: str) -> str | None:
    if field in ROWS:
        return ROW
    if field in STUB_FIELDS:
        return STUB
    if field in INLINE_FIELDS:
        return INLINE
    return None


def stub_ref(message: Any) -> dict:
    if not isinstance(message, Mapping):
        return {}
    return {name: message[name] for name in STUB_KEYS if name in message}


def reference(field: str, result: Any, message: Any) -> dict | None:
    """What the journal records for ``field``: ``{"row": {"table", "key"}}``,
    ``{"stub": {...}}`` or ``{"inline": message}``; None when there is nothing
    to record (a field with no rule, or a result without the item's keys)."""
    source = result if isinstance(result, Mapping) else {}
    found = kind(field)
    if found == ROW:
        table, key_of = ROWS[field]
        key = key_of(source) or (key_of(message) if isinstance(message, Mapping) else None)
        return {"row": {"table": table, "key": key}} if key else None
    if found == STUB:
        if (
            field == "onMeetingWhiteboard"
            and isinstance(message, Mapping)
            and message.get("Deleted")
        ):
            return {"inline": {n: message[n] for n in WHITEBOARD_MARKER if n in message}}
        ref = stub_ref(message) or stub_ref(source)
        return {"stub": ref} if ref else None
    if found == INLINE:
        return {"inline": message} if isinstance(message, Mapping) else None
    return None


def ttl_seconds(fields) -> int:
    """How long an entry recording ``fields`` is kept: the longest of theirs."""
    found = [SHORT_LIVED.get(name, keys.JOURNAL_TTL_SECONDS) for name in fields]
    return max(found) if found else keys.JOURNAL_TTL_SECONDS


def meeting_of(field: str, key: Mapping[str, Any]) -> dict | None:
    """The key of the meeting record a notification (``nt#<CallId>``) takes its
    owner and sharing from; None for every other field."""
    pk = key.get("PK") if isinstance(key, Mapping) else None
    if field != "onMeetingNotification" or not (isinstance(pk, str) and pk.startswith("nt#")):
        return None
    return _meeting_key({"CallId": pk[len("nt#") :]})


def key_id(table: str, key: Mapping[str, Any]) -> tuple:
    return (table, *sorted((str(k), str(v)) for k, v in key.items()))


def expired(item: Mapping[str, Any], now: float) -> bool:
    """Whether an item's own retention (``ExpiresAfter``, epoch seconds) has
    passed: DynamoDB removes such an item some time after, not at, that time."""
    value = item.get("ExpiresAfter")
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value <= now


def prepare(field: str, row: Mapping[str, Any], meeting: Mapping[str, Any] | None = None) -> dict:
    """A stored item as the mutation that published it answered it, ready for
    projection: SharedWith in its published form, and what each field's
    response left out or added. A notification holds no owner or sharing of
    its own (its write takes them from the meeting), so it is given its
    meeting's, as they are now; every other item is answered with its own."""
    item = dict(row)
    if field == "onMeetingNotification":
        item["Owner"] = (meeting or {}).get("Owner")
        item["SharedWith"] = (meeting or {}).get("SharedWith")
        item["Created"] = item.get("Revision") == 1
    if shared_with_entries(item.get("SharedWith")):
        item["SharedWith"] = published_shared_with(item.get("SharedWith"))
    if field in ("onCreateVirtualParticipant", "onUpdateVirtualParticipant"):
        password = item.pop("meetingPassword", None)
        item["hasMeetingPassword"] = isinstance(password, str) and bool(password.strip())
    return item


def project(field: str, plan: Mapping[str, Any], item: Any) -> Any:
    """``item`` projected onto the field's return type, as it is published (for
    the Participant transcript, onto the fields its resolver allowed)."""
    del field  # the plan names everything the projection needs
    if plan.get("fields"):
        return projection.project_fields(
            item, specs.named_type(plan["returns"]), plan["fields"]
        ).value
    return projection.project(item, plan["returns"], apply_type_auth=False).value
