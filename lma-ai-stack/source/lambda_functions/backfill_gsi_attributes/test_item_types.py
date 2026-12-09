# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Which rows the backfill stamps for TypeDateIndex (no AWS)."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")


def _load():
    spec = importlib.util.spec_from_file_location(
        "backfill_gsi_attributes_index", Path(__file__).resolve().parent / "index.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load()


@pytest.mark.parametrize(
    "pk,sk,expected",
    [
        ("cls#2026-11-26#s#00", "ts#2026-11-26T10:00:00Z#id#x", "call"),
        ("pmc#ana@example.com", "ac#20261126100000-aaaaaaaaaaaa", "advance_consent"),
        ("pmc#ana@example.com", "account-names", None),
        ("c#Weekly", "c#Weekly", None),
        ("acn#ana", "ana silva\tana@example.com", None),
    ],
)
def test_only_meeting_list_rows_and_consents_given_in_advance_are_stamped(pk, sk, expected) -> None:
    assert index.item_type_of(pk, sk) == expected


# ── the row that holds a meeting's file name ────────────────────────────────


def _conditional_failure():
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "exists"}}, "PutItem"
    )


class NameTable:
    """Rows by PK; a put applies its ``attribute_not_exists(PK)`` condition."""

    def __init__(self, rows=None):
        self.rows = dict(rows or {})

    def put_item(self, Item, ConditionExpression):  # noqa: N803
        assert ConditionExpression == "attribute_not_exists(PK)"
        if Item["PK"] in self.rows:
            raise _conditional_failure()
        self.rows[Item["PK"]] = Item


def _stats():
    return {"storageNames": 0, "errors": 0}


def test_an_existing_meeting_is_given_the_row_that_holds_its_file_name() -> None:
    table, stats = NameTable(), _stats()
    record = {
        "PK": "c#Weekly - 2026-12-05",
        "SK": "c#Weekly - 2026-12-05",
        "ExpiresAfter": 1900000000,
    }
    index.record_storage_name(table, record, stats)
    assert table.rows == {
        "sn#Weekly___2026_12_05": {
            "PK": "sn#Weekly___2026_12_05",
            "SK": "sn#Weekly___2026_12_05",
            "CallId": "Weekly - 2026-12-05",
            "ExpiresAfter": 1900000000,
        }
    }
    assert stats == {"storageNames": 1, "errors": 0}


def test_a_file_name_another_meeting_holds_is_left_as_it_is() -> None:
    held = {"PK": "sn#a_b", "SK": "sn#a_b", "CallId": "a b"}
    table, stats = NameTable({"sn#a_b": held}), _stats()
    index.record_storage_name(table, {"PK": "c#a-b", "SK": "c#a-b"}, stats)
    assert table.rows == {"sn#a_b": held}
    assert stats == {"storageNames": 0, "errors": 0}


@pytest.mark.parametrize(
    "item",
    [
        {"PK": "c#m 1", "SK": "kf#0001"},
        {"PK": "cls#2026-11-26#s#00", "SK": "ts#x#id#m 1"},
        {"PK": "trs#m 1", "SK": "trs#m 1"},
    ],
)
def test_only_meeting_records_are_given_a_file_name_row(item) -> None:
    table, stats = NameTable(), _stats()
    index.record_storage_name(table, item, stats)
    assert table.rows == {}


def test_the_file_name_is_the_lambda_functions_rule() -> None:
    assert index.posixify_filename("__Café \U0001f600 - 1__") == "Caf______1"


def test_the_scan_gives_each_meeting_record_its_file_name_row(monkeypatch) -> None:
    class ScanTable(NameTable):
        def scan(self, **kwargs):
            assert "#exp" in kwargs["ProjectionExpression"]
            return {"Items": [{"PK": "c#m 1", "SK": "c#m 1", "ExpiresAfter": 5}]}

        def update_item(self, **kwargs):
            raise AssertionError("a meeting record is not stamped")

    table = ScanTable()

    class Resource:
        def Table(self, name):  # noqa: N802
            return table

    class Context:
        def get_remaining_time_in_millis(self):
            return 600_000

    monkeypatch.setattr(index.boto3, "resource", lambda *_a, **_k: Resource())
    stats = index.lambda_handler({"tableName": "t", "segment": 0, "totalSegments": 1}, Context())
    assert stats["storageNames"] == 1 and stats["complete"] is True
    assert table.rows["sn#m_1"]["CallId"] == "m 1"
