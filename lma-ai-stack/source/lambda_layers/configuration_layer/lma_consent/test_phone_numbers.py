#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the phone numbers an account goes by in meetings (no AWS).

What matters: a number is kept as its digits with the country code, and one
written without a country code is refused; a display name is read as a phone
label only when it is digits and masks with enough digits showing; a label
matches a number of its length whose digits it shows; a label that fits two
listed people's numbers matches nobody; only a number an Admin confirmed
counts; the numbers are kept and removed with the names, never written to a
search entry, and recorded only masked. All numbers are fictional (555-01xx).
"""

from __future__ import annotations

import pytest
from test_account_names import TABLE, FakeClient

from lma_consent import account_names as names
from lma_consent import advance
from lma_consent import phone_numbers as phones

# +1 202 555 0123 and +1 202 555 0143: a label showing only the digits they
# share ("1202555****") fits both; Zoom's ("1202****123") shows one that differs.
ANA = "12025550123"
BO = "12025550143"


# ── normalisation and validation ────────────────────────────────────────────


@pytest.mark.parametrize(
    "typed",
    [
        "+1 202 555 0123",
        "+1 (202) 555-0123",
        "+1.202.555.0123",
        "001 202 555 0123",
        " +12025550123 ",
    ],
)
def test_a_number_is_kept_as_its_digits_with_the_country_code(typed):
    assert phones.clean_number(typed) == ANA


@pytest.mark.parametrize(
    "typed,reason",
    [
        ("202 555 0123", "country code"),
        ("12025550123", "country code"),
        ("+1 555 CALL ME", "only digits"),
        ("+1 202 555 0123 ext 4", "only digits"),
        ("+12345", "7 to 15 digits"),
        ("+1234567890123456", "7 to 15 digits"),
        ("+0 202 555 0123", "does not start with 0"),
        (12025550123, "must be text"),
    ],
)
def test_a_malformed_number_is_refused_with_the_reason(typed, reason):
    with pytest.raises(phones.InvalidPhoneNumber, match=reason):
        phones.clean_number(typed)


def test_numbers_are_kept_once_and_at_most_three():
    assert phones.clean_numbers(["+1 202 555 0123", "+12025550123", "", "+44 20 7946 0018"]) == [
        ANA,
        "442079460018",
    ]
    with pytest.raises(phones.InvalidPhoneNumber, match="At most 3"):
        phones.clean_numbers(["+12025550101", "+12025550102", "+12025550103", "+12025550104"])
    with pytest.raises(phones.InvalidPhoneNumber, match="a list"):
        phones.clean_numbers("+12025550123")
    assert phones.clean_numbers(None) == []


def test_a_refused_number_is_reported_as_a_name_that_cannot_be_kept():
    with pytest.raises(names.InvalidNames, match="country code"):
        names.clean_phone_numbers(["555 0100"])


# ── phone labels ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "label,pattern",
    [
        ("1202****123", "1202****123"),
        ("1202****123 (Guest)", "1202****123"),
        ("+1 202 ****123 (Guest)", "1202****123"),
        ("+1 (202) 555-0123", ANA),
        ("12025550123", ANA),
        ("1202****123 (Host, me)", "1202****123"),
    ],
)
def test_a_phone_label_is_read_as_its_digits_and_masks(label, pattern):
    assert phones.label_pattern(label) == pattern


@pytest.mark.parametrize(
    "label",
    [
        "Ana Silva",
        "1202***** (Guest)",  # four digits showing
        "15****23",  # four digits showing
        "Call-in user 1202****123",
        "1202####123",
        "1202****123 Guest",
        "",
        None,
        "1" * 16,
    ],
)
def test_a_name_that_is_not_a_phone_label_with_six_digits_showing_is_not_one(label):
    assert phones.label_pattern(label) is None


def test_a_masked_label_matches_the_number_whose_digits_it_shows():
    assert phones.label_matches(phones.label_pattern("1202****123"), ANA)
    assert not phones.label_matches(phones.label_pattern("1202****123"), BO)
    # The lengths must be equal: the same digits on a longer number do not match.
    assert not phones.label_matches(phones.label_pattern("1202****123"), "120255501230")
    assert not phones.label_matches(phones.label_pattern("120****123"), ANA)
    # An unmasked label is the whole number.
    assert phones.label_matches(phones.label_pattern("+1 202 555 0123"), ANA)
    assert not phones.label_matches(None, ANA)


def test_a_number_is_recorded_masked_but_for_its_last_three_digits():
    assert phones.masked_number(ANA) == "********123"
    assert ANA not in phones.masked_number(ANA)


# ── matching attendees to the participant list ──────────────────────────────

LISTED = [
    {"name": "Ana Silva", "email": "ana@example.com"},
    {"name": "Bo Chen", "email": "bo@example.com"},
]


def test_an_attendee_shown_by_a_phone_label_is_matched_by_a_confirmed_number():
    accounts = {"ana@example.com": {"phone_numbers": [ANA]}}
    matches = advance.match_listed(["1202****123 (Guest)"], LISTED, accounts)
    assert matches == {
        "1202****123 (Guest)": {
            "name": "Ana Silva",
            "email": "ana@example.com",
            "source": "phone_number",
            "phone_number": "********123",
        }
    }


def test_a_label_two_listed_peoples_numbers_fit_matches_nobody():
    # "1202555****" shows only digits Ana's and Bo's numbers share.
    accounts = {
        "ana@example.com": {"phone_numbers": [ANA]},
        "bo@example.com": {"phone_numbers": [BO]},
    }
    assert advance.match_listed(["1202555****"], LISTED, accounts) == {}
    # The digit that differs tells them apart.
    assert advance.match_listed(["1202****123"], LISTED, accounts)["1202****123"]["email"] == (
        "ana@example.com"
    )


def test_a_label_matches_only_a_number_of_its_length():
    accounts = {"ana@example.com": {"phone_numbers": ["4455501001234"]}}
    assert advance.match_listed(["1202****123"], LISTED, accounts) == {}


def test_a_label_with_too_few_digits_showing_matches_nobody():
    accounts = {"ana@example.com": {"phone_numbers": [ANA]}}
    assert advance.match_listed(["1*********3", "15*******23"], LISTED, accounts) == {}


def test_a_phone_label_and_a_name_of_the_same_person_shown_together_match_nobody():
    accounts = {"ana@example.com": {"phone_numbers": [ANA]}}
    assert advance.match_listed(["1202****123", "Ana Silva"], LISTED, accounts) == {}


def test_a_phone_label_needs_a_listed_person_with_that_number():
    assert advance.match_listed(["1202****123"], LISTED, {}) == {}
    assert advance.match_listed(["1202****123"], LISTED) == {}


def test_only_a_confirmed_number_counts_in_a_match():
    profile = {"Subject": "sub-1", "PhoneNumbers": [ANA, BO], "ConfirmedPhoneNumbers": [BO]}
    confirmed = names.confirmed_account_names(profile, {"sub": "sub-1"})
    assert confirmed["phone_numbers"] == [BO]
    every = names.account_names(profile, {"sub": "sub-1"})
    assert every["phone_numbers"] == [ANA, BO]
    assert every["unconfirmed_phone_numbers"] == [ANA]
    accounts = {"ana@example.com": confirmed}
    assert advance.match_listed(["1202****123"], LISTED, accounts) == {}
    # Numbers kept for an earlier account with the address do not count.
    assert names.confirmed_account_names(profile, {"sub": "sub-2"})["phone_numbers"] == []


# ── keeping them ────────────────────────────────────────────────────────────


def save(client, numbers, confirmed=False, display="Robert Chen", shorts=("Bob",), **kwargs):
    return names.save_profile(
        client,
        TABLE,
        email="bo@example.com",
        display_name=display,
        short_names=list(shorts),
        subject=kwargs.pop("sub", "sub-1"),
        updated_by="admin@example.com",
        now=f"2026-12-03T10:00:{client.writes:02d}Z",
        confirmed=confirmed,
        phone_numbers=numbers,
        **kwargs,
    )


def _profile(client):
    return names.read_profile(client, TABLE, "bo@example.com")


def test_numbers_a_person_sets_wait_and_an_admin_confirms_them():
    client = FakeClient()
    save(client, ["+1 202 555 0143"])
    assert _profile(client)["PhoneNumbers"] == [BO]
    assert _profile(client)["ConfirmedPhoneNumbers"] == []
    save(client, [f"+{BO}"], confirmed=True)
    assert _profile(client)["ConfirmedPhoneNumbers"] == [BO]
    # The owner adds a second number: the first stays confirmed, the new one waits.
    save(client, [f"+{BO}", f"+{ANA}"])
    assert _profile(client)["ConfirmedPhoneNumbers"] == [BO]


def test_saving_names_without_numbers_keeps_the_numbers_and_their_confirmation():
    client = FakeClient()
    save(client, [f"+{BO}"], confirmed=True)
    save(client, None, display="Rob Chen")
    assert _profile(client)["PhoneNumbers"] == [BO]
    assert _profile(client)["ConfirmedPhoneNumbers"] == [BO]
    # An Admin saving names without numbers confirms no number it did not see.
    save(client, [f"+{BO}", f"+{ANA}"])
    save(client, None, confirmed=True)
    assert _profile(client)["ConfirmedPhoneNumbers"] == [BO]


def test_numbers_alone_are_kept_and_an_empty_list_removes_them():
    client = FakeClient()
    save(client, [f"+{BO}"], display="", shorts=())
    assert _profile(client)["PhoneNumbers"] == [BO]
    save(client, [], display="", shorts=())
    assert client.items == {}


def test_numbers_are_never_written_to_a_search_entry():
    client = FakeClient()
    save(client, [f"+{BO}"], display="", shorts=())
    assert [key for key in client.items if key[0].startswith("acn#")] == []
    assert names.search_index(client, TABLE, BO[:3], 10) == []


def test_erasing_the_names_removes_the_numbers():
    client = FakeClient()
    save(client, [f"+{BO}"], confirmed=True)
    names.delete_profile(client, TABLE, "bo@example.com")
    assert client.items == {}
    assert BO not in str(client.items)


def test_numbers_kept_for_an_earlier_account_with_the_address_are_not_carried_over():
    client = FakeClient()
    save(client, [f"+{BO}"], confirmed=True)
    save(client, None, sub="sub-2")
    assert _profile(client)["PhoneNumbers"] == []


def test_confirming_numbers_someone_saw_refuses_numbers_changed_since():
    client = FakeClient()
    save(client, [f"+{BO}", f"+{ANA}"])
    with pytest.raises(names.NamesChanged, match="read them again"):
        save(client, [f"+{BO}"], confirmed=True, unchanged=True)
    assert _profile(client)["ConfirmedPhoneNumbers"] == []
    save(client, [f"+{BO}", f"+{ANA}"], confirmed=True, unchanged=True)
    assert _profile(client)["ConfirmedPhoneNumbers"] == [BO, ANA]


def test_a_malformed_number_is_refused_and_nothing_is_written():
    client = FakeClient()
    with pytest.raises(names.InvalidNames):
        save(client, ["555 0100"])
    assert client.items == {}
