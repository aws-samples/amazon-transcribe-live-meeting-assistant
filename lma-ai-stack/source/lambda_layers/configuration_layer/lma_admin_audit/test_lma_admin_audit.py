# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""lma_admin_audit: who made an administrative change, and when (no AWS)."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lma_admin_audit as audit  # noqa: E402

NOW = datetime(2026, 12, 3, 10, 15, 30, 123000, tzinfo=timezone.utc)


class Client:
    def __init__(self) -> None:
        self.items: list = []

    def put_item(self, **kwargs) -> dict:
        self.items.append(kwargs)
        return {}


@pytest.fixture(autouse=True)
def _no_default_client(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse():
        raise AssertionError("the tests pass a client")

    monkeypatch.setattr(audit, "default_client", refuse)


@pytest.mark.parametrize(
    ("identity", "actor"),
    [
        (
            {"claims": {"email": "a@example.com", "cognito:username": "u1", "sub": "s"}},
            "a@example.com",
        ),
        ({"claims": {"cognito:username": "u1", "sub": "s"}}, "u1"),
        ({"username": "u2", "claims": {"sub": "s"}}, "u2"),
        ({"claims": {"sub": "s"}}, "s"),
        (
            {"userArn": "arn:aws:sts::assumed-role/Operator/session"},
            "arn:aws:sts::assumed-role/Operator/session",
        ),
        ({}, "unknown"),
        (None, "unknown"),
    ],
)
def test_the_actor_is_the_configuration_stores_identity(identity, actor) -> None:
    assert audit.actor_of({"identity": identity}) == actor


def test_an_actor_is_never_read_from_the_request_arguments() -> None:
    event = {"identity": {"claims": {"sub": "s"}}, "arguments": {"email": "forged@example.com"}}
    assert audit.actor_of(event) == "s"


def test_an_entry_is_logged_and_written_with_the_retention_of_meeting_records(caplog) -> None:
    client = Client()
    caplog.set_level("INFO", logger="lma_admin_audit")

    entry = audit.record(
        "mcp_server.install",
        "server-1",
        "a@example.com",
        details={"Version": "1.0", "Transport": ["stdio"], "RequiresAuth": True},
        table="events",
        expiration_days=0.5,
        client=client,
        now=NOW,
    )

    assert entry["Stored"] is True
    (message,) = [r.getMessage() for r in caplog.records]
    logged = json.loads(message.removeprefix("admin action: "))
    assert logged == {
        "AuditId": entry["AuditId"],
        "Action": "mcp_server.install",
        "Actor": "a@example.com",
        "Target": "server-1",
        "At": "2026-12-03T10:15:30.123Z",
        "Details": {"Version": "1.0", "Transport": ["stdio"], "RequiresAuth": True},
    }
    (put,) = client.items
    assert put["TableName"] == "events"
    assert put["ConditionExpression"] == "attribute_not_exists(PK)"
    item = put["Item"]
    assert item["PK"] == {"S": "admaudit#2026-12"}
    assert item["SK"] == {"S": f"2026-12-03T10:15:30.123Z#{entry['AuditId']}"}
    assert item["ExpiresAfter"] == {"N": str(int(NOW.timestamp() + 43200))}
    assert item["Details"] == {
        "M": {
            "Version": {"S": "1.0"},
            "Transport": {"L": [{"S": "stdio"}]},
            "RequiresAuth": {"BOOL": True},
        }
    }


def test_credentials_never_reach_the_log_or_the_entry(caplog) -> None:
    client = Client()
    caplog.set_level("INFO", logger="lma_admin_audit")
    withheld = "value-to-withhold-123"

    audit.record(
        "mcp_server.set_credentials",
        "server-1",
        "a@example.com",
        details={
            "AuthConfig": json.dumps({"authType": "bearer", "token": withheld}),
            "ImportedAuth": withheld,
            "Nested": {"token": withheld},
            "AuthType": "bearer",
        },
        table="events",
        client=client,
        now=NOW,
    )

    assert withheld not in " ".join(r.getMessage() for r in caplog.records)
    assert withheld not in json.dumps(client.items)
    assert client.items[0]["Item"]["Details"] == {"M": {"AuthType": {"S": "bearer"}}}


def test_without_a_table_the_change_is_only_logged(caplog) -> None:
    caplog.set_level("INFO", logger="lma_admin_audit")
    entry = audit.record("skill.delete", "s1", "a@example.com", now=NOW)
    assert entry["Stored"] is False
    assert len(caplog.records) == 1


def test_without_a_retention_the_entry_does_not_expire() -> None:
    client = Client()
    audit.record("skill.delete", "s1", "a@example.com", table="t", client=client, now=NOW)
    assert "ExpiresAfter" not in client.items[0]["Item"]


def test_a_write_that_fails_is_logged_and_never_raised(caplog) -> None:
    class Failing:
        def put_item(self, **_kwargs):
            raise RuntimeError("unreachable")

    caplog.set_level("INFO", logger="lma_admin_audit")
    entry = audit.record("skill.delete", "s1", "a@example.com", table="t", client=Failing())
    assert entry["Stored"] is False
    assert [r.levelname for r in caplog.records] == ["INFO", "WARNING"]


def test_long_values_are_cut_short() -> None:
    client = Client()
    entry = audit.record(
        "skill.update",
        "x" * 1000,
        "a@example.com",
        details={"Files": [f"f{i}" for i in range(500)]},
        table="t",
        client=client,
        now=NOW,
    )
    assert len(entry["Target"]) == audit.MAX_TEXT
    assert len(entry["Details"]["Files"]) == audit.MAX_LIST


@pytest.mark.parametrize(
    "value",
    [
        "https://mcp.example.com/mcp?key=value-to-withhold-0301",
        "http://mcp.example.com/mcp",
        "Remote at HTTPS://mcp.example.com",
    ],
)
def test_a_reference_to_a_value_holding_a_url_is_a_digest(value: str) -> None:
    expected = audit.URL_REFERENCE_PREFIX + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    assert audit.reference(value) == expected
    assert "://" not in audit.reference(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [("io.github.owner/server-name", "io.github.owner/server-name"), (None, ""), (7, "7")],
)
def test_a_reference_to_any_other_value_is_the_value(value: object, expected: str) -> None:
    assert audit.reference(value) == expected
