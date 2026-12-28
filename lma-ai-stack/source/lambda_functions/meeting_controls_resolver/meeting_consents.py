# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""What consent given in advance keeps for one meeting, removed with the meeting.

Consent given in advance (docs/meeting-consent.md#consent-given-in-advance)
keeps, for a meeting:

* each person's consent to that one meeting: ``PK = pmc#<address>``,
  ``SK = ac#<consent id>``, ``Scope = meeting``, naming the meeting by
  ``CallId``, or, when it was given from a Virtual Participant's link before
  that Virtual Participant created the meeting, by ``VirtualParticipantId``
  only;
* each request to be added to the meeting's participant list: ``PK =
  pmr#c#<CallId>`` (or ``pmr#vp#<Virtual Participant id>``), ``SK =
  <address>``, with a pointer to it under the person's address (``PK =
  pmc#<address>``, ``SK =`` the request's partition key);
* on a consent for an organizer's meetings or for every meeting, which belongs
  to the person and is kept, the meetings that counted it (``AppliedAt``,
  CallId to time).

delete_meeting_consents deletes the first two and takes the meeting off the
third. The people are found by the meeting's participant list (the meeting
record's and each of its Virtual Participants'), by the requests themselves,
by the meetings table's TypeDateIndex, which lists every consent given in
advance with its CallId, and by the consents the meeting's consent record
says it counted (``PreMeeting.ConsentId`` on its events), whose keys
TypeDateIndex also gives (its sort key is the consent's ``SK``). Once the
record has expired, only the first three that remain can be read. The names a
person goes by in meetings, their consents for an organizer's meetings or for
every meeting, and the daily count of their requests are the person's and are
kept.

Finding the people reads the whole of TypeDateIndex's ``advance_consent``
partition, and the caller scans the Virtual Participant table: a deletion of
many meetings, or a stream batch of expired records, reads both once for the
batch (BatchLookups) rather than once per meeting.

Only counts are logged: the addresses are personal data.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Iterable, Iterator, Mapping

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

LOGGER = logging.getLogger(__name__)

#: lma_consent.administration's ITEM_TYPE and INDEX_NAME, and lma_consent.advance's SCOPE_MEETING.
ITEM_TYPE = "advance_consent"
INDEX_NAME = "TypeDateIndex"
SCOPE_MEETING = "meeting"
PERSON_PREFIX = "pmc#"
REQUEST_PREFIX = "pmr#"


def _pages(query, **kwargs) -> Iterator[dict]:
    """Every item a query answers, page after page."""
    while True:
        response = query(**kwargs)
        yield from response.get("Items") or []
        last = response.get("LastEvaluatedKey")
        if not last:
            return
        kwargs["ExclusiveStartKey"] = last


def _address(value: Any) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def listed_addresses(participants: Any) -> set[str]:
    """The addresses on a participant list (each entry ``{"name", "email"}``)."""
    out = set()
    for entry in participants or []:
        if isinstance(entry, Mapping):
            address = _address(entry.get("email"))
            if address:
                out.add(address)
    return out


def request_keys(call_id: str, vp_ids: Iterable[str]) -> list[str]:
    """The partitions the meeting's requests to be added are kept under."""
    return [f"{REQUEST_PREFIX}c#{call_id}"] + [f"{REQUEST_PREFIX}vp#{v}" for v in vp_ids if v]


def delete_requests(table: Any, keys: Iterable[str]) -> tuple[int, set[str]]:
    """Delete every request to be added under ``keys``, with its pointer; how many, and who."""
    deleted = 0
    people: set[str] = set()
    for key in keys:
        for row in list(
            _pages(
                table.query,
                KeyConditionExpression=Key("PK").eq(key),
                ProjectionExpression="PK, SK",
                ConsistentRead=True,
            )
        ):
            address = _address(row.get("SK"))
            if address:
                people.add(address)
                table.delete_item(Key={"PK": f"{PERSON_PREFIX}{address}", "SK": key})
            table.delete_item(Key={"PK": row["PK"], "SK": row["SK"]})
            deleted += 1
    return deleted, people


def consent_givers(table: Any, call_id: str) -> set[str]:
    """The addresses that hold a consent naming the meeting's CallId, from TypeDateIndex."""
    people = set()
    for item in _pages(
        table.query,
        IndexName=INDEX_NAME,
        KeyConditionExpression=Key("ItemType").eq(ITEM_TYPE),
        FilterExpression=Attr("CallId").eq(call_id),
        ProjectionExpression="PK",
    ):
        pk = item.get("PK") or ""
        if pk.startswith(PERSON_PREFIX) and len(pk) > len(PERSON_PREFIX):
            people.add(pk[len(PERSON_PREFIX) :])
    return people


def counted_consent_ids(meeting: Mapping[str, Any] | None) -> set[str]:
    """The consents given in advance the meeting's consent record says it counted."""
    record = (meeting or {}).get("Consent")
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except ValueError:
            return set()
    events = record.get("Events") if isinstance(record, Mapping) else None
    ids = set()
    for event in events if isinstance(events, list) else []:
        pre = event.get("PreMeeting") if isinstance(event, Mapping) else None
        consent_id = pre.get("ConsentId") if isinstance(pre, Mapping) else None
        if isinstance(consent_id, str) and consent_id:
            ids.add(consent_id)
    return ids


def consent_holders(table: Any, consent_ids: Iterable[str]) -> set[str]:
    """The addresses that hold the consents with these ids, from TypeDateIndex."""
    people = set()
    for consent_id in sorted(consent_ids):
        for item in _pages(
            table.query,
            IndexName=INDEX_NAME,
            KeyConditionExpression=Key("ItemType").eq(ITEM_TYPE) & Key("SK").eq(f"ac#{consent_id}"),
            ProjectionExpression="PK",
        ):
            pk = item.get("PK") or ""
            if pk.startswith(PERSON_PREFIX) and len(pk) > len(PERSON_PREFIX):
                people.add(pk[len(PERSON_PREFIX) :])
    return people


def givers_by_meeting(table: Any) -> dict[str, set[str]]:
    """Every consent given in advance that names a CallId, by it: the addresses that hold them."""
    found: dict[str, set[str]] = {}
    for item in _pages(
        table.query,
        IndexName=INDEX_NAME,
        KeyConditionExpression=Key("ItemType").eq(ITEM_TYPE),
        FilterExpression=Attr("CallId").exists(),
        ProjectionExpression="PK, CallId",
    ):
        pk = item.get("PK") or ""
        call_id = item.get("CallId")
        if (
            isinstance(call_id, str)
            and pk.startswith(PERSON_PREFIX)
            and len(pk) > len(PERSON_PREFIX)
        ):
            found.setdefault(call_id, set()).add(pk[len(PERSON_PREFIX) :])
    return found


class BatchLookups:
    """The two reads that find the people of many meetings, made once, when first needed.

    ``read_vps`` returns every Virtual Participant record; they are grouped by
    CallId. Safe to share between the threads of one batch.
    """

    def __init__(self, table: Any, read_vps) -> None:
        self._table = table
        self._read_vps = read_vps
        self._lock = threading.Lock()
        self._givers: dict[str, set[str]] | None = None
        self._vps: dict[str, list] | None = None

    def givers(self, call_id: str) -> set[str]:
        with self._lock:
            if self._givers is None:
                self._givers = givers_by_meeting(self._table)
            return set(self._givers.get(call_id, set()))

    def vps(self, call_id: str) -> list:
        with self._lock:
            if self._vps is None:
                grouped: dict[str, list] = {}
                for vp in self._read_vps():
                    linked = vp.get("CallId")
                    if isinstance(linked, str) and linked:
                        grouped.setdefault(linked, []).append(vp)
                self._vps = grouped
            return list(self._vps.get(call_id, []))


def is_for_meeting(consent: Mapping[str, Any], call_id: str, vp_ids: set[str]) -> bool:
    """Whether a consent is a consent to this one meeting."""
    if consent.get("Scope") != SCOPE_MEETING:
        return False
    named = consent.get("CallId")
    if named:
        return named == call_id
    return bool(consent.get("VirtualParticipantId")) and consent["VirtualParticipantId"] in vp_ids


def clear_person(table: Any, address: str, call_id: str, vp_ids: set[str]) -> tuple[int, int]:
    """Delete one person's consents to the meeting and take it off their other consents.

    Returns how many consents were deleted and how many were taken off.
    """
    deleted = untied = 0
    for consent in list(
        _pages(
            table.query,
            KeyConditionExpression=Key("PK").eq(f"{PERSON_PREFIX}{address}")
            & Key("SK").begins_with("ac#"),
            ConsistentRead=True,
        )
    ):
        key = {"PK": consent["PK"], "SK": consent["SK"]}
        if is_for_meeting(consent, call_id, vp_ids):
            table.delete_item(Key=key)
            deleted += 1
        elif call_id in (consent.get("AppliedAt") or {}):
            try:
                table.update_item(
                    Key=key,
                    UpdateExpression="REMOVE AppliedAt.#c",
                    ConditionExpression="attribute_exists(PK)",
                    ExpressionAttributeNames={"#c": call_id},
                )
                untied += 1
            except ClientError as error:
                # Only a consent removed meanwhile is passed over.
                if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
    return deleted, untied


def delete_meeting_consents(
    table: Any,
    call_id: str,
    meeting: Mapping[str, Any] | None,
    vps: Iterable[Mapping[str, Any]],
    givers: set[str] | None = None,
) -> dict[str, int]:
    """Remove what consent given in advance keeps for the meeting (see the module docstring).

    ``meeting`` is the meeting record, or None once it has expired; ``vps`` are
    the records of the meeting's Virtual Participants still kept; ``givers``,
    when the batch has read them (BatchLookups), the addresses whose consents
    name the meeting's CallId. Raises on a failure, after which running it
    again finishes the work.
    """
    vps = list(vps)
    vp_ids = {str(vp.get("id")) for vp in vps if vp.get("id")}
    requests, people = delete_requests(table, request_keys(call_id, sorted(vp_ids)))
    people |= listed_addresses((meeting or {}).get("Participants"))
    for vp in vps:
        people |= listed_addresses(vp.get("participants"))
    people |= consent_givers(table, call_id) if givers is None else givers
    people |= consent_holders(table, counted_consent_ids(meeting))
    consents = untied = 0
    for address in sorted(people):
        deleted, taken_off = clear_person(table, address, call_id, vp_ids)
        consents += deleted
        untied += taken_off
    counts = {"requests": requests, "consents": consents, "standingConsentsUntied": untied}
    if any(counts.values()):
        LOGGER.info(
            "Removed for meeting %s: %d request(s) to be added, %d consent(s) to the meeting; "
            "taken off %d other consent(s)",
            call_id,
            requests,
            consents,
            untied,
        )
    return counts
