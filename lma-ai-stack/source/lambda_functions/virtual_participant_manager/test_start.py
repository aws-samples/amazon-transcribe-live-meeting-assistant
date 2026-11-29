# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Start now (start.py), through the Lambda's handler.

The Virtual Participant table and the launcher state machine are in-memory
fakes, so a launch runs end to end without AWS.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import index  # noqa: E402
import rejoin  # noqa: E402

OWNER = {
    "username": "owner@example.com",
    "sub": "sub-owner",
    "groups": [],
    "claims": {"email": "owner@example.com"},
}
ADMIN = {"username": "admin@example.com", "sub": "sub-admin", "groups": ["Admin"]}
OTHER = {"username": "bob@example.com", "sub": "sub-bob", "groups": []}
STATE_MACHINE = "arn:aws:states:us-east-1:000000000000:stateMachine:LMA-VPScheduler"


def new_vp(**overrides: Any) -> Dict[str, Any]:
    """A row as createVirtualParticipant writes it for the Create button's Start now."""
    row = {
        "id": "vp-1",
        "Owner": "owner@example.com",
        "owner": "owner@example.com",
        "status": "INITIALIZING",
        "meetingPlatform": "ZOOM",
        "meetingId": "123456789",
        "meetingPassword": "pw-1",
        "meetingName": "Weekly sync",
        "enableVideoRecording": False,
        "useStoredZoomAccount": True,
    }
    row.update(overrides)
    return row


class VpTable:
    """The conditions start.claim_launch and join_again.mark_launch_failed write under."""

    def __init__(self, rows: Dict[str, Dict[str, Any]]) -> None:
        self.rows = {key: dict(value) for key, value in rows.items()}
        self.updates: List[Dict[str, Any]] = []

    def get_item(self, Key: Dict[str, str]) -> Dict[str, Any]:
        row = self.rows.get(Key["id"])
        return {"Item": dict(row)} if row else {}

    def update_item(self, **kwargs: Any) -> Dict[str, Any]:
        self.updates.append(kwargs)
        row = self.rows.get(kwargs["Key"]["id"])
        values = kwargs["ExpressionAttributeValues"]
        if "launchRequestedAt" in kwargs["UpdateExpression"]:
            ok = (
                row is not None
                and row.get("status") == values[":initializing"]
                and "launchRequestedAt" not in row
                and "CallId" not in row
                and not row.get("isScheduled")
            )
            if not ok:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "Update")
            row.update(launchRequestedAt=values[":now"], updatedAt=values[":now"])
            return {"Attributes": dict(row)}
        if row is None or row.get("status") != values[":initializing"]:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "Update")
        row.update(status=values[":failed"], errorMessage=values[":reason"])
        return {}


class StateMachine:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.executions: List[Dict[str, Any]] = []

    def start_execution(self, **kwargs: Any) -> Dict[str, Any]:
        if self.fail:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "Start")
        self.executions.append({**kwargs, "input": json.loads(kwargs["input"])})
        return {"executionArn": "arn:exec"}


@pytest.fixture
def world(monkeypatch):
    def build(row: Dict[str, Any] | None = None, launch_fails: bool = False):
        table = VpTable({"vp-1": row if row is not None else new_vp()})
        state_machine = StateMachine(fail=launch_fails)
        monkeypatch.setattr(rejoin, "_clients", {"stepfunctions": state_machine})
        monkeypatch.setenv("VP_STATE_MACHINE_ARN", STATE_MACHINE)
        monkeypatch.setattr(index, "dynamodb", _Resource(table))
        monkeypatch.setattr(index, "ECSTaskManager", lambda: None)
        monkeypatch.setattr(index, "ALBCleanupManager", lambda: None)
        monkeypatch.setattr(index, "MicrovmManager", lambda: None)
        return table, state_machine

    return build


class _Resource:
    def __init__(self, table: VpTable) -> None:
        self._table = table

    def Table(self, _name: str) -> VpTable:  # noqa: N802 - the boto3 name
        return self._table


