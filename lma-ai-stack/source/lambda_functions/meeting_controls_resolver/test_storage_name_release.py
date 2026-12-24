# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting frees the file name its stored files were named with.

The meeting table holds each file name for one meeting (``sn#<file name>``,
with its CallId). A deleted meeting's row is removed; a row that names another
meeting stays. No AWS: the AppSync client and the GraphQL DSL are replaced
before import, and the table is a fake that applies the delete's condition.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

from boto3.dynamodb.conditions import ConditionExpressionBuilder
from botocore.exceptions import ClientError, EndpointConnectionError

HERE = Path(__file__).resolve().parent

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("LMA_API_URL", "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod")
os.environ.setdefault("LCA_CALL_EVENTS_TABLE", "calls")
os.environ.setdefault("S3_BUCKET_NAME", "bucket")
os.environ.setdefault("S3_RECORDINGS_PREFIX", "rec/")
os.environ.setdefault("S3_TRANSCRIPTS_PREFIX", "trs/")

_appsync = types.ModuleType("appsync_utils")
_appsync.AppsyncRequestsGqlClient = lambda **_kwargs: object()
sys.modules.setdefault("appsync_utils", _appsync)
_gql = types.ModuleType("gql")
_gql.gql = lambda text: text
_dsl = types.ModuleType("gql.dsl")
for _name in ("DSLMutation", "DSLQuery", "DSLSchema", "dsl_gql"):
    setattr(_dsl, _name, object)
sys.modules.setdefault("gql", _gql)
sys.modules.setdefault("gql.dsl", _dsl)

_SPEC = importlib.util.spec_from_file_location("meeting_controls_storage_name", HERE / "index.py")
index = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(index)


def _failed(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "DeleteItem")


class NameTable:
    """File-name rows by key; a delete applies its ``CallId = :v`` condition."""

    def __init__(self, rows, error=None):
        self.rows = dict(rows)
        self.error = error

    def delete_item(self, Key, ConditionExpression):  # noqa: N803
        if self.error:
            raise self.error
        built = ConditionExpressionBuilder().build_expression(ConditionExpression)
        assert built.condition_expression == "#n0 = :v0"
        assert built.attribute_name_placeholders == {"#n0": "CallId"}
        wanted = built.attribute_value_placeholders[":v0"]
        row = self.rows.get(Key["PK"])
        if row is None or row != wanted:
            raise _failed("ConditionalCheckFailedException")
        del self.rows[Key["PK"]]


def test_a_deleted_meetings_file_name_is_freed(monkeypatch) -> None:
    table = NameTable({"sn#Weekly___2026_12_05": "Weekly - 2026-12-05"})
    monkeypatch.setattr(index, "ddbTable", table)
    assert index.release_storage_name("Weekly - 2026-12-05") is True
    assert table.rows == {}


def test_a_file_name_held_by_another_meeting_is_kept(monkeypatch) -> None:
    table = NameTable({"sn#Weekly___2026_12_05": "Weekly - 2026-12-05"})
    monkeypatch.setattr(index, "ddbTable", table)
    # Another CallId with the same file name.
    assert index.release_storage_name("Weekly___2026_12_05") is False
    assert table.rows == {"sn#Weekly___2026_12_05": "Weekly - 2026-12-05"}


def test_a_meeting_without_a_file_name_row_is_deleted_as_before(monkeypatch) -> None:
    monkeypatch.setattr(index, "ddbTable", NameTable({}))
    assert index.release_storage_name("m 1") is False


def test_an_error_other_than_the_condition_is_logged_and_the_row_left(monkeypatch, caplog) -> None:
    monkeypatch.setattr(index, "ddbTable", NameTable({}, error=_failed("ThrottlingException")))
    with caplog.at_level("ERROR"):
        assert index.release_storage_name("m 1") is False
    assert "ThrottlingException" in caplog.text


def test_a_connection_error_is_logged_and_the_row_left(monkeypatch, caplog) -> None:
    error = EndpointConnectionError(endpoint_url="https://dynamodb.example.invalid")
    monkeypatch.setattr(index, "ddbTable", NameTable({}, error=error))
    with caplog.at_level("ERROR"):
        assert index.release_storage_name("m 1") is False
    assert "Could not free the file name row" in caplog.text


def test_meeting_deletion_frees_the_file_name_after_the_record_is_deleted() -> None:
    """Asserted on the source: delete_meeting's other steps are stubbed in the
    tests that drive it, so the order is what this one holds."""
    source = (HERE / "index.py").read_text(encoding="utf-8")
    body = source[source.index("def delete_meeting(") : source.index("def delete_listed_row(")]
    release = body.index("release_storage_name(callid)")
    assert body.index("appsync_session.execute(mutation)") < release
    # Before the steps after the record, so their failure leaves the name free.
    assert release < body.index("delete_listed_row(callid")
    assert release < body.index("sweep_meeting_whiteboards_again(callid)")
