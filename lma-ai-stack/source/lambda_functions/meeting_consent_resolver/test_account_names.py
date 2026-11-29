#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Attendees matched by the names a listed person's LMA account goes by.

Besides the name a participant list entry gives a person, the account that
holds the listed address can carry a display name (or the user pool's standard
``name``) and short names. Each counts as one of that person's names, under the
same rule as the list's: only one listed person goes by it, and only one
attendee shows a name of that person. An account's own names count only once
an Admin set or confirmed them; the list's name always counts. The record says
which name matched, never the address. No AWS.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_advance_consent as advance  # noqa: E402  pylint: disable=wrong-import-position

base = advance.base
index = advance.index
SER = advance.SER


FakeCognito = advance.FakeCognito


class NamedDynamo(advance.AdvanceDynamo):
    """And the names kept for each address (pmc#<address>, account-names)."""

    def __init__(self) -> None:
        super().__init__()
        self.profiles: Dict[str, Dict[str, Any]] = {}

    def name(  # pylint: disable=too-many-arguments
        self,
        email: str,
        display: str = "",
        shorts=(),
        subject: str = "",
        confirmed=True,
        account_name: str = "",
    ) -> None:
        """Names kept for an address. ``confirmed`` True confirms every name, or
        names the ones confirmed; ``account_name`` is the user pool name confirmed."""
        every = [n for n in [display, *shorts] if n]
        chosen = every if confirmed is True else list(confirmed or [])
        self.profiles[email] = {
            "PK": SER.serialize(f"pmc#{email}"),
            "SK": SER.serialize("account-names"),
            "DisplayName": SER.serialize(display),
            "ShortNames": SER.serialize(list(shorts)),
            "ConfirmedNames": SER.serialize([index.consent.normalize_name(n) for n in chosen]),
            "ConfirmedAccountName": SER.serialize(index.consent.normalize_name(account_name)),
            "Subject": SER.serialize(subject or f"sub-{email}"),
            "UpdatedAt": SER.serialize(advance.iso(advance.NOW)),
        }

    def batch_get_item(self, RequestItems):  # noqa: N803
        [(table, request)] = RequestItems.items()
        found = [
            self.profiles[k["PK"]["S"][4:]]
            for k in request["Keys"]
            if k["PK"]["S"][4:] in self.profiles
        ]
        return {"Responses": {table: found}}


@pytest.fixture
def named(monkeypatch):
    fake = NamedDynamo()
    fake.put_meeting(
        Participants=[
            {"name": "", "email": "ana@example.com"},
            {"name": "Bo Chen", "email": "bo@example.com"},
            {"name": "", "email": "cy@example.com"},
        ],
        Status="TRANSCRIBING",
    )
    cognito = FakeCognito(
        {
            "ana@example.com": {"sub": "sub-ana@example.com"},
            "bo@example.com": {"sub": "sub-bo@example.com", "name": "Robert Chen"},
            "cy@example.com": {"sub": "sub-cy@example.com", "name": "Cy Diaz"},
        }
    )
    monkeypatch.setattr(index, "DYNAMODB", fake)
    monkeypatch.setattr(index, "COGNITO", cognito)
    monkeypatch.setattr(index, "USER_POOL_ID", "pool")
    monkeypatch.setattr(index, "_ACCOUNTS", {})
    monkeypatch.setattr(index, "VIRTUAL_PARTICIPANT_TABLE", "lma-vps")
    monkeypatch.setattr(index, "S3", base.FakeS3())
    monkeypatch.setattr(index, "_STORE", base.FakeStore())
    fake.cognito = cognito
    return fake


start = advance.start
present = advance.present


def test_a_list_entry_with_no_name_matches_by_the_accounts_display_name(named) -> None:
    given = named.give("ana@example.com")
    named.name("ana@example.com", display="Ana Silva")
    start()
    [event] = present("ana silva")["Events"]
    assert event["PreMeeting"]["ConsentId"] == given["ConsentId"]
    assert event["PreMeeting"]["MatchBasis"] == "display_name"
    assert event["PreMeeting"]["MatchedNameSource"] == "display_name"
    assert event["PreMeeting"]["ListedName"] is None
    assert "@" not in str(event)


