#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for erasing consents given in advance in bounded steps (no AWS).

What matters: one erasure removes at most MAX_ERASED consents; when more are
kept under the address its answer and its audit entry say so (``MoreRemain``,
status ``partial``) and erasing again removes the next ones, while an erasure
that removed every one is ``complete``; and named consents are read by their
keys, so a named consent older than the first MAX_ERASED is still found. The
audit entry holds a salted hash of the address, never the address or the
consent ids, and expires with the meeting records' retention; erasing
everything kept for a person also removes their names and their requests to be
added.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

from lma_consent import administration

TABLE = "events"
EMAIL = "ana@example.com"
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
SER, DES = TypeSerializer(), TypeDeserializer()


class PagedClient:
    """One person's consents, read a page of ``page`` items at a time, newest first."""

    class exceptions:  # noqa: N801 - mirrors botocore's client.exceptions
        class ConditionalCheckFailedException(Exception):
            pass

    def __init__(self, count: int, page: int) -> None:
        self.page = page
        self.items: Dict[str, Dict[str, Any]] = {}
        for n in range(count):
            sk = f"ac#20261101{n:06d}-{n:012x}"
            self.items[sk] = {
                "PK": f"pmc#{EMAIL}",
                "SK": sk,
                "ConsentId": sk[3:],
                "Email": EMAIL,
                "ValidUntil": "2020-01-01T00:00:00Z",  # expired: nothing to withdraw
            }
        self.puts: List[Dict[str, Any]] = []
        # Everything else in the table (names, search entries, requests), by (PK, SK).
        self.others: Dict[tuple, Dict[str, Any]] = {}
        self.deleted_others: List[tuple] = []

    def get_item(self, TableName, Key, **_kw):  # noqa: N803
        item = self.others.get((Key["PK"]["S"], Key["SK"]["S"]))
        return {"Item": item} if item else {}

    def transact_write_items(self, TransactItems):  # noqa: N803
        for entry in TransactItems:
            key = entry["Delete"]["Key"]
            self.others.pop((key["PK"]["S"], key["SK"]["S"]), None)

    def query(self, **kwargs):
        values = kwargs["ExpressionAttributeValues"]
        if ":r" in values:
            pk, prefix = values[":pk"]["S"], values[":r"]["S"]
            rows = [
                i for (p, k), i in sorted(self.others.items()) if p == pk and k.startswith(prefix)
            ]
            return {"Items": rows}
        rows = sorted(self.items.values(), key=lambda i: i["SK"], reverse=True)
        start = kwargs.get("ExclusiveStartKey")
        if start:
            rows = [r for r in rows if r["SK"] < start["SK"]["S"]]
        size = min(self.page, kwargs.get("Limit") or self.page)
        page = rows[:size]
        out: Dict[str, Any] = {"Items": [{k: SER.serialize(v) for k, v in r.items()} for r in page]}
        # DynamoDB can answer a key with the page that ends exactly at the last item.
        if page:
            out["LastEvaluatedKey"] = {"PK": {"S": page[-1]["PK"]}, "SK": {"S": page[-1]["SK"]}}
        return out

    def batch_get_item(self, RequestItems):  # noqa: N803
        [(table, request)] = RequestItems.items()
        found = [
            {k: SER.serialize(v) for k, v in self.items[key["SK"]["S"]].items()}
            for key in request["Keys"]
            if key["SK"]["S"] in self.items
        ]
        return {"Responses": {table: found}}

    def put_item(self, TableName, Item):  # noqa: N803
        self.puts.append({k: DES.deserialize(v) for k, v in Item.items()})

    def delete_item(self, TableName, Key):  # noqa: N803
        key = (Key["PK"]["S"], Key["SK"]["S"])
        if key in self.others:
            self.others.pop(key)
            self.deleted_others.append(key)
        else:
            self.items.pop(Key["SK"]["S"], None)


def erase(client, **kwargs):
    return administration.erase(
        client,
        TABLE,
        email=EMAIL,
        erased_by="admin@example.com",
        now=NOW,
        expires_after=int((NOW + timedelta(days=90)).timestamp()),
        **kwargs,
    )


@pytest.fixture(autouse=True)
def small_cap(monkeypatch):
    monkeypatch.setattr(administration, "MAX_ERASED", 4)


