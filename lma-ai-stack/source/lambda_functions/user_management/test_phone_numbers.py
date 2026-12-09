# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the phone numbers accounts go by in meetings, in User Management (no AWS).

What is pinned here: an Admin sets a user's phone numbers with their names,
and they are confirmed as the names are; Edit names without numbers keeps
them as they are; Confirm names confirms the numbers the Admin saw and refuses
numbers changed since; User Management lists the numbers no Admin confirmed;
the audit entry says whether numbers were set, never which; the numbers of a
deleted account go with it; and nothing logged holds a full number. The
numbers are fictional (555-01xx).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_account_names as names_tests  # noqa: E402  pylint: disable=wrong-import-position

index = names_tests.index
event = names_tests.event
profile = names_tests.profile
aws_fixture = names_tests.aws_fixture  # the "aws" fixture
USER = names_tests.USER

NUMBER = "12025550123"
OTHER = "12025550143"


def set_names(**fields):
    return index.handler(
        event("setUserAccountNames", {"input": {"username": USER, **fields}}), None
    )


@pytest.fixture(name="audited")
def audited_fixture(aws, monkeypatch):
    entries = []
    monkeypatch.setattr(
        index, "_audit", lambda _e, action, target, details=None: entries.append(details)
    )
    return entries


def test_numbers_an_admin_sets_are_kept_normalised_and_confirmed(aws, audited) -> None:
    answer = set_names(displayName="Uma Patel", phoneNumbers=["+1 (202) 555-0123"])
    assert answer["phoneNumbers"] == [NUMBER] and answer["unconfirmedPhoneNumbers"] == []
    kept = profile(aws, USER)
    assert [v["S"] for v in kept["ConfirmedPhoneNumbers"]["L"]] == [NUMBER]
    assert audited == [{"confirmOnly": False, "phoneNumbersSet": True}]


def test_edit_names_without_numbers_keeps_them(aws, audited) -> None:
    set_names(displayName="Uma Patel", phoneNumbers=[f"+{NUMBER}"])
    answer = set_names(displayName="Uma P.")
    assert answer["phoneNumbers"] == [NUMBER] and answer["unconfirmedPhoneNumbers"] == []
    assert audited[-1] == {"confirmOnly": False, "phoneNumbersSet": False}


def test_a_malformed_number_is_refused(aws, audited) -> None:
    with pytest.raises(Exception, match="country code"):
        set_names(displayName="Uma Patel", phoneNumbers=["202 555 0123"])
    assert profile(aws, USER) is None and audited == []


def test_confirm_names_confirms_the_numbers_the_admin_saw(aws, monkeypatch) -> None:
    names = index._names_module()  # pylint: disable=protected-access
    # The person keeps a number of their own, which waits for an Admin.
    names.save_profile(
        aws.dynamo,
        "events",
        email=USER,
        display_name="Uma Patel",
        short_names=[],
        subject=f"sub-{USER}",
        updated_by=USER,
        now="2026-12-03T10:00:00Z",
        phone_numbers=[f"+{NUMBER}", f"+{OTHER}"],
    )
    listed = {u["email"]: u for u in index.handler(event("listUsers"), None)["users"]}
    assert listed[USER]["unconfirmedPhoneNumbers"] == [NUMBER, OTHER]
    with pytest.raises(Exception, match="read them again"):
        set_names(
            displayName="Uma Patel", shortNames=[], phoneNumbers=[f"+{NUMBER}"], confirmOnly=True
        )
    answer = set_names(
        displayName="Uma Patel",
        shortNames=[],
        phoneNumbers=[f"+{NUMBER}", f"+{OTHER}"],
        confirmOnly=True,
    )
    assert answer["unconfirmedPhoneNumbers"] == [] and answer["unconfirmedNames"] == []


def test_a_deleted_users_numbers_are_removed_with_them(aws) -> None:
    set_names(displayName="Uma Patel", phoneNumbers=[f"+{NUMBER}"])
    index.handler(event("deleteUser", {"input": {"username": USER}}), None)
    assert not [k for k in aws.dynamo.items if USER in k[0] or USER in k[1]]
    assert NUMBER not in str(aws.dynamo.items)


def test_no_full_number_is_logged(aws, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    set_names(displayName="Uma Patel", phoneNumbers=[f"+{NUMBER}"])
    index.handler(event("listUsers"), None)
    assert NUMBER not in caplog.text
