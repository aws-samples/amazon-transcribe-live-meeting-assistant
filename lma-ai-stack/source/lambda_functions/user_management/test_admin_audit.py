# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Each Admin change to an account names the Admin who made it, and when (no AWS).

``createUser``, ``setUserRole``, ``deleteUser`` and ``setUserAccountNames`` each
log one ``admin action:`` line once the change is made, naming the action, the
Admin (the configuration store's identity: the email address, else the Cognito
username), the account and the time, and keep the same entry in the meetings
table under ``admaudit#``, expiring with the meeting records. A change that is
refused, or rolled back, records nothing; an entry that cannot be written does
not fail the change. The audit table is the in-memory one conftest.py provides.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("USER_POOL_ID", "us-east-1_testpool")


def _load_index():
    spec = importlib.util.spec_from_file_location(
        "user_management_index_audit", Path(__file__).resolve().parent / "index.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


with mock.patch("boto3.client"):
    index = _load_index()

ADMIN = "admin@example.com"
PREFIX = "admin action: "


class NotFound(ClientError):
    def __init__(self) -> None:
        super().__init__({"Error": {"Code": "UserNotFoundException", "Message": "no"}}, "Get")


class Exists(ClientError):
    def __init__(self) -> None:
        super().__init__({"Error": {"Code": "UsernameExistsException", "Message": "no"}}, "Create")


class FakeCognito:
    """The slice of cognito-idp the four operations use."""

    def __init__(self) -> None:
        self.groups = {ADMIN: {"Admin"}, "other@example.com": {"Admin"}, "pat@example.com": set()}
        self.add_error: ClientError | None = None
        self.exceptions = SimpleNamespace(
            UserNotFoundException=NotFound, UsernameExistsException=Exists
        )

    def get_paginator(self, _name):
        admins = [u for u, g in self.groups.items() if "Admin" in g]
        return SimpleNamespace(paginate=lambda **_k: [{"Users": [{"Username": u} for u in admins]}])

    def admin_list_groups_for_user(self, Username, **_k):  # noqa: N803
        return {"Groups": [{"GroupName": g} for g in self.groups.get(Username, set())]}

    def admin_add_user_to_group(self, Username, GroupName, **_k):  # noqa: N803
        if self.add_error is not None:
            raise self.add_error
        self.groups.setdefault(Username, set()).add(GroupName)

    def admin_remove_user_from_group(self, Username, GroupName, **_k):  # noqa: N803
        self.groups[Username].discard(GroupName)

    def admin_create_user(self, Username, **_k):  # noqa: N803
        self.groups[Username] = set()

    def admin_delete_user(self, Username, **_k):  # noqa: N803
        self.groups.pop(Username, None)

    def admin_get_user(self, Username, **_k):  # noqa: N803
        return {
            "Username": Username,
            "UserAttributes": [
                {"Name": "email", "Value": Username},
                {"Name": "sub", "Value": f"sub-{Username}"},
            ],
        }


@pytest.fixture(name="cognito")
def cognito_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeCognito:
    fake = FakeCognito()
    monkeypatch.setattr(index, "cognito", fake)
    monkeypatch.setattr(index, "EVENT_SOURCING_TABLE", "events")
    monkeypatch.setattr(index, "MEETING_RECORD_EXPIRATION_DAYS", 2.0)
    # What a deletion does besides deleting the account, which other tests cover.
    for name in (
        "_delete_notification_preferences",
        "_delete_last_sign_in",
        "_delete_account_names",
    ):
        monkeypatch.setattr(index, name, lambda *_a: None)
    monkeypatch.setattr(index, "_withdraw_advance_consents", lambda *_a: True)
    monkeypatch.setattr(index, "_erase_advance_consents", lambda *_a: 0)
    return fake


def event(field: str, arguments: dict, *, claims: dict | None = None) -> dict:
    return {
        "info": {"fieldName": field},
        "identity": {"claims": claims or {"cognito:username": ADMIN, "cognito:groups": ["Admin"]}},
        "arguments": arguments,
    }


def lines(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [
        json.loads(r.getMessage()[len(PREFIX) :])
        for r in caplog.records
        if r.getMessage().startswith(PREFIX)
    ]


@pytest.fixture(autouse=True)
def _info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")


def test_a_role_change_is_logged_and_kept_naming_the_admin_who_made_it(
    cognito, audit_table, caplog
) -> None:
    index.handler(
        event("setUserRole", {"input": {"username": "pat@example.com", "role": "Admin"}}), None
    )

    (line,) = lines(caplog)
    assert (line["Action"], line["Actor"], line["Target"]) == (
        "user.set_role",
        ADMIN,
        "pat@example.com",
    )
    assert line["Details"] == {"from": "User", "to": "Admin"}
    (put,) = audit_table.items
    item = put["Item"]
    assert put["TableName"] == "events"
    assert item["PK"]["S"] == "admaudit#" + line["At"][:7]
    assert item["SK"]["S"] == f"{line['At']}#{line['AuditId']}"
    assert (item["Actor"]["S"], item["Target"]["S"]) == (ADMIN, "pat@example.com")
    at = datetime.strptime(line["At"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    assert int(item["ExpiresAfter"]["N"]) == int(at.timestamp() + 2 * 86400)


def test_the_actor_is_the_email_address_when_the_token_carries_one(cognito, caplog) -> None:
    claims = {"cognito:username": "a1b2", "email": ADMIN, "cognito:groups": ["Admin"]}
    index.handler(
        event(
            "setUserRole",
            {"input": {"username": "pat@example.com", "role": "Participant"}},
            claims=claims,
        ),
        None,
    )
    assert [line["Actor"] for line in lines(caplog)] == [ADMIN]


def test_a_refused_change_records_nothing(cognito, audit_table, caplog) -> None:
    with pytest.raises(Exception, match="your own role"):
        index.handler(event("setUserRole", {"input": {"username": ADMIN, "role": "User"}}), None)
    assert lines(caplog) == [] and audit_table.items == []


def test_a_new_user_is_recorded_with_its_role_and_the_admin_who_created_it(
    cognito, audit_table, caplog
) -> None:
    index.handler(
        event("createUser", {"input": {"email": "new@example.com", "role": "Participant"}}), None
    )

    (line,) = lines(caplog)
    assert (line["Action"], line["Actor"], line["Target"]) == (
        "user.create",
        ADMIN,
        "new@example.com",
    )
    assert line["Details"] == {"role": "Participant", "forMeeting": False, "namesSet": False}
    assert len(audit_table.items) == 1


def test_a_creation_that_is_rolled_back_is_not_recorded(cognito, audit_table, caplog) -> None:
    cognito.add_error = ClientError({"Error": {"Code": "Internal", "Message": "no"}}, "Add")
    with pytest.raises(ClientError):
        index.handler(
            event("createUser", {"input": {"email": "new@example.com", "role": "Admin"}}), None
        )
    assert lines(caplog) == [] and audit_table.items == []


def test_a_deletion_is_recorded_naming_the_admin_and_the_account(cognito, caplog) -> None:
    index.handler(event("deleteUser", {"input": {"username": "other@example.com"}}), None)

    (line,) = lines(caplog)
    assert (line["Action"], line["Actor"], line["Target"]) == (
        "user.delete",
        ADMIN,
        "other@example.com",
    )
    assert line["Details"] == {
        "role": "Admin",
        "subject": "sub-other@example.com",
        "consentRecordsDeleted": False,
    }


def test_a_deletion_with_its_consent_records_names_the_account_by_its_subject_only(
    cognito, audit_table, caplog
) -> None:
    index.handler(
        event(
            "deleteUser",
            {"input": {"username": "pat@example.com", "deleteConsentRecords": True}},
        ),
        None,
    )

    (line,) = lines(caplog)
    assert line["Target"] == "sub-pat@example.com"
    assert "pat@example.com" not in json.dumps(audit_table.items[0]["Item"]).replace(
        "sub-pat@example.com", ""
    )


def test_names_an_admin_sets_are_recorded_naming_the_admin(cognito, monkeypatch, caplog) -> None:
    monkeypatch.setattr(index, "_save_names", lambda *_a, **_k: {})
    monkeypatch.setattr(index, "_with_names", lambda user, *_a: user)
    module = SimpleNamespace(
        clean_names=lambda display, short: (display or "", list(short or [])),
        InvalidNames=ValueError,
        pool_name=lambda name: name or "",
        normalize_name=lambda name: name,
    )
    monkeypatch.setattr(index, "_names_module", lambda: module)

    index.handler(
        event(
            "setUserAccountNames",
            {"input": {"username": "pat@example.com", "displayName": "Pat Lee"}},
        ),
        None,
    )

    (line,) = lines(caplog)
    assert (line["Action"], line["Actor"], line["Target"]) == (
        "user.set_names",
        ADMIN,
        "pat@example.com",
    )
    # The names themselves are not logged.
    assert "Pat Lee" not in json.dumps(line)


def test_an_entry_that_cannot_be_written_does_not_fail_the_change(
    cognito, audit_table, monkeypatch, caplog
) -> None:
    def refuse(**_kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "PutItem")

    monkeypatch.setattr(audit_table, "put_item", refuse)

    result = index.handler(
        event("setUserRole", {"input": {"username": "pat@example.com", "role": "Admin"}}), None
    )

    assert result["username"] == "pat@example.com"
    assert [line["Action"] for line in lines(caplog)] == ["user.set_role"]
    assert any("Could not keep the audit entry" in r.getMessage() for r in caplog.records)