def start(identity: Dict[str, Any], vp_id: str = "vp-1") -> Dict[str, Any]:
    return index.lambda_handler(
        {
            "operation": "startVirtualParticipant",
            "arguments": {"input": {"id": vp_id}},
            "identity": identity,
        },
        None,
    )


def test_the_owner_starts_their_virtual_participant_with_the_rows_settings(world) -> None:
    table, state_machine = world()

    answer = start(OWNER)

    assert answer["statusCode"] == 200
    assert "meetingPassword" not in answer["body"]
    (execution,) = state_machine.executions
    assert execution["stateMachineArn"] == STATE_MACHINE
    assert execution["input"]["apiInfo"] == {"httpMethod": "POST"}
    data = execution["input"]["data"]
    assert data["virtualParticipantId"] == "vp-1"
    assert data["userName"] == "owner@example.com"
    assert data["userSub"] == "sub-owner"
    assert data["userZoomSub"] == "sub-owner"
    assert data["meetingTime"] == ""
    assert data["enableVideoRecording"] == "false"
    assert data["launchToken"] == "vp-1"
    assert "meetingPassword" not in data
    assert table.rows["vp-1"]["launchRequestedAt"]


def test_the_launch_carries_no_cognito_tokens(world) -> None:
    _, state_machine = world()

    start(OWNER)

    data = state_machine.executions[0]["input"]["data"]
    assert data["accessToken"] == "" and data["idToken"] == "" and data["rereshToken"] == ""


def test_the_launching_user_is_the_rows_owner_not_the_callers_input(world) -> None:
    # Whatever an Admin is, the meeting is the owner's, and an Admin has no
    # claim on the owner's browser profile or stored Zoom account.
    _, state_machine = world()

    assert start(ADMIN)["statusCode"] == 200

    data = state_machine.executions[0]["input"]["data"]
    assert data["userName"] == "owner@example.com"
    assert data["userSub"] == ""
    assert data["userZoomSub"] == ""


def test_another_user_cannot_start_it_and_nothing_is_launched(world) -> None:
    table, state_machine = world()

    answer = start(OTHER)

    assert answer["statusCode"] == 403
    assert state_machine.executions == []
    assert "launchRequestedAt" not in table.rows["vp-1"]


def test_a_refused_caller_is_not_told_whether_the_row_exists(world) -> None:
    world()

    missing = start(OTHER, "vp-missing")
    existing = start(OTHER)

    assert missing["statusCode"] == existing["statusCode"] == 403
    assert missing["body"]["error"].replace("vp-missing", "") == existing["body"]["error"].replace(
        "vp-1", ""
    )


def test_a_virtual_participant_is_started_once(world) -> None:
    _, state_machine = world()

    assert start(OWNER)["statusCode"] == 200
    again = start(OWNER)

    assert again["statusCode"] == 400
    assert len(state_machine.executions) == 1


@pytest.mark.parametrize(
    "row",
    [
        new_vp(status="SCHEDULED", isScheduled=True, meetingTime=1900000000),
        new_vp(isScheduled=True),
        new_vp(status="ENDED", CallId="Weekly sync-2026-11-18"),
        new_vp(CallId="Weekly sync-2026-11-18"),
        new_vp(launchRequestedAt="2026-11-29T00:00:00+00:00"),
    ],
    ids=["scheduled", "scheduled-flag", "ended", "has-meeting", "already-requested"],
)
def test_only_a_new_unscheduled_virtual_participant_is_started(world, row) -> None:
    _, state_machine = world(row)

    answer = start(OWNER)

    assert answer["statusCode"] == 400
    assert state_machine.executions == []


def test_a_launch_that_does_not_start_marks_the_row_failed(world) -> None:
    table, _ = world(launch_fails=True)

    answer = start(OWNER)

    assert answer["statusCode"] == 500
    assert table.rows["vp-1"]["status"] == "FAILED"
