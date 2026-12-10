#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the names an account goes by in meetings (no AWS).

What matters: the names are kept within their limits and without characters a
participant list entry cannot hold; they count only for the account they were
kept for; only names an Admin set or confirmed count in a match, and a name
the person changes themselves is no longer confirmed; and the search entries
follow every change, so a name removed is no longer found.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from lma_consent import account_names as names

TABLE = "events"


def test_names_are_trimmed_and_repeats_kept_once():
    display, shorts = names.clean_names(
        "  Robert   Chen ", ["Bob", " bob ", "ROBERT chen", "Bobby"]
    )
    assert display == "Robert Chen"
    assert shorts == ["Bob", "Bobby"]


@pytest.mark.parametrize(
    "display,shorts",
    [
        ("a" * 101, []),
        ("Ok", ["b" * 51]),
        ("Ok", ["a1", "b2", "c3", "d4", "e5", "f6"]),
        ("Robert <bob@example.com>", []),
        ("Ok", ["line\nbreak"]),
        ("tab\there", []),
        (5, []),
        ("Ok", "Bob"),
    ],
)
def test_names_outside_the_limits_are_refused(display, shorts):
    with pytest.raises(names.InvalidNames):
        names.clean_names(display, shorts)


def test_five_different_short_names_are_kept():
    assert len(names.clean_names("", ["a1", "b2", "c3", "d4", "e5", "A1"])[1]) == 5


def test_a_search_needs_three_characters_and_no_filter_characters():
    assert names.search_text("  Rob ") == "rob"
    for text in ("ro", "  r ", None, 'ro"b', "ro\\b", "ro<b"):
        with pytest.raises(names.InvalidNames):
            names.search_text(text)


@pytest.mark.parametrize("text", ["ab\uff02", "ab\uff3c", "ab\uff3c\uff02", "ab\uff1c", "ab\uff1e"])
def test_rejects_search_text_that_normalises_to_a_quote(text):
    with pytest.raises(names.InvalidNames):
        names.search_text(text)


def test_search_text_written_in_full_width_letters_is_searched_normalised():
    assert names.search_text("\uff23\uff2f\uff2e") == "con"


def test_search_entries_are_keyed_by_the_first_three_characters():
    entries = names.index_entries("Bo@Example.com", "Robert Chen", ["Bob", "Bo"])
    keys = {(e["PK"]["S"], e["SK"]["S"]) for e in entries}
    assert keys == {("acn#rob", "robert chen\tbo@example.com"), ("acn#bob", "bob\tbo@example.com")}
    assert all(e["DisplayName"]["S"] == "Robert Chen" for e in entries)


def test_names_count_only_for_the_account_they_were_kept_for():
    profile = {"DisplayName": "Robert Chen", "ShortNames": ["Bob"], "Subject": "sub-1"}
    assert names.account_names(profile, {"sub": "sub-1", "name": "R. Chen"}) == {
        "display_name": "Robert Chen",
        "short_names": ["Bob"],
        "unconfirmed": ["Robert Chen", "Bob"],
        "phone_numbers": [],
        "unconfirmed_phone_numbers": [],
    }
    assert names.account_names(profile, {"sub": "sub-2", "name": "Someone"}) == {
        "display_name": "Someone",
        "short_names": [],
        "unconfirmed": ["Someone"],
        "phone_numbers": [],
        "unconfirmed_phone_numbers": [],
    }
    assert names.account_names(profile, None) is None


def test_the_user_pool_name_stands_in_for_a_missing_display_name():
    profile = {"DisplayName": "", "ShortNames": ["Bob"], "Subject": "sub-1"}
    answer = names.account_names(profile, {"sub": "sub-1", "name": "Robert Chen"})
    assert answer == {
        "display_name": "Robert Chen",
        "short_names": ["Bob"],
        "unconfirmed": ["Robert Chen", "Bob"],
        "phone_numbers": [],
        "unconfirmed_phone_numbers": [],
    }


@pytest.mark.parametrize(
    "value",
    ["<b>Robert</b>", "a" * 101, "line\nbreak", "tab\there", 5, None, "   "],
)
def test_a_user_pool_name_outside_the_rules_for_names_is_not_used(value):
    assert names.pool_name(value) == ""
    answer = names.account_names({}, {"sub": "sub-1", "name": value})
    assert answer["display_name"] == "" and answer["unconfirmed"] == []