def test_an_erasure_past_the_cap_says_more_remain_and_the_next_one_finishes():
    client = PagedClient(count=6, page=3)
    first = erase(client)
    assert (first["Deleted"], first["MoreRemain"]) == (4, True)
    audit = client.puts[-1]
    assert audit["Status"] == "partial" and audit["Count"] == 4 and audit["MoreRemain"] is True
    second = erase(client)
    assert (second["Deleted"], second["MoreRemain"]) == (2, False)
    assert client.puts[-1]["Status"] == "complete" and "MoreRemain" not in client.puts[-1]
    assert client.items == {}


def test_exactly_the_cap_with_an_empty_last_page_is_complete():
    client = PagedClient(count=4, page=2)
    answer = erase(client)
    assert (answer["Deleted"], answer["MoreRemain"]) == (4, False)
    assert client.puts[-1]["Status"] == "complete"


def test_one_past_the_cap_on_a_page_boundary_is_found():
    client = PagedClient(count=5, page=2)
    answer = erase(client)
    assert (answer["Deleted"], answer["MoreRemain"]) == (4, True)


def test_a_named_consent_older_than_the_cap_is_still_erased():
    client = PagedClient(count=6, page=3)
    oldest = min(client.items)[3:]
    answer = erase(client, consent_ids=[oldest, oldest])
    assert answer["ConsentIds"] == [oldest] and answer["MoreRemain"] is False
    assert len(client.items) == 5


def test_an_unreadable_named_consent_stops_the_erasure_before_anything_is_removed(monkeypatch):
    client = PagedClient(count=2, page=3)
    monkeypatch.setattr(
        client,
        "batch_get_item",
        lambda RequestItems: {"Responses": {}, "UnprocessedKeys": RequestItems},  # noqa: N803
    )
    monkeypatch.setattr(administration.time, "sleep", lambda _s: None)
    with pytest.raises(administration.ConsentsUnreadable):
        erase(client, consent_ids=[min(client.items)[3:]])
    assert len(client.items) == 2 and client.puts == []


def test_an_account_erasure_counts_only_that_accounts_consents():
    """Another account's consents under the address neither fill an erasure of
    this account's nor make more of this account's seem to remain."""
    client = PagedClient(count=9, page=2)
    for n, sk in enumerate(sorted(client.items, reverse=True)):
        # The newest five are another account's; the older four are this one's.
        client.items[sk]["Subject"] = "other-sub" if n < 5 else "this-sub"
    answer = erase(client, subject="this-sub")
    assert (answer["Deleted"], answer["MoreRemain"]) == (4, False)
    assert {i["Subject"] for i in client.items.values()} == {"other-sub"}
    assert client.puts[-1]["Status"] == "complete"


def test_an_account_erasure_past_the_cap_counts_only_that_account():
    client = PagedClient(count=7, page=3)
    for n, sk in enumerate(sorted(client.items, reverse=True)):
        client.items[sk]["Subject"] = "other-sub" if n == 0 else "this-sub"
    first = erase(client, subject="this-sub")
    assert (first["Deleted"], first["MoreRemain"]) == (4, True)
    second = erase(client, subject="this-sub")
    assert (second["Deleted"], second["MoreRemain"]) == (2, False)


def test_the_audit_entry_keeps_a_salted_hash_of_the_address_and_counts_only():
    client = PagedClient(count=3, page=5)
    ids = sorted(client.items)
    answer = erase(client)
    audit = client.puts[-1]
    assert audit["Count"] == 3 and audit["Status"] == "complete"
    assert audit["ExpiresAfter"] == int((NOW + timedelta(days=90)).timestamp())
    kept = repr(audit)
    assert EMAIL not in kept and "ana" not in kept.casefold()
    assert not any(i[3:] in kept for i in ids), "no consent id is kept in the audit entry"
    assert "Email" not in audit and "ConsentIds" not in audit
    # The hash can be checked against an address someone names, and only that address.
    method, rounds = audit["EmailHashMethod"].split(":")
    assert method == "pbkdf2-sha256"
    salt = audit["EmailHashSalt"]
    assert audit["EmailHash"] == administration.address_hash(" ANA@example.com ", salt, int(rounds))
    assert audit["EmailHash"] != administration.address_hash("bo@example.com", salt, int(rounds))
    # Each entry has its own salt.
    other = PagedClient(count=1, page=5)
    erase(other)
    assert other.puts[-1]["EmailHashSalt"] != salt
    assert other.puts[-1]["EmailHash"] != audit["EmailHash"]
    # The Admin who erased is still answered the ids removed.
    assert sorted(answer["ConsentIds"]) == [i[3:] for i in ids]


