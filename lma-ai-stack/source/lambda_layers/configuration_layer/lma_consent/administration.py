#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Administering consents given in advance: listing them, passing a withdrawal on, erasing them.

Consents given in advance are kept under each person's address (``PK =
pmc#<address>``, ``SK = ac#<consent id>``) and carry ``ItemType =
advance_consent``, so the meetings table's ``TypeDateIndex`` lists every one of
them, newest first, without reading anyone's partition by name.

Erasing a person's consents, for an erasure request or with the account's
deletion, removes the consent items and keeps an audit entry that holds no
consent content and not the address: who erased, when, why, a salted hash of
the address (:func:`address_hash`, with its salt, so the entry can be checked
against an address someone names but not read back as one) and how many
consents were removed and withdrawn (``PK = cnsaudit#<YYYY-MM>``). The entry
expires with the meeting records' retention (``ExpiresAfter``). A consent
still in force is withdrawn first and the withdrawal passed to the meetings in
progress that counted it, so their capture stops as it does when the person
withdraws. Erasing everything kept for a person also removes the names their
account goes by in meetings (lma_consent.account_names) and their requests to
be added to meetings' participant lists, which are found through a pointer kept
under their address (its ``SK`` is the request's own partition key; see
:func:`request_pointer`). The per-meeting consent events (each meeting's ``Consent`` record) are not
touched: they stay with their meetings and follow the meeting's retention.

Every function takes a low-level DynamoDB client (and, to pass a withdrawal
on, a Lambda client), so the advance consent resolver and user management
erase alike. See docs/meeting-consent.md#administering-consents-given-in-advance.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError

from . import account_names, advance

#: The meetings table's attribute and value that put a consent in TypeDateIndex.
ITEM_TYPE = "advance_consent"
INDEX_NAME = "TypeDateIndex"
AUDIT_PREFIX = "cnsaudit#"
#: Why a consent was withdrawn, as WithdrawnReason records it.
REASON_ADMIN = "withdrawn_by_admin"
REASON_ERASED = "erased"
#: The most meetings a withdrawal is passed on to, the most recently noted first.
MAX_WITHDRAWAL_MEETINGS = 50
#: The most consents one erasure removes (a person has at most a few hundred).
MAX_ERASED = 1000
MAX_NOTE_LENGTH = 500
#: Under a person's address, how the pointer to each request to be added they made starts.
REQUEST_POINTER_PREFIX = "pmr#"
#: How the audit entry's address hash is made: PBKDF2-HMAC-SHA256 with a random
#: salt per entry, so it is checked one entry and one address at a time.
ADDRESS_HASH_METHOD = "pbkdf2-sha256"
ADDRESS_HASH_ITERATIONS = 100_000

LOGGER = logging.getLogger(__name__)


class ConsentsUnreadable(Exception):
    """Some consents could not be read; the answer would be incomplete."""


_DES = TypeDeserializer()
_SER = TypeSerializer()


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, set):
        return sorted(_plain(v) for v in value)
    return value


def item_of(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """A DynamoDB item as plain Python values."""
    return {key: _plain(_DES.deserialize(value)) for key, value in raw.items()}


def partition(email: str) -> str:
    return f"pmc#{email.strip().casefold()}"


def consents_of(client: Any, table: str, email: str) -> List[Dict[str, Any]]:
    """Every consent kept under one address, newest first, at most MAX_ERASED of them."""
    return _consents_read(client, table, email)[0]


def _consents_read(client: Any, table: str, email: str, subject: str = "") -> tuple:
    """The newest MAX_ERASED consents under one address, and whether more are kept there.

    With ``subject``, only the consents the account with that Cognito sub gave
    are read and counted, so another account's consents under the address
    neither fill the answer nor make more of this account's seem to remain.
    """
    arguments: Dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :ac)",
        "ExpressionAttributeValues": {":pk": {"S": partition(email)}, ":ac": {"S": "ac#"}},
        "ScanIndexForward": False,
        "ConsistentRead": True,
    }
    out: List[Dict[str, Any]] = []
    while True:
        response = client.query(**arguments)
        out += [
            item
            for item in (item_of(raw) for raw in response.get("Items") or [])
            if not subject or item.get("Subject") == subject
        ]
        if len(out) > MAX_ERASED:
            return out[:MAX_ERASED], True
        if not response.get("LastEvaluatedKey"):
            return out, False
        arguments["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def address_hash(email: str, salt: str, iterations: int = ADDRESS_HASH_ITERATIONS) -> str:
    """The audit entry's hash of an address (trimmed, in lower case), hex."""
    digest = hashlib.pbkdf2_hmac(
        "sha256", email.strip().casefold().encode(), bytes.fromhex(salt), iterations
    )
    return digest.hex()


def request_pointer(email: str, request_key: str, expires_after: int) -> Dict[str, Any]:
    """The item, under the person's address, that points to a request to be added they made.

    ``request_key`` is the request's partition (``pmr#c#<CallId>`` or
    ``pmr#vp#<id>``; its sort key is the address). It expires with the request.
    """
    return {
        "PK": partition(email),
        "SK": request_key,
        "RequestKey": request_key,
        "ExpiresAfter": int(expires_after),
    }


def forget_requests(client: Any, table: str, email: str, forget: Optional[Any] = None) -> int:
    """Remove the requests to be added kept for an address, and their pointers; how many.

    ``forget(request_key)`` is called for each, to remove the request from
    anywhere else it is kept (a Virtual Participant's row).
    """
    arguments: Dict[str, Any] = {
        "TableName": table,
        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :r)",
        "ExpressionAttributeValues": {
            ":pk": {"S": partition(email)},
            ":r": {"S": REQUEST_POINTER_PREFIX},
        },
        "ConsistentRead": True,
    }
    address = email.strip().casefold()
    removed = 0
    while True:
        response = client.query(**arguments)
        for raw in response.get("Items") or []:
            pointer = item_of(raw)
            request_key = str(pointer.get("RequestKey") or "")
            if request_key.startswith("pmr#"):
                client.delete_item(
                    TableName=table, Key={"PK": {"S": request_key}, "SK": {"S": address}}
                )
                if forget is not None:
                    forget(request_key)
                removed += 1
            client.delete_item(
                TableName=table, Key={"PK": {"S": pointer["PK"]}, "SK": {"S": pointer["SK"]}}
            )
        if not response.get("LastEvaluatedKey"):
            return removed
        arguments["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def forget_names(client: Any, table: str, email: str, subject: str = "") -> bool:
    """Remove the names kept for an address (only the account ``subject``'s, when named)."""
    profile = account_names.read_profile(client, table, email)
    if not profile or (subject and profile.get("Subject") != subject):
        return False
    account_names.delete_profile(client, table, email)
    return True


def in_force(consent: Mapping[str, Any], now: datetime) -> bool:
    return advance.status_of(consent, now) == advance.STATUS_ACTIVE


def withdraw(
    client: Any,
    table: str,
    consent: Mapping[str, Any],
    *,
    now: datetime,
    reason: str,
    expires_after: int,
    by: str = "",
    note: str = "",
) -> Optional[Dict[str, Any]]:
    """Mark one consent withdrawn; the item as written, or None when it was not in force."""
    sets = "WithdrawnAt = :w, WithdrawnReason = :r, ExpiresAfter = :e"
    values: Dict[str, Any] = {
        ":w": {"S": advance.iso(now)},
        ":r": {"S": reason},
        ":e": {"N": str(int(expires_after))},
    }
    if by:
        sets += ", WithdrawnBy = :b"
        values[":b"] = {"S": by[:256]}
    if note:
        sets += ", WithdrawnNote = :n"
        values[":n"] = {"S": note[:MAX_NOTE_LENGTH]}
    try:
        response = client.update_item(
            TableName=table,
            Key={"PK": {"S": consent["PK"]}, "SK": {"S": consent["SK"]}},
            UpdateExpression=f"SET {sets}",
            ConditionExpression=(
                "attribute_exists(PK) AND attribute_not_exists(WithdrawnAt) AND ValidUntil > :w"
            ),
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
    except client.exceptions.ConditionalCheckFailedException:
        return None
    return item_of(response.get("Attributes") or {})


def pass_withdrawal_on(
    lambda_client: Any, function: str, consent: Mapping[str, Any], now: datetime
) -> int:
    """Tell each meeting that counted the consent that it was withdrawn; how many were told.

    The meeting consent resolver records an objection from the attendee in each
    meeting still in progress, which stops capture there. Asynchronous, so the
    caller answers at once. A meeting that cannot be told is logged and
    skipped; it keeps counting the consent until it ends.
    """
    noted = consent.get("AppliedAt") or {}
    if not function or not isinstance(noted, Mapping) or not noted:
        return 0
    consent_ids = [str(consent.get("ConsentId"))] + list(consent.get("Supersedes") or [])
    meetings = sorted(noted, key=lambda call_id: str(noted[call_id]), reverse=True)
    told = 0
    for call_id in meetings[:MAX_WITHDRAWAL_MEETINGS]:
        payload = {
            "advanceConsentWithdrawn": {
                "CallId": call_id,
                "ConsentId": consent.get("ConsentId"),
                "ConsentIds": consent_ids,
                "WithdrawnAt": advance.iso(now),
            }
        }
        try:
            lambda_client.invoke(
                FunctionName=function, InvocationType="Event", Payload=json.dumps(payload).encode()
            )
            told += 1
        except (ClientError, BotoCoreError):
            LOGGER.exception("could not pass a withdrawal on to a meeting that counted it")
    return told


def erase(  # pylint: disable=too-many-arguments,too-many-locals
    client: Any,
    table: str,
    *,
    email: str,
    erased_by: str,
    now: datetime,
    expires_after: int,
    consent_ids: Optional[Iterable[str]] = None,
    subject: str = "",
    reason: str = "admin_request",
    pass_on: Optional[Any] = None,
    forget_request: Optional[Any] = None,
) -> Dict[str, Any]:
    """Permanently remove consents kept under ``email`` and write the audit entry.

    ``consent_ids`` names the consents (others under the address are left);
    without it every consent under the address is removed, or, with
    ``subject``, every one the account with that Cognito sub gave, and with
    them the names kept for the address (only that account's, with
    ``subject``) and the requests to be added kept for it (:func:`forget_requests`,
    with ``forget_request``). A consent in force is withdrawn first (reason
    ``erased``) and ``pass_on(consent)`` is called with it, to stop capture in
    the meetings that counted it. The audit entry expires at
    ``expires_after``. Answers ``Deleted``, ``Withdrawn``, the ``ConsentIds``
    removed, ``NamesRemoved``, ``RequestsRemoved``, the ``AuditId`` and
    ``MoreRemain``. The audit entry's status is written once the consents are
    removed; a failure removing the names or requests after that is logged and
    answered (and kept on the entry) as ``NamesAndRequestsIncomplete``: the
    names can be cleared by an Admin, and a request expires with its row.

    Named consents are read by their keys. Otherwise one erasure reads at most
    MAX_ERASED consents under the address; when more are kept there,
    ``MoreRemain`` is true and the audit entry's status is ``partial``, with
    the count of those removed: erasing again removes the next ones.
    """
    if consent_ids is not None:
        keys = [
            {"PK": {"S": partition(email)}, "SK": {"S": f"ac#{i}"}}
            for i in dict.fromkeys(str(i) for i in consent_ids)
        ]
        found = read_items(client, table, keys).values()
        targets = [c for c in found if not subject or c.get("Subject") == subject]
        more_remain = False
    else:
        targets, more_remain = _consents_read(client, table, email, subject)
    withdrawn = 0
    for consent in targets:
        if in_force(consent, now):
            written = withdraw(
                client,
                table,
                consent,
                now=now,
                reason=REASON_ERASED,
                expires_after=expires_after,
                by=erased_by,
            )
            if written is not None:
                withdrawn += 1
                if pass_on is not None:
                    pass_on(written)
    audit_id = f"{now.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(6)}"
    removed = [str(c.get("ConsentId")) for c in targets]
    salt = secrets.token_hex(16)
    everything = consent_ids is None
    audit = {
        "PK": f"{AUDIT_PREFIX}{now.strftime('%Y-%m')}",
        "SK": f"{advance.iso(now)}#{audit_id}",
        "AuditId": audit_id,
        "Action": "erase_advance_consents",
        "Reason": reason,
        "ErasedBy": erased_by[:256],
        "ErasedAt": advance.iso(now),
        "EmailHash": address_hash(email, salt),
        "EmailHashSalt": salt,
        "EmailHashMethod": f"{ADDRESS_HASH_METHOD}:{ADDRESS_HASH_ITERATIONS}",
        "Extent": "person" if everything else "selected",
        "Count": len(removed),
        "Withdrawn": withdrawn,
        "ExpiresAfter": int(expires_after),
        # "pending" until every item is deleted, so an erasure that stops part
        # way is on record as one.
        "Status": "pending",
    }
    client.put_item(TableName=table, Item={k: _SER.serialize(v) for k, v in audit.items()})
    for consent in targets:
        client.delete_item(
            TableName=table, Key={"PK": {"S": consent["PK"]}, "SK": {"S": consent["SK"]}}
        )
    # The consents are gone: the entry says so before anything else is removed.
    audit["Status"] = "partial" if more_remain else "complete"
    if more_remain:
        audit["MoreRemain"] = True
    client.put_item(TableName=table, Item={k: _SER.serialize(v) for k, v in audit.items()})
    names_removed, requests_removed, follow_up_failed = False, 0, False
    # Once, with the round that removes the last of the consents, so the entry
    # that ends an erasure in several rounds is the one that records them.
    if everything and not more_remain:
        try:
            names_removed = forget_names(client, table, email, subject)
            requests_removed = forget_requests(client, table, email, forget_request)
        except (ClientError, BotoCoreError, account_names.NamesChanged):
            LOGGER.exception("could not remove the names or requests kept for an erased address")
            follow_up_failed = True
        audit.update(NamesRemoved=names_removed, RequestsRemoved=requests_removed)
        if follow_up_failed:
            audit["NamesAndRequestsIncomplete"] = True
        try:
            client.put_item(TableName=table, Item={k: _SER.serialize(v) for k, v in audit.items()})
        except (ClientError, BotoCoreError):
            # The entry already records the consents as removed.
            LOGGER.exception("could not record the names and requests removed on the audit entry")
            follow_up_failed = True
    return {
        "Deleted": len(removed),
        "Withdrawn": withdrawn,
        "ConsentIds": removed,
        "NamesRemoved": names_removed,
        "RequestsRemoved": requests_removed,
        "NamesAndRequestsIncomplete": follow_up_failed,
        "AuditId": audit_id,
        "MoreRemain": more_remain,
    }


def index_key(item: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    """A consent's key in TypeDateIndex, as a page's next key."""
    return {"ItemType": {"S": ITEM_TYPE}, "SK": {"S": item["SK"]}, "PK": {"S": item["PK"]}}


def read_items(client: Any, table: str, keys: List[Dict[str, Any]]) -> Dict[tuple, Dict[str, Any]]:
    """The full items for index entries, by (PK, SK)."""
    found: Dict[tuple, Dict[str, Any]] = {}
    for start in range(0, len(keys), 100):
        request = {table: {"Keys": keys[start : start + 100], "ConsistentRead": True}}
        for _attempt in range(6):
            response = client.batch_get_item(RequestItems=request)
            for raw in response.get("Responses", {}).get(table, []):
                item = item_of(raw)
                found[(item["PK"], item["SK"])] = item
            request = response.get("UnprocessedKeys") or {}
            if not request:
                break
            time.sleep(0.05 * 2**_attempt)
        if request:
            # A page missing consents would drop them from the list and the export.
            raise ConsentsUnreadable("some consents could not be read; try again")
    return found