@pytest.mark.parametrize(
    "profile,account_name,expected",
    [
        # Nothing confirmed: nothing counts.
        ({"DisplayName": "Robert Chen", "ShortNames": ["Bob"]}, "", ("", [])),
        # Confirmed names count; one added later does not.
        (
            {
                "DisplayName": "Robert Chen",
                "ShortNames": ["Bob", "Bobby"],
                "ConfirmedNames": ["robert chen", "bob"],
            },
            "",
            ("Robert Chen", ["Bob"]),
        ),
        # The user pool name counts only as the value an Admin confirmed.
        ({"ConfirmedAccountName": "robert chen"}, "Robert  CHEN", ("Robert CHEN", [])),
        ({"ConfirmedAccountName": "robert chen"}, "Someone Else", ("", [])),
        ({}, "Robert Chen", ("", [])),
        # A confirmed user pool name breaking the rules for names is still not used.
        ({"ConfirmedAccountName": "<b>x</b>"}, "<b>x</b>", ("", [])),
    ],
)
def test_only_names_an_admin_set_or_confirmed_count_in_a_match(profile, account_name, expected):
    account = {"sub": "sub-1", "name": account_name}
    answer = names.confirmed_account_names({**profile, "Subject": "sub-1"}, account)
    assert (answer["display_name"], answer["short_names"]) == expected
    # Confirmations kept for another account with the address count for nobody.
    other = names.confirmed_account_names({**profile, "Subject": "sub-0"}, account)
    assert (other["display_name"], other["short_names"]) == ("", [])


class FakeClient:
    """The table as a dict of (PK, SK) to item, with the calls these functions make."""

    class exceptions:  # noqa: N801 - mirrors botocore's client.exceptions
        class TransactionCanceledException(Exception):
            pass

    def __init__(self) -> None:
        self.items: Dict[tuple, Dict[str, Any]] = {}
        self.cancel_next = 0
        self.cancel_code = "ConditionalCheckFailed"
        self.writes = 0

    @staticmethod
    def _key(key):
        return (key["PK"]["S"], key["SK"]["S"])

    def get_item(self, TableName, Key, **_kw):  # noqa: N803
        item = self.items.get(self._key(Key))
        return {"Item": item} if item else {}

    def delete_item(self, TableName, Key):  # noqa: N803
        self.items.pop(self._key(Key), None)

    def transact_write_items(self, TransactItems):  # noqa: N803
        if self.cancel_next:
            self.cancel_next -= 1
            error = self.exceptions.TransactionCanceledException()
            error.response = {"CancellationReasons": [{"Code": self.cancel_code}]}
            raise error
        self.writes += 1
        for entry in TransactItems:
            if "Put" in entry:
                item = entry["Put"]["Item"]
                self.items[self._key(item)] = item
            else:
                self.items.pop(self._key(entry["Delete"]["Key"]), None)

    def batch_get_item(self, RequestItems):  # noqa: N803
        keys = RequestItems[TABLE]["Keys"]
        found = [self.items[self._key(k)] for k in keys if self._key(k) in self.items]
        return {"Responses": {TABLE: found}}

    def query(self, TableName, KeyConditionExpression, ExpressionAttributeValues, Limit):  # noqa: N803
        pk = ExpressionAttributeValues[":pk"]["S"]
        prefix = ExpressionAttributeValues[":prefix"]["S"]
        rows = sorted(k for k in self.items if k[0] == pk and k[1].startswith(prefix))
        return {"Items": [self.items[k] for k in rows][:Limit]}


def save(  # pylint: disable=too-many-arguments
    client,
    email="bo@example.com",
    display="Robert Chen",
    shorts=("Bob",),
    sub="sub-1",
    confirmed=False,
    account_name=None,
):
    return names.save_profile(
        client,
        TABLE,
        email=email,
        display_name=display,
        short_names=list(shorts),
        subject=sub,
        updated_by="admin@example.com",
        now=f"2026-11-26T10:00:{client.writes:02d}Z",
        confirmed=confirmed,
        account_name=account_name,
    )


def _confirmed(client, email="bo@example.com", pool=""):
    profile = names.read_profile(client, TABLE, email)
    answer = names.confirmed_account_names(profile, {"sub": "sub-1", "name": pool})
    return answer["display_name"], answer["short_names"]


def test_a_name_removed_is_no_longer_found():
    client = FakeClient()
    save(client)
    assert names.search_index(client, TABLE, "bob", 10) == [
        {"email": "bo@example.com", "name": "Robert Chen"}
    ]
    save(client, display="Rob Chen", shorts=())
    assert names.search_index(client, TABLE, "bob", 10) == []
    assert names.search_index(client, TABLE, "rob", 10) == [
        {"email": "bo@example.com", "name": "Rob Chen"}
    ]
    profiles = names.read_profiles(client, TABLE, ["BO@example.com"])
    assert profiles["bo@example.com"]["ShortNames"] == []


def test_clearing_every_name_removes_the_names_and_their_entries():
    client = FakeClient()
    save(client)
    save(client, display="", shorts=())
    assert client.items == {}


def test_deleting_the_names_removes_their_search_entries():
    client = FakeClient()
    save(client)
    names.delete_profile(client, TABLE, "Bo@example.com")
    assert client.items == {}