def _names_and_requests(client, subject="this-sub"):
    profile = {
        "PK": {"S": f"pmc#{EMAIL}"},
        "SK": {"S": "account-names"},
        "DisplayName": {"S": "Ana Silva"},
        "ShortNames": {"L": []},
        "Subject": {"S": subject},
        "Version": {"N": "1"},
    }
    client.others[(f"pmc#{EMAIL}", "account-names")] = profile
    client.others[("acn#ana", f"ana silva\t{EMAIL}")] = {"PK": {"S": "acn#ana"}}
    for key in ("pmr#c#call-1", "pmr#vp#vp-1"):
        pointer = administration.request_pointer(EMAIL, key, 1)
        client.others[(pointer["PK"], pointer["SK"])] = {
            k: SER.serialize(v) for k, v in pointer.items()
        }
        client.others[(key, EMAIL)] = {"PK": {"S": key}, "SK": {"S": EMAIL}}


def test_erasing_everything_for_a_person_removes_their_names_and_requests():
    client = PagedClient(count=2, page=5)
    _names_and_requests(client)
    forgotten = []
    answer = erase(client, forget_request=forgotten.append)
    assert answer["NamesRemoved"] is True and answer["RequestsRemoved"] == 2
    assert client.others == {}
    assert forgotten == ["pmr#c#call-1", "pmr#vp#vp-1"]
    audit = client.puts[-1]
    assert (audit["NamesRemoved"], audit["RequestsRemoved"], audit["Extent"]) == (True, 2, "person")


def test_erasing_named_consents_leaves_the_names_and_requests():
    client = PagedClient(count=2, page=5)
    _names_and_requests(client)
    answer = erase(client, consent_ids=[min(client.items)[3:]])
    assert answer["NamesRemoved"] is False and answer["RequestsRemoved"] == 0
    assert (f"pmc#{EMAIL}", "account-names") in client.others
    assert client.puts[-1]["Extent"] == "selected"


def test_an_account_erasure_leaves_names_another_account_keeps_for_the_address():
    client = PagedClient(count=1, page=5)
    _names_and_requests(client, subject="other-sub")
    answer = erase(client, subject="this-sub")
    assert answer["NamesRemoved"] is False
    assert (f"pmc#{EMAIL}", "account-names") in client.others
    # Requests to be added are the address's, whichever account made them.
    assert answer["RequestsRemoved"] == 2


def test_names_or_requests_that_cannot_be_removed_leave_the_erasure_on_record_as_done(monkeypatch):
    from botocore.exceptions import ClientError  # pylint: disable=import-outside-toplevel

    client = PagedClient(count=2, page=5)
    _names_and_requests(client)

    def refused(*_a, **_k):
        raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "DeleteItem")

    monkeypatch.setattr(administration, "forget_requests", refused)
    answer = erase(client)
    assert answer["Deleted"] == 2 and answer["NamesAndRequestsIncomplete"] is True
    audit = client.puts[-1]
    assert audit["Status"] == "complete" and audit["NamesAndRequestsIncomplete"] is True
    assert client.items == {}


def test_an_erasure_in_rounds_removes_the_names_and_requests_with_its_last_round():
    client = PagedClient(count=6, page=3)
    _names_and_requests(client, subject="")
    first = erase(client)
    assert first["MoreRemain"] is True and first["NamesRemoved"] is False
    assert "NamesRemoved" not in client.puts[-1]
    assert (f"pmc#{EMAIL}", "account-names") in client.others
    last = erase(client)
    assert (last["MoreRemain"], last["NamesRemoved"], last["RequestsRemoved"]) == (False, True, 2)
    assert client.puts[-1]["NamesRemoved"] is True and client.others == {}
