# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Delete the meetings a test made, the way the product deletes them.

A meeting is several kinds of item in the EventSourcingTable: its record
(``PK = SK = c#<CallId>``), its row in the meetings list (``PK =
cls#<date>#s#<shard>``, ``SK = ts#<CreatedAt>#id#<CallId>``, the row the
``TypeDateIndex`` index and so the meetings list read), its transcript, key
frames, notifications, whiteboards, chat attachments and metering, and files in
the recordings bucket. Removing the record but not the list row leaves an entry
in the meetings list that cannot be opened, so the tests never delete meeting
items themselves. ``delete_meeting`` sends the meeting to the meeting controls
function's ``deleteMeetings``, the same per-meeting delete the meetings list,
the meeting page, the MCP tools and ``lma meetings delete`` use, with the
meeting's actual list row as its ``ListPK``/``ListSK``.

When the meeting's record is already gone there is nothing for that path to
read, so what is left (list rows and the meeting's own partitions, the same
partitions ``delete_meeting`` in meeting_controls_resolver removes) is deleted
by key.

Every CallId given to ``delete_meeting`` or ``track`` is remembered for the
session. conftest.py's ``meeting_list_integrity`` fixture checks at the end of
the run that no list row of those CallIds points at a missing meeting record,
removes any it finds, and fails the run if there were any, or if a delete here
did not complete. Nothing else in the table is read for that check beyond the
list index, and nothing else is changed.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from typing import Any, Iterable

import boto3

#: The index every meeting's list row is on (ItemType "call").
LIST_INDEX = "TypeDateIndex"
LIST_ITEM_TYPE = "call"
#: The meeting controls function, named after the main stack (lma-ai-stack.yaml).
MEETING_CONTROLS_FUNCTION = "{stack}-MeetingControlsLambda-img"
#: Its answer when every meeting it was given was deleted.
DELETED = "Meetings deleted successfully"
#: The partitions meeting_controls_resolver's delete_meeting removes, the record last.
MEETING_PARTITION_PREFIXES = ("trs#", "nt#", "gd#", "mtr#", "atr#", "wb#", "kf#", "att#", "c#")
#: The user name the delete is made as when the meeting record names no owner.
FALLBACK_OWNER = "integ-tests@lma.aws"

_LOCK = threading.Lock()
_TRACKED: set[str] = set()
_FAILURES: list[str] = []
_TARGETS: dict[tuple[str, str | None], "Target"] = {}


class MeetingCleanupError(RuntimeError):
    """A meeting the tests made could not be deleted completely."""


# ── what the run made ──────────────────────────────────────────────────────


def track(call_id: str) -> None:
    """Remember a CallId the run created, for the end-of-run list check."""
    if call_id:
        with _LOCK:
            _TRACKED.add(call_id)


def tracked() -> frozenset[str]:
    with _LOCK:
        return frozenset(_TRACKED)


def failures() -> list[str]:
    with _LOCK:
        return list(_FAILURES)


# ── the stack ──────────────────────────────────────────────────────────────


@dataclass
class Target:
    """The stack's meetings table and meeting controls function, with the clients to reach them."""

    stack_name: str
    table: str
    function: str
    ddb: Any
    lam: Any


def target(stack_name: str, region: str | None = None, session: Any = None) -> Target:
    """The stack's meetings table and meeting controls function, looked up once per stack."""
    key = (stack_name, region)
    with _LOCK:
        cached = _TARGETS.get(key)
    if cached is not None and session is None:
        return cached
    session = session or boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    ai_stack = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId="AISTACK")[
        "StackResourceDetail"
    ]["PhysicalResourceId"]
    table = cfn.describe_stack_resource(StackName=ai_stack, LogicalResourceId="EventSourcingTable")[
        "StackResourceDetail"
    ]["PhysicalResourceId"]
    found = Target(
        stack_name=stack_name,
        table=table,
        function=MEETING_CONTROLS_FUNCTION.format(stack=stack_name),
        ddb=session.client("dynamodb"),
        lam=session.client("lambda"),
    )
    with _LOCK:
        _TARGETS[key] = found
    return found


# ── keys ───────────────────────────────────────────────────────────────────


def list_row_key(call_id: str, created_at: str) -> dict[str, dict[str, str]]:
    """The list row createCall writes beside a meeting created at ``created_at``.

    The same arithmetic as createCall's request template in lma-ai-stack.yaml:
    six shards a day, so the shard is the hour divided by four, and the date and
    hour are read from the CreatedAt string as given.
    """
    shard = int(created_at[11:13]) // 4
    return {
        "PK": {"S": f"cls#{created_at[:10]}#s#{shard:02d}"},
        "SK": {"S": f"ts#{created_at}#id#{call_id}"},
    }