def test_an_attendee_is_matched_by_a_short_name_of_the_account(named) -> None:
    named.give("ana@example.com")
    named.name("ana@example.com", display="Ana Silva", shorts=["Ani"])
    start()
    [event] = present("ANI")["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "short_name"


def test_the_list_entrys_name_is_recorded_as_the_name_matched(named) -> None:
    named.give("bo@example.com")
    start()
    [event] = present("Bo Chen")["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "list"


def test_the_user_pool_name_is_the_display_name_of_an_account_with_none(named) -> None:
    named.give("cy@example.com")
    named.name("cy@example.com", account_name="Cy Diaz")
    start()
    [event] = present("Cy Diaz")["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "display_name"


def test_names_kept_for_another_account_with_the_address_are_not_used(named) -> None:
    named.give("ana@example.com")
    named.name("ana@example.com", display="Ana Silva", subject="sub-of-an-earlier-account")
    start()
    assert present("Ana Silva")["Events"] == []


def test_a_name_two_listed_people_go_by_matches_nobody(named) -> None:
    named.give("ana@example.com")
    named.give("bo@example.com")
    named.name("ana@example.com", display="Ana Silva", shorts=["Bo Chen"])
    start()
    assert present("Bo Chen")["Events"] == []
    assert named.queries == []


def test_two_attendees_showing_two_names_of_one_person_match_nobody(named) -> None:
    named.give("bo@example.com")
    named.name("bo@example.com", account_name="Robert Chen")
    start()
    assert present("Bo Chen", "Robert Chen")["Events"] == []


def test_the_user_pool_is_asked_once_for_attendees_listed_again(named) -> None:
    named.give("bo@example.com")
    start()
    present("Somebody")
    present("Somebody", "Somebody Else")
    assert sorted(named.cognito.reads) == ["ana@example.com", "bo@example.com", "cy@example.com"]


def test_nothing_given_in_advance_is_counted_while_the_accounts_cannot_be_read(named) -> None:
    named.give("bo@example.com")
    named.cognito.fail = True
    start()
    assert present("Bo Chen")["Events"] == []
    # The next listing tries again.
    named.cognito.fail = False
    index._ACCOUNTS.clear()
    [event] = present("Bo Chen", "Somebody")["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "list"


def test_a_second_name_of_a_person_already_counted_matches_nobody(named) -> None:
    named.give("bo@example.com")
    named.name("bo@example.com", account_name="Robert Chen")
    start()
    [first] = present("Bo Chen")["Events"]
    assert first["Source"] == "pre_meeting"
    # Later another attendee shows another name of the same listed person.
    record = present("Bo Chen", "Robert Chen")
    assert [e["ParticipantName"] for e in record["Events"]] == ["Bo Chen"]


def test_a_second_name_of_a_person_who_has_left_matches_nobody(named) -> None:
    named.give("bo@example.com")
    named.name("bo@example.com", account_name="Robert Chen")
    start()
    present("Bo Chen")
    record = present("Robert Chen")
    assert [e["ParticipantName"] for e in record["Events"]] == ["Bo Chen"]


def test_a_full_account_cache_is_pruned_safely_while_lookups_run_together(
    named, monkeypatch
) -> None:
    monkeypatch.setattr(index, "MAX_CACHED_ACCOUNTS", 50)
    for n in range(50):
        index._ACCOUNTS[f"old{n}@example.com"] = (0.0, None)
    emails = [f"p{n}@example.com" for n in range(40)] + ["bo@example.com"]
    answer = index.listed_account_names(emails)
    assert answer is not None and answer["bo@example.com"]["sub"] == "sub-bo@example.com"
    assert len(index._ACCOUNTS) <= 50


# ── only confirmed names count ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "names,shown",
    [
        # A display name the person set for themselves, not confirmed.
        ({"display": "Dee Unlisted", "confirmed": []}, "Dee Unlisted"),
        # A short name added after the others were confirmed.
        (
            {"display": "Ana Silva", "shorts": ["Dee Unlisted"], "confirmed": ["Ana Silva"]},
            "Dee Unlisted",
        ),
        # A user pool name no Admin confirmed.
        ({}, "Cy Diaz"),
        # A user pool name changed after an Admin confirmed another one.
        ({"account_name": "Cy Diaz Old"}, "Cy Diaz"),
    ],
)
def test_an_account_name_no_admin_confirmed_matches_nobody(named, names, shown) -> None:
    named.give("ana@example.com")
    named.give("cy@example.com")
    if names:
        email = "cy@example.com" if "account_name" in names else "ana@example.com"
        named.name(
            email,
            display=names.get("display", ""),
            shorts=names.get("shorts", ()),
            confirmed=names.get("confirmed", True),
            account_name=names.get("account_name", ""),
        )
    start()
    assert present(shown)["Events"] == []


def test_a_confirmed_name_matches_while_another_of_the_persons_names_is_not(named) -> None:
    given = named.give("ana@example.com")
    named.name("ana@example.com", display="Ana Silva", shorts=["Ani"], confirmed=["Ana Silva"])
    start()
    assert present("Ani")["Events"] == []
    [event] = present("Ana Silva")["Events"]
    assert event["PreMeeting"]["ConsentId"] == given["ConsentId"]
    assert event["PreMeeting"]["MatchedNameSource"] == "display_name"


def test_the_list_entrys_name_counts_whatever_the_accounts_names_are(named) -> None:
    named.give("bo@example.com")
    named.name("bo@example.com", display="Robert Chen", confirmed=[])
    start()
    [event] = present("Bo Chen")["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "list"


def test_an_unconfirmed_name_does_not_stand_in_the_way_of_a_confirmed_one(named) -> None:
    named.give("bo@example.com")
    # Ana's own name equal to Bo's list entry is not one of her names in a match.
    named.name("ana@example.com", display="Bo Chen", confirmed=[])
    start()
    [event] = present("Bo Chen")["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "list"
