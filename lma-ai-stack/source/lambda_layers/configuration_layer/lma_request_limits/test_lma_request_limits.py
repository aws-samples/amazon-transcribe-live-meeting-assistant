# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The per-caller daily request limit: the count, the refusal and the settings."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lma_config import parameters, schema  # noqa: E402

import lma_request_limits as limits  # noqa: E402

# 2026-12-06 21:30:00 UTC
NOW = datetime(2026, 12, 6, 21, 30, tzinfo=timezone.utc).timestamp()


class FakeTable:
    """update_item as DynamoDB applies the count's conditional update."""

    def __init__(self, error=None):
        self.items = {}
        self.calls = []
        self.error = error

    def update_item(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        key = (kwargs["Key"]["PK"]["S"], kwargs["Key"]["SK"]["S"])
        values = kwargs["ExpressionAttributeValues"]
        count = self.items.get(key, {}).get("RequestCount")
        if "ADD #count :one" in kwargs["UpdateExpression"]:
            if count is not None and count >= int(values[":limit"]["N"]):
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
                )
            self.items[key] = {
                "RequestCount": (count or 0) + 1,
                "ExpiresAfter": int(values[":expires"]["N"]),
            }
        else:
            if not count:
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
                )
            self.items[key]["RequestCount"] = count - 1
        return {}


def reading(user=None, admin=None):
    values = {limits.USER_SETTING: user, limits.ADMIN_SETTING: admin}

    def read(section, setting, default=None):
        assert section == limits.SECTION
        value = values[setting]
        return default if value is None else value

    return read


def test_the_settings_are_in_the_meeting_assist_section_with_their_shipped_defaults():
    shipped = parameters.shipped_setting_defaults()["meeting_assist"]
    assert shipped[limits.USER_SETTING] == limits.DEFAULT_USER_LIMIT == 200
    assert shipped[limits.ADMIN_SETTING] == limits.DEFAULT_ADMIN_LIMIT == 0
    section = schema.section_schema("meeting_assist")
    assert schema.check(section, {limits.USER_SETTING: 0, limits.ADMIN_SETTING: 100000}, ()) == []
    assert schema.check(section, {limits.USER_SETTING: -1}, ())
    assert schema.check(section, {limits.ADMIN_SETTING: 100001}, ())


def test_requests_are_counted_up_to_the_limit_and_then_refused():
    table = FakeTable()
    read = reading(user=2)
    for _ in range(2):
        assert limits.reserve(table, "t", "ann", False, now=NOW, read=read).counted
    with pytest.raises(limits.DailyLimitReached) as refused:
        limits.reserve(table, "t", "ann", False, now=NOW, read=read)
    assert refused.value.limit == 2
    assert refused.value.resets_at == datetime(2026, 12, 7, tzinfo=timezone.utc)
    assert "2 meeting assistant, summary and agenda requests today" in str(refused.value)
    assert "00:00 UTC, in 2 h 30 min" in str(refused.value)
    item = table.items[("usr#ann", "assistant-requests#2026-12-06")]
    assert item == {"RequestCount": 2, "ExpiresAfter": int(NOW) + 2 * 86400}


def test_each_caller_and_each_utc_day_has_a_count_of_its_own():
    table = FakeTable()
    read = reading(user=1)
    limits.reserve(table, "t", "ann", False, now=NOW, read=read)
    assert limits.reserve(table, "t", "bob", False, now=NOW, read=read).counted
    tomorrow = NOW + 3 * 3600
    assert limits.reserve(table, "t", "ann", False, now=tomorrow, read=read).day == "2026-12-07"


def test_an_admin_has_no_limit_by_default_and_their_own_limit_when_set():
    table = FakeTable()
    assert not limits.reserve(table, "t", "root", True, now=NOW, read=reading(user=1)).counted
    assert table.calls == []
    read = reading(user=1, admin=3)
    for _ in range(3):
        limits.reserve(table, "t", "root", True, now=NOW, read=read)
    with pytest.raises(limits.DailyLimitReached):
        limits.reserve(table, "t", "root", True, now=NOW, read=read)


@pytest.mark.parametrize(
    "username, table_name, user_limit",
    [("", "t", 5), (None, "t", 5), ("ann", "", 5), ("ann", "t", 0)],
    ids=["no username", "none", "no table", "no limit"],
)
def test_nothing_is_counted_without_a_caller_a_table_or_a_limit(username, table_name, user_limit):
    table = FakeTable()
    reservation = limits.reserve(
        table, table_name, username, False, now=NOW, read=reading(user_limit)
    )
    assert reservation == limits.NOT_COUNTED
    assert table.calls == []


def test_a_count_that_cannot_be_written_lets_the_request_through():
    error = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")
    table = FakeTable(error=error)
    assert limits.reserve(table, "t", "ann", False, now=NOW, read=reading(5)) == limits.NOT_COUNTED


def test_an_unreadable_configuration_uses_the_shipped_default():
    def broken(*_args, **_kwargs):
        raise RuntimeError("no configuration")

    assert limits.daily_limit(False, read=broken) == 200
    assert limits.daily_limit(True, read=broken) == 0
    assert limits.daily_limit(False, read=lambda *a, **k: "many") == 200
    assert limits.daily_limit(False, read=lambda *a, **k: 10**9) == limits.MAX_LIMIT


def test_a_released_request_is_given_back_once():
    table = FakeTable()
    read = reading(user=1)
    reservation = limits.reserve(table, "t", "ann", False, now=NOW, read=read)
    limits.release(table, "t", reservation)
    assert table.items[("usr#ann", "assistant-requests#2026-12-06")]["RequestCount"] == 0
    limits.release(table, "t", reservation)  # refused by the condition, and not raised
    assert limits.reserve(table, "t", "ann", False, now=NOW, read=read).counted
    limits.release(table, "t", limits.NOT_COUNTED)


def test_the_refusal_names_one_request_and_minutes_alone():
    late = datetime(2026, 12, 6, 23, 59, 30, tzinfo=timezone.utc).timestamp()
    text = limits.refusal_text(1, late)
    assert "1 meeting assistant, summary and agenda request today" in text
    assert text.endswith("in 1 min.")


def test_the_calls_are_valid_dynamodb_requests():
    client = boto3.client("dynamodb", region_name="us-east-1")
    key = {"PK": {"S": "usr#ann"}, "SK": {"S": "assistant-requests#2026-12-06"}}
    with Stubber(client) as stub:
        stub.add_response(
            "update_item",
            {},
            {
                "TableName": "t",
                "Key": key,
                "UpdateExpression": ANY,
                "ConditionExpression": ANY,
                "ExpressionAttributeNames": ANY,
                "ExpressionAttributeValues": ANY,
            },
        )
        stub.add_response(
            "update_item",
            {},
            {
                "TableName": "t",
                "Key": key,
                "UpdateExpression": "ADD #count :minus",
                "ConditionExpression": ANY,
                "ExpressionAttributeNames": ANY,
                "ExpressionAttributeValues": ANY,
            },
        )
        reservation = limits.reserve(client, "t", "ann", False, now=NOW, read=reading(5))
        limits.release(client, "t", reservation)
        stub.assert_no_pending_responses()