def _key(item: dict[str, Any]) -> dict[str, Any]:
    return {"PK": item["PK"], "SK": item["SK"]}


def _s(item: dict[str, Any] | None, name: str) -> str:
    return str(((item or {}).get(name) or {}).get("S") or "")


def meeting_record(tgt: Target, call_id: str) -> dict[str, Any] | None:
    key = {"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}}
    return tgt.ddb.get_item(TableName=tgt.table, Key=key, ConsistentRead=True).get("Item")


def _exists(tgt: Target, key: dict[str, Any]) -> bool:
    """Whether the table holds an item at ``key``, read consistently."""
    return bool(tgt.ddb.get_item(TableName=tgt.table, Key=key, ConsistentRead=True).get("Item"))


def _list_index_rows(tgt: Target, call_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """The list index's rows (PK, SK, CallId), all of them or those of ``call_ids``."""
    wanted = set(call_ids) if call_ids is not None else None
    kwargs: dict[str, Any] = {
        "TableName": tgt.table,
        "IndexName": LIST_INDEX,
        "KeyConditionExpression": "ItemType = :type",
        "ExpressionAttributeValues": {":type": {"S": LIST_ITEM_TYPE}},
        "ProjectionExpression": "PK, SK, CallId",
    }
    rows: list[dict[str, Any]] = []
    while True:
        page = tgt.ddb.query(**kwargs)
        for item in page.get("Items", []):
            if wanted is None or _s(item, "CallId") in wanted:
                rows.append(item)
        last = page.get("LastEvaluatedKey")
        if not last:
            return rows
        kwargs["ExclusiveStartKey"] = last


def list_rows(tgt: Target, call_id: str, created_at: str | None = None) -> list[dict[str, Any]]:
    """The keys of every list row of ``call_id``.

    Looked up on the list index by its sort key, which the CreatedAt names, for
    the record's CreatedAt and the one the caller wrote. When neither finds a
    row and the record still exists, or no CreatedAt is known at all, the whole
    index is read for the CallId, so a row written under another CreatedAt is
    found too. A meeting whose record is gone and whose row is not where the
    caller's CreatedAt puts it (the usual state after a test deleted it itself)
    is not read for again: the end-of-run check reads the index once for all.
    """
    record = meeting_record(tgt, call_id)
    createds = {c for c in (created_at, _s(record, "CreatedAt")) if c}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for created in createds:
        page = tgt.ddb.query(
            TableName=tgt.table,
            IndexName=LIST_INDEX,
            KeyConditionExpression="ItemType = :type AND SK = :sk",
            ExpressionAttributeValues={
                ":type": {"S": LIST_ITEM_TYPE},
                ":sk": {"S": f"ts#{created}#id#{call_id}"},
            },
            ProjectionExpression="PK, SK, CallId",
        )
        for item in page.get("Items", []):
            found[(_s(item, "PK"), _s(item, "SK"))] = _key(item)
    if not found and (record is not None or not createds):
        for item in _list_index_rows(tgt, [call_id]):
            found[(_s(item, "PK"), _s(item, "SK"))] = _key(item)
    return list(found.values())


# ── deleting ───────────────────────────────────────────────────────────────


def _invoke_delete(tgt: Target, call_id: str, owner: str, list_key: dict[str, Any]) -> None:
    """``deleteMeetings`` for one meeting, made as an Admin named as its owner."""
    event = {
        "identity": {"username": owner, "groups": ["Admin"]},
        "arguments": {
            "input": {
                "Calls": [
                    {
                        "CallId": call_id,
                        "ListPK": list_key["PK"]["S"],
                        "ListSK": list_key["SK"]["S"],
                    }
                ]
            }
        },
        "info": {"fieldName": "deleteMeetings"},
    }
    response = tgt.lam.invoke(
        FunctionName=tgt.function,
        InvocationType="RequestResponse",
        Payload=json.dumps(event).encode("utf-8"),
    )
    body = response["Payload"].read() if response.get("Payload") is not None else b""
    try:
        answer = json.loads(body or b"null")
    except ValueError:
        answer = None
    if response.get("FunctionError"):
        message = answer.get("errorMessage") if isinstance(answer, dict) else body
        raise MeetingCleanupError(f"{tgt.function} could not delete {call_id}: {message}")
    result = answer.get("Result") if isinstance(answer, dict) else None
    if result != DELETED:
        raise MeetingCleanupError(f"{tgt.function} did not delete {call_id}: {result or answer!r}")


def _delete_partitions(tgt: Target, call_id: str) -> None:
    """Every item under the meeting's own partitions, by key, the record last."""
    for prefix in MEETING_PARTITION_PREFIXES:
        kwargs: dict[str, Any] = {
            "TableName": tgt.table,
            "KeyConditionExpression": "PK = :pk",
            "ExpressionAttributeValues": {":pk": {"S": f"{prefix}{call_id}"}},
            "ProjectionExpression": "PK, SK",
        }
        while True:
            page = tgt.ddb.query(**kwargs)
            for item in page.get("Items", []):
                tgt.ddb.delete_item(TableName=tgt.table, Key=_key(item))
            last = page.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last


def _delete(tgt: Target, call_id: str, created_at: str | None) -> None:
    meeting = meeting_record(tgt, call_id)
    rows = list_rows(tgt, call_id, created_at)
    if meeting is not None:
        created = _s(meeting, "CreatedAt") or created_at
        primary = rows[0] if rows else (list_row_key(call_id, created) if created else None)
        if primary is None:
            raise MeetingCleanupError(f"{call_id} has no CreatedAt and no list row to name")
        _invoke_delete(tgt, call_id, _s(meeting, "Owner") or FALLBACK_OWNER, primary)
        rest = rows[1:]
    else:
        # Nothing for the product's delete to read: remove what is left by key.
        _delete_partitions(tgt, call_id)
        rest = rows
    for key in rest:
        tgt.ddb.delete_item(TableName=tgt.table, Key=key)
    # Read back from the table, not the index: the index lags the table, so a row
    # just deleted can still be listed there for a moment.
    left_record = meeting_record(tgt, call_id) is not None
    left_rows = [key for key in rows if _exists(tgt, key)]
    if left_record or left_rows:
        raise MeetingCleanupError(
            f"after deleting {call_id}: record left={left_record}, list rows left={len(left_rows)}"
        )


def delete_meeting(
    stack_name: str,
    call_id: str,
    *,
    region: str | None = None,
    session: Any = None,
    created_at: str | None = None,
    strict: bool = False,
) -> bool:
    """Delete one meeting the test made, every part of it, as the product does.

    ``created_at`` is the CreatedAt the test sent or wrote, used to find the list
    row when the record is already gone. Returns whether the delete completed.
    Unless ``strict``, a failure is recorded for the end-of-run check rather
    than raised, so a cleanup in a ``finally`` never replaces the assertion that
    failed; with ``strict`` it raises MeetingCleanupError.
    """
    if not call_id:
        return True
    track(call_id)
    try:
        _delete(target(stack_name, region, session), call_id, created_at)
    except Exception as error:  # noqa: BLE001 - recorded, and raised when strict
        with _LOCK:
            _FAILURES.append(f"{call_id}: {error}")
        if strict:
            if isinstance(error, MeetingCleanupError):
                raise
            raise MeetingCleanupError(f"could not delete {call_id}: {error}") from error
        print(f"meeting_cleanup: could not delete {call_id}: {error}")
        return False
    return True


def delete_meetings(stack_name: str, call_ids: Iterable[str], **kwargs: Any) -> bool:
    """``delete_meeting`` for each CallId; whether every one completed."""
    results = [delete_meeting(stack_name, call_id, **kwargs) for call_id in call_ids]
    return all(results)


# ── the end-of-run check ───────────────────────────────────────────────────


def orphaned_list_rows(tgt: Target, call_ids: Iterable[str]) -> list[dict[str, Any]]:
    """The list rows of ``call_ids`` whose meeting record does not exist."""
    wanted = set(call_ids)
    if not wanted:
        return []
    rows = _list_index_rows(tgt, wanted)
    records: dict[str, bool] = {}
    orphans = []
    for row in rows:
        call_id = _s(row, "CallId")
        if call_id not in records:
            records[call_id] = meeting_record(tgt, call_id) is not None
        # The index lags the table: a row it lists may already be deleted.
        if not records[call_id] and _exists(tgt, _key(row)):
            orphans.append(row)
    return orphans


def check_run(stack_name: str, region: str | None = None) -> list[str]:
    """The problems the run left in the meetings list, after removing the orphans it made.

    Reads the list index for the CallIds the run tracked, deletes any of their
    list rows whose meeting record is missing (they are this run's own), and
    returns one line per such row and per delete that did not complete.
    """
    problems = [f"incomplete delete: {line}" for line in failures()]
    call_ids = tracked()
    if not call_ids:
        return problems
    tgt = target(stack_name, region)
    for row in orphaned_list_rows(tgt, call_ids):
        problems.append(
            f"list row {_s(row, 'PK')} / {_s(row, 'SK')} of {_s(row, 'CallId')} "
            "points at a meeting record that does not exist (removed now)"
        )
        tgt.ddb.delete_item(TableName=tgt.table, Key=_key(row))
    return problems


def enabled() -> bool:
    """Whether the end-of-run check runs (``LMA_INTEG_LIST_CHECK=0`` turns it off)."""
    return os.environ.get("LMA_INTEG_LIST_CHECK", "1") not in ("0", "false", "")
