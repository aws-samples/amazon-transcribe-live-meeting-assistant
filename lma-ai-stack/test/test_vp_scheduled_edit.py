# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""updateScheduledVirtualParticipant: changing a scheduled Virtual Participant.

The mutation is a pipeline (lma_api.ops.virtual_participants): the row is read
into the stash, and the write checks it and writes on condition that it is
still as read. The VPScheduler Lambda then moves the
launch schedule (tested in lma-virtual-participant-stack/test/test_vp_template.py).

The tests run the dispatcher's ports of the write's request and response
templates offline.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from port_evaluate import evaluate, port

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
WRITE = port("virtual_participants", "update_scheduled_request")
RESPOND = port("virtual_participants", "update_scheduled_response")

OWNER = "owner@example.com"
OWNER_IDENTITY = {"username": OWNER, "groups": []}
ADMIN_IDENTITY = {"username": "admin@example.com", "groups": ["Admin"]}
OTHER_IDENTITY = {"username": "other@example.com", "groups": []}
BACKEND_IDENTITY = {"userArn": "arn:aws:sts::123456789012:assumed-role/LambdaRole/session"}


# ── the input ───────────────────────────────────────────────────────────────


def test_the_input_does_not_offer_the_identity_fields() -> None:
    sdl = SCHEMA.read_text(encoding="utf-8")
    start = sdl.index("input UpdateScheduledVirtualParticipantInput")
    block = sdl[start : sdl.index("\n}", start)]
    for field in ("userSub", "userZoomSub", "owner", "Owner", "status", "isScheduled"):
        assert f"\t{field}:" not in block, field


# ── the write ───────────────────────────────────────────────────────────────


def _row(**overrides) -> dict:
    row = {
        "id": "vp1",
        "Owner": OWNER,
        "status": "SCHEDULED",
        "isScheduled": True,
        "meetingTime": int(time.time()) + 3600,
        "userSub": "sub-owner",
        "meetingPassword": "pw",
    }
    row.update(overrides)
    return row


def _write(fields: dict, identity: dict, row: dict | None) -> dict:
    context = {
        "arguments": {"input": {"id": "vp1", **fields}},
        "identity": identity,
        "stash": {"vpFound": row is not None, **({"vpAsRead": row} if row else {})},
    }
    response = evaluate(WRITE, context)
    if response.get("error"):
        return {"error": response["error"]["message"]}
    return json.loads(response["evaluationResult"])


def _error(result: dict) -> str:
    assert "error" in result, f"expected a refusal, got {result}"
    return result["error"]


def test_the_owner_changes_every_field() -> None:
    new_time = int(time.time()) + 7200
    request = _write(
        {
            "meetingName": "Renamed",
            "meetingPlatform": "TEAMS",
            "meetingId": "42",
            "meetingPassword": "new-pw",
            "meetingTime": new_time,
            "scheduledTimeZone": "Europe/Paris",
            "agenda": "One\nTwo",
            "consentMode": "opt_in",
            "consentRule": "owner_attests",
            "enableVideoRecording": False,
            "useStoredZoomAccount": True,
        },
        OWNER_IDENTITY,
        _row(),
    )
    assert "error" not in request, request
    values = request["update"]["expressionValues"]
    names = request["update"]["expressionNames"]
    assert values[":meetingName"] == {"S": "Renamed"}
    assert str(values[":meetingTime"]["N"]) == str(new_time)
    assert values.get(":scheduledFor", {}).get("S", "").startswith("20"), values[":scheduledFor"]
    assert values[":agendaSource"] == {"S": "scheduled"}
    assert values[":consentRule"] == {"S": "owner_attests"}
    assert values[":enableVideoRecording"] == {"BOOL": False}
    # The owner's Zoom account, from the row.
    assert values[":userZoomSub"] == {"S": "sub-owner"}
    assert names["#meetingPassword"] == "meetingPassword"
    assert "REMOVE" not in request["update"]["expression"]
    # A note that the schedule was not moved is the scheduler's to clear.
    assert "#errorMessage" not in names
    condition = request["condition"]
    assert "#conditionStatus = :conditionScheduled" in condition["expression"]
    assert "#conditionOwner = :conditionCaller" in condition["expression"]
    assert condition["expressionValues"][":conditionCaller"] == {"S": OWNER}


def test_clearing_removes_the_attributes() -> None:
    request = _write(
        {
            "agenda": "",
            "consentMode": "",
            "clearMeetingPassword": True,
            "useStoredZoomAccount": False,
        },
        OWNER_IDENTITY,
        _row(),
    )
    assert "error" not in request, request
    expression = request["update"]["expression"]
    removed = expression.split("REMOVE", 1)[1]
    for name in (
        "#agenda",
        "#agendaSource",
        "#consentMode",
        "#consentRule",
        "#meetingPassword",
        "#userZoomSub",
    ):
        assert name in removed, name


def test_an_empty_password_keeps_the_current_one() -> None:
    request = _write({"meetingPassword": ""}, OWNER_IDENTITY, _row())
    assert "meetingPassword" not in json.dumps(request["update"])


def test_an_admin_is_not_held_to_the_owner_condition() -> None:
    request = _write({"meetingName": "x"}, ADMIN_IDENTITY, _row())
    assert "error" not in request, request
    assert "#conditionOwner" not in request["condition"]["expression"]


def test_a_backend_role_records_an_mcp_agenda() -> None:
    request = _write({"agenda": "A"}, BACKEND_IDENTITY, _row())
    assert request["update"]["expressionValues"][":agendaSource"] == {"S": "mcp"}


