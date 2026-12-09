#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Attendees shown by a phone label, matched by a listed person's phone numbers.

A meeting platform shows someone who joined by phone by a label made from
their number (``1202****123 (Guest)``). The account holding a listed address
can keep phone numbers with its names; a label counts as that person's name
when it fits exactly one listed person's confirmed number. The record says the
match was by phone number and which number by its masked form only; neither
the record nor the logs hold the full number. No AWS; the numbers are
fictional (555-01xx).
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_account_names as named_tests  # noqa: E402  pylint: disable=wrong-import-position

advance = named_tests.advance
index = named_tests.index
SER = named_tests.SER
named = named_tests.named  # the fixture
start = named_tests.start
present = named_tests.present

ANA = "12025550123"
CY = "12025550143"


def numbers(fake, email: str, kept, confirmed=None) -> None:
    """Phone numbers kept for an address, with its names; ``confirmed`` defaults to all."""
    if email not in fake.profiles:
        fake.name(email)
    fake.profiles[email]["PhoneNumbers"] = SER.serialize(list(kept))
    fake.profiles[email]["ConfirmedPhoneNumbers"] = SER.serialize(
        list(kept if confirmed is None else confirmed)
    )


def test_an_attendee_shown_by_a_masked_phone_label_is_matched_by_a_confirmed_number(
    named,
) -> None:
    given = named.give("ana@example.com")
    numbers(named, "ana@example.com", [ANA])
    start()
    [event] = present("1202****123 (Guest)")["Events"]
    assert event["ParticipantName"] == "1202****123 (Guest)"
    assert event["PreMeeting"]["ConsentId"] == given["ConsentId"]
    assert event["PreMeeting"]["MatchBasis"] == "display_name"
    assert event["PreMeeting"]["MatchedNameSource"] == "phone_number"
    assert event["PreMeeting"]["MatchedPhoneNumber"] == "********123"
    assert ANA not in json.dumps(named.consent(), default=str)


def test_a_number_no_admin_confirmed_matches_nobody(named) -> None:
    named.give("ana@example.com")
    numbers(named, "ana@example.com", [ANA], confirmed=[])
    start()
    assert present("1202****123")["Events"] == []


def test_a_label_two_listed_peoples_numbers_fit_matches_nobody(named) -> None:
    named.give("ana@example.com")
    named.give("cy@example.com")
    numbers(named, "ana@example.com", [ANA])
    numbers(named, "cy@example.com", [CY])
    start()
    # Only digits both numbers share are shown.
    assert present("1202555****")["Events"] == []


def test_a_label_of_another_length_matches_nobody(named) -> None:
    named.give("ana@example.com")
    numbers(named, "ana@example.com", [ANA])
    start()
    assert present("1202*****123")["Events"] == []


def test_the_full_number_is_never_logged(named, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    given = named.give("ana@example.com")
    numbers(named, "ana@example.com", [ANA])
    start()
    present("1202****123 (Guest)")
    index.handler(
        {"advanceConsentWithdrawn": {"CallId": advance.CALL_ID, "ConsentId": given["ConsentId"]}},
        None,
    )
    last = named.consent()["Events"][-1]
    assert last["PreMeeting"]["Withdrawn"] is True
    assert last["PreMeeting"]["MatchedPhoneNumber"] == "********123"
    assert caplog.records, "the flow logs"
    assert ANA not in caplog.text


@pytest.mark.parametrize("label", ["1202****123", "+1 202 555 0123", "1202****123 (Guest)"])
def test_a_masked_or_full_label_with_or_without_a_role_matches(named, label) -> None:
    named.give("ana@example.com")
    numbers(named, "ana@example.com", [ANA])
    start()
    [event] = present(label)["Events"]
    assert event["PreMeeting"]["MatchedNameSource"] == "phone_number"