def test_a_search_answers_each_address_once():
    client = FakeClient()
    save(client, display="Robert Chen", shorts=["Robbie"])
    save(client, email="ro@example.com", display="Rowan Diaz", shorts=())
    assert names.search_index(client, TABLE, "rob", 10) == [
        {"email": "bo@example.com", "name": "Robert Chen"}
    ]


def test_a_conflicting_change_is_retried_then_reported():
    client = FakeClient()
    client.cancel_next = 1
    assert save(client)["DisplayName"] == "Robert Chen"
    client.cancel_next = names.WRITE_ATTEMPTS
    with pytest.raises(names.NamesChanged):
        save(client, display="Other")


def test_a_write_cancelled_for_another_reason_is_not_reported_as_a_conflict():
    client = FakeClient()
    client.cancel_next, client.cancel_code = 1, "ThrottlingError"
    with pytest.raises(names.NamesNotSaved, match="could not be saved"):
        save(client)


def test_names_a_person_sets_for_themselves_are_not_confirmed():
    client = FakeClient()
    save(client)
    assert _confirmed(client) == ("", [])
    assert names.read_profile(client, TABLE, "bo@example.com")["ConfirmedNames"] == []


def test_names_an_admin_keeps_are_confirmed_with_the_user_pool_name():
    client = FakeClient()
    save(client, confirmed=True, account_name="R. Chen")
    assert _confirmed(client) == ("Robert Chen", ["Bob"])
    profile = names.read_profile(client, TABLE, "bo@example.com")
    assert profile["ConfirmedAccountName"] == "r. chen"
    assert profile["ConfirmedBy"] == "admin@example.com"


def test_a_name_changed_by_its_owner_after_confirmation_is_no_longer_confirmed():
    client = FakeClient()
    save(client, shorts=("Bob", "Robbie"), confirmed=True)
    # The owner keeps Robert Chen and Bob, drops Robbie and adds Alice Jones.
    save(client, shorts=("bob", "Alice Jones"))
    assert _confirmed(client) == ("Robert Chen", ["bob"])
    # Robbie, added back, is not confirmed either: it was dropped.
    save(client, shorts=("bob", "Robbie"))
    assert _confirmed(client) == ("Robert Chen", ["bob"])
    # A new display name is not confirmed until an Admin confirms it.
    save(client, display="Alice Jones", shorts=("bob",))
    assert _confirmed(client) == ("", ["bob"])
    save(client, display="Alice Jones", shorts=("bob",), confirmed=True)
    assert _confirmed(client) == ("Alice Jones", ["bob"])


def test_confirmations_kept_for_an_earlier_account_with_the_address_do_not_carry_over():
    client = FakeClient()
    save(client, confirmed=True, account_name="Robert Chen")
    save(client, sub="sub-2")
    profile = names.read_profile(client, TABLE, "bo@example.com")
    assert profile["Subject"] == "sub-2"
    assert profile["ConfirmedNames"] == [] and profile["ConfirmedAccountName"] == ""


def test_a_confirmed_user_pool_name_is_kept_with_no_other_name():
    client = FakeClient()
    save(client, display="", shorts=(), confirmed=True, account_name="Robert Chen")
    assert _confirmed(client, pool="Robert Chen") == ("Robert Chen", [])
    # The owner saving no names of their own keeps the Admin's confirmation.
    save(client, display="", shorts=())
    assert _confirmed(client, pool="Robert Chen") == ("Robert Chen", [])


def _confirm_as_seen(client, display, shorts, sub="sub-1"):
    return names.save_profile(
        client,
        TABLE,
        email="bo@example.com",
        display_name=display,
        short_names=list(shorts),
        subject=sub,
        updated_by="admin@example.com",
        now="2026-11-26T11:00:00Z",
        confirmed=True,
        unchanged=True,
    )


@pytest.mark.parametrize(
    "seen",
    [("Robert Chen", ["Bob"]), ("Robert Chen", []), ("", ["Bob"]), ("Rob", ["Bob"])],
)
def test_confirming_names_someone_saw_refuses_names_changed_since(seen):
    client = FakeClient()
    save(client, display="Robert Chen", shorts=("Bob", "Bobby"))
    with pytest.raises(names.NamesChanged, match="read them again"):
        _confirm_as_seen(client, *seen)
    # Nothing was written: the person's names stand, unconfirmed.
    profile = names.read_profile(client, TABLE, "bo@example.com")
    assert profile["ShortNames"] == ["Bob", "Bobby"] and profile["ConfirmedNames"] == []


def test_confirming_the_names_kept_now_confirms_them():
    client = FakeClient()
    save(client, display="Robert Chen", shorts=("Bob",))
    _confirm_as_seen(client, "Robert Chen", ["Bob"])
    assert _confirmed(client) == ("Robert Chen", ["Bob"])
    # Names kept for an earlier account with the address are not the account's own.
    other = FakeClient()
    save(other, sub="sub-0")
    with pytest.raises(names.NamesChanged):
        _confirm_as_seen(other, "Robert Chen", ["Bob"])