def test_another_user_is_refused() -> None:
    assert "is not authorized" in _error(_write({"meetingName": "x"}, OTHER_IDENTITY, _row()))


def test_another_user_is_not_told_that_a_row_is_missing() -> None:
    assert "is not authorized" in _error(_write({"meetingName": "x"}, OTHER_IDENTITY, None))
    assert "was not found" in _error(_write({"meetingName": "x"}, ADMIN_IDENTITY, None))


@pytest.mark.parametrize(
    "row",
    [
        {"status": "INITIALIZING"},
        {"status": "CANCELLED"},
        {"isScheduled": False},
    ],
)
def test_a_virtual_participant_that_is_not_waiting_is_refused(row: dict) -> None:
    assert "is not waiting for a scheduled launch" in _error(
        _write({"meetingName": "x"}, OWNER_IDENTITY, _row(**row))
    )


def test_a_meeting_less_than_five_minutes_away_is_refused() -> None:
    soon = _row(meetingTime=int(time.time()) + 240)
    assert "less than 5 minutes" in _error(_write({"meetingName": "x"}, OWNER_IDENTITY, soon))


def test_a_new_time_less_than_five_minutes_away_is_refused() -> None:
    fields = {"meetingTime": int(time.time()) + 240}
    assert "at least 5 minutes" in _error(_write(fields, OWNER_IDENTITY, _row()))


@pytest.mark.parametrize(
    "fields,message",
    [
        ({"meetingName": ""}, "meetingName cannot be empty"),
        ({"meetingPlatform": "SKYPE"}, "meetingPlatform must be"),
        ({"consentMode": "always"}, "consentMode must be"),
        ({"consentMode": "notify", "consentRule": "owner_attests"}, "only used with"),
        ({"consentRule": "owner_attests"}, "together with consentMode"),
        ({"agenda": "x" * 10001}, "longer than 10000"),
    ],
)
def test_invalid_input_is_refused(fields: dict, message: str) -> None:
    assert message in _error(_write(fields, OWNER_IDENTITY, _row()))


def test_the_zoom_account_needs_the_schedulers_identity() -> None:
    row = _row()
    del row["userSub"]
    assert "without a user identity" in _error(
        _write({"useStoredZoomAccount": True}, OWNER_IDENTITY, row)
    )


def _respond(error: dict | None, identity: dict, row) -> dict:
    context = {
        "arguments": {"input": {"id": "vp1"}},
        "identity": identity,
        "stash": {
            "vpFound": row is not None,
            "vpCallerRestricted": "groups" in identity and "Admin" not in identity["groups"],
            **({"vpAsRead": row} if row else {}),
        },
        "result": row,
        **({"error": error} if error else {}),
    }
    response = evaluate(RESPOND, context)
    if response.get("error"):
        return {"error": response["error"]["message"]}
    return json.loads(response["evaluationResult"])


CONDITION_FAILED = {"type": "DynamoDB:ConditionalCheckFailedException", "message": "failed"}


def test_a_launch_that_wins_the_race_refuses_the_edit() -> None:
    """The row was SCHEDULED when read, and the write's condition failed."""
    answer = _respond(CONDITION_FAILED, OWNER_IDENTITY, _row())
    assert "changed while it was being edited" in _error(answer)


def test_a_refused_write_by_another_user_says_so() -> None:
    answer = _respond(CONDITION_FAILED, OTHER_IDENTITY, _row())
    assert "is not authorized" in _error(answer)


def test_the_answer_says_whether_a_password_is_set_without_it() -> None:
    answer = _respond(None, OWNER_IDENTITY, _row())
    assert answer["hasMeetingPassword"] is True
    assert "meetingPassword" not in answer


# ── who the meeting is shared with once it starts ───────────────────────────


def test_meeting_shared_with_is_stored_comma_separated_and_without_repeats() -> None:
    request = _write(
        {"meetingSharedWith": [" bo@example.com", "cy@example.com", "bo@example.com", ""]},
        OWNER_IDENTITY,
        _row(),
    )
    assert "error" not in request, request
    values = request["update"]["expressionValues"]
    assert values[":meetingSharedWith"] == {"S": "bo@example.com,cy@example.com"}
    # The Virtual Participant itself is not shared.
    assert "#SharedWith" not in request["update"]["expressionNames"]


def test_an_empty_meeting_shared_with_removes_it() -> None:
    request = _write({"meetingSharedWith": []}, OWNER_IDENTITY, _row())
    assert "error" not in request, request
    assert "#meetingSharedWith" in request["update"]["expression"].split("REMOVE", 1)[1]


@pytest.mark.parametrize(
    "recipients,message",
    [
        (["not-an-address"], "is not an email address"),
        (["a@example.com,b@example.com"], "is not an email address"),
        (["[a@example.com]"], "is not an email address"),
        ([f"u{n}@example.com" for n in range(51)], "more than 50"),
    ],
)
def test_a_meeting_shared_with_entry_that_is_not_one_address_is_refused(
    recipients: list, message: str
) -> None:
    result = _write({"meetingSharedWith": recipients}, OWNER_IDENTITY, _row())
    assert message in _error(result)


def test_meeting_shared_with_is_offered_on_both_virtual_participant_inputs() -> None:
    schema = SCHEMA.read_text(encoding="utf-8")
    for type_name in ("CreateVirtualParticipantInput", "UpdateScheduledVirtualParticipantInput"):
        body = schema[schema.index(f"input {type_name} {{") :]
        body = body[: body.index("}")]
        assert "meetingSharedWith: [String!]" in body, type_name
    vp_type = schema[schema.index("type VirtualParticipant ") :]
    assert "meetingSharedWith: String" in vp_type[: vp_type.index("\n}")]
