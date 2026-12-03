# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may start, list and cancel a Virtual Participant, on a deployed stack.

The web UI launches a Virtual Participant through AppSync: createVirtualParticipant
writes its row, and startVirtualParticipant (Start now) launches it, built on the
server from the row and the signed-in caller. A scheduled one is launched from its
row by the VPScheduler function at the meeting time. These tests sign in as
throwaway accounts (two Users and an Admin, made and deleted by the module, as in
test_role_access.py) and check:

``test_web_ui_credentials_cannot_start_the_scheduler``
    The identity pool credentials the web UI receives are refused StartExecution
    and StartSyncExecution on the Virtual Participant launcher state machine.
``test_a_scheduled_virtual_participant_records_its_owners_sub``
    A User's scheduled row holds the User's own Cognito sub, whatever the request
    named, so its launch uses the owner's browser profile and Zoom account.
``test_schedules_are_listed_and_cancelled_only_by_their_owner``
    Another User does not see the schedule, and is refused reading, starting,
    ending and deleting it; the owner and an Admin see it; the owner's delete
    removes the row and its EventBridge schedule.
``test_join_again_checks_the_summary_profile_against_the_configuration``
    Join again from a scheduled Virtual Participant refuses a summary profile
    the configuration does not hold, naming the profiles, and accepts one it
    holds; both rows are scheduled a month away and deleted at the end.
``test_the_owner_starts_a_virtual_participant_once``
    Opt-in (``LMA_TEST_VP_START_MEETING``, see below), because it launches a real
    Virtual Participant: another User is refused Start now, the owner's Start
    now launches it (the row leaves INITIALIZING), a second Start now is
    refused, and the Virtual Participant is ended and deleted, and the owner's
    saved browser profile deleted, in a ``finally``.

``LMA_TEST_VP_START_MEETING`` is ``<PLATFORM> <meeting id or join URL>``, for
example ``TEAMS https://teams.microsoft.com/l/meetup-join/...``. A meeting that
has ended will do: the Virtual Participant still launches and reaches the
platform's pre-join page, which is what the test waits for. About three minutes.

    AWS_PROFILE=default python -m pytest integ-tests/test_vp_launch_access.py --stack-name <stack>
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

import pytest
import role_access_probe as probe

pytest.importorskip("pycognito")

START_MEETING_VARIABLE = "LMA_TEST_VP_START_MEETING"

#: The statuses a launched Virtual Participant reports after INITIALIZING.
LAUNCHED_STATUSES = {
    "WAITING_FOR_CAPACITY",
    "BOOTING",
    "JOINING",
    "JOINED",
    "ACTIVE",
    "MANUAL_ACTION_REQUIRED",
    "FAILED",
    "COMPLETED",
    "ENDED",
}

VP_FIELDS = "id status Owner userSub userZoomSub meetingName isScheduled"

CREATE = f"""mutation Create($input: CreateVirtualParticipantInput!) {{
  createVirtualParticipant(input: $input) {{ {VP_FIELDS} }}
}}"""
START = f"""mutation Start($input: StartVirtualParticipantInput!) {{
  startVirtualParticipant(input: $input) {{ {VP_FIELDS} }}
}}"""
GET = f"query Get($id: ID!) {{ getVirtualParticipant(id: $id) {{ {VP_FIELDS} }} }}"
LIST = f"query List {{ listVirtualParticipants {{ {VP_FIELDS} }} }}"
END = """mutation End($input: EndVirtualParticipantInput!) {
  endVirtualParticipant(input: $input) { id status }
}"""
DELETE = """mutation Delete($input: DeleteVirtualParticipantsInput!) {
  deleteVirtualParticipants(input: $input) { Result }
}"""


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def users(deployment: probe.Deployment):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    accounts = (("vp-owner", "User"), ("vp-other", "User"), ("vp-admin", "Admin"))
    made = probe.create_role_users(deployment, stamp, accounts)
    try:
        for user in made:
            probe.sign_in(deployment, user)
        owner, other, admin = made
        yield {"owner": owner, "other": other, "admin": admin}
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _state_machine_arn(client, deployment: probe.Deployment) -> str:
    account = deployment.session.client("sts").get_caller_identity()["Account"]
    partition = "aws-us-gov" if (deployment.session.region_name or "").startswith("us-gov-") else "aws"
    return (
        f"arn:{partition}:states:{deployment.session.region_name}:{account}:stateMachine:"
        f"{client.stack_name}-LMAVirtualParticipantScheduler"
    )


def _vp_table(deployment: probe.Deployment):
    return deployment.session.resource("dynamodb").Table(deployment.ai_resources["VirtualParticipantTable"])


def _data(response: dict, field: str):
    return (response.get("data") or {}).get(field)


def _sub(user: probe.RoleUser) -> str:
    return probe.claims(user.tokens["id"])["sub"]


def _create(deployment, user, **fields) -> dict:
    response = probe.call(deployment, user, CREATE, {"input": fields})
    created = _data(response, "createVirtualParticipant")
    assert created and created.get("id"), response.get("errors")
    return created


def _scheduled_fields(sub: str) -> dict:
    # A month away: the VPScheduler function makes the schedule, which never fires
    # before the test deletes the row.
    meeting_time = int(time.time()) + 30 * 24 * 3600
    return {
        "meetingName": "integ launch access",
        "meetingPlatform": "ZOOM",
        "meetingId": "81234567890",
        "status": "SCHEDULED",
        "isScheduled": True,
        "meetingTime": meeting_time,
        "userSub": sub,
        "userZoomSub": sub,
    }


def _delete_rows(deployment, ids: list[str]) -> None:
    table = _vp_table(deployment)
    for vp_id in ids:
        table.delete_item(Key={"id": vp_id})


def test_web_ui_credentials_cannot_start_the_scheduler(client, deployment, users) -> None:
    from botocore.config import Config  # pylint: disable=import-outside-toplevel

    arn = _state_machine_arn(client, deployment)
    # A GET runs no launch; the input does not matter to a refused call.
    harmless = json.dumps({"apiInfo": {"httpMethod": "GET"}})
    for name in ("owner", "admin"):
        _, session = probe.identity_pool_role(deployment, users[name])
        sfn = session.client("stepfunctions", config=Config(retries={"max_attempts": 1}))
        assert probe.refused(lambda c=sfn: c.start_sync_execution(stateMachineArn=arn, input=harmless)), name
        assert probe.refused(lambda c=sfn: c.start_execution(stateMachineArn=arn, input=harmless)), name


def test_a_scheduled_virtual_participant_records_its_owners_sub(deployment, users) -> None:
    owner = users["owner"]
    created = _create(deployment, owner, **_scheduled_fields(_sub(users["other"])))
    try:
        row = _vp_table(deployment).get_item(Key={"id": created["id"]}, ConsistentRead=True)["Item"]
        assert row["Owner"] == owner.username
        assert row["userSub"] == _sub(owner)
        assert row["userZoomSub"] == _sub(owner)
    finally:
        _delete_rows(deployment, [created["id"]])


def _schedule_exists(deployment, client, name: str) -> bool:
    scheduler = deployment.session.client("scheduler")
    try:
        scheduler.get_schedule(GroupName=f"{client.stack_name}-vp-schedules", Name=name)
        return True
    except scheduler.exceptions.ResourceNotFoundException:
        return False


def _wait(predicate, seconds: float, step: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def test_schedules_are_listed_and_cancelled_only_by_their_owner(client, deployment, users) -> None:
    owner, other, admin = users["owner"], users["other"], users["admin"]
    created = _create(deployment, owner, **_scheduled_fields(_sub(owner)))
    vp_id = created["id"]
    try:
        assert _wait(lambda: _schedule_exists(deployment, client, vp_id), 90), "no schedule was made"

        def listed(user) -> set:
            response = probe.call(deployment, user, LIST, {})
            assert not response.get("errors"), response.get("errors")
            return {vp["id"] for vp in _data(response, "listVirtualParticipants") or [] if vp}

        assert vp_id in listed(owner)
        assert vp_id in listed(admin)
        assert vp_id not in listed(other)
        assert _data(probe.call(deployment, other, GET, {"id": vp_id}), "getVirtualParticipant") is None

        for document, variables, field in (
            (START, {"input": {"id": vp_id}}, "startVirtualParticipant"),
            (END, {"input": {"id": vp_id, "endReason": "integ", "endedBy": "integ"}}, "endVirtualParticipant"),
        ):
            response = probe.call(deployment, other, document, variables)
            assert response.get("errors") and _data(response, field) is None, (field, response)
        response = probe.call(deployment, other, DELETE, {"input": {"ids": [vp_id]}})
        assert "not authorized" in (_data(response, "deleteVirtualParticipants") or {}).get("Result", "")

        row = _vp_table(deployment).get_item(Key={"id": vp_id}, ConsistentRead=True).get("Item")
        assert row and row["status"] == "SCHEDULED" and "launchRequestedAt" not in row
        assert _schedule_exists(deployment, client, vp_id)

        # A scheduled Virtual Participant is launched at its time, not by Start now.
        response = probe.call(deployment, owner, START, {"input": {"id": vp_id}})
        assert response.get("errors") and _data(response, "startVirtualParticipant") is None

        response = probe.call(deployment, owner, DELETE, {"input": {"ids": [vp_id]}})
        assert "Successfully deleted 1" in (_data(response, "deleteVirtualParticipants") or {}).get("Result", "")
        assert _vp_table(deployment).get_item(Key={"id": vp_id}, ConsistentRead=True).get("Item") is None
        assert _wait(lambda: not _schedule_exists(deployment, client, vp_id), 90), "the schedule was left"
    finally:
        _delete_rows(deployment, [vp_id])


JOIN_AGAIN = f"""mutation JoinAgain($input: JoinAgainVirtualParticipantInput!) {{
  joinAgainVirtualParticipant(input: $input) {{ {VP_FIELDS} summaryProfile }}
}}"""
PROFILES = "query Profiles { listSummaryProfiles { Name } }"


def test_join_again_checks_the_summary_profile_against_the_configuration(deployment, users) -> None:
    """Join again refuses a summary profile the configuration does not hold, naming
    the profiles, and accepts one it holds: the Virtual Participant manager reads
    the configuration's summary profiles, as createVirtualParticipant does.

    The source and the new Virtual Participant are both scheduled a month away
    and deleted by the owner at the end, so neither launches.
    """
    owner = users["owner"]
    source = _create(deployment, owner, **_scheduled_fields(_sub(owner)))
    made = [source["id"]]
    try:
        again = {
            "sourceVpId": source["id"],
            "meetingName": "integ join again profile",
            "meetingPlatform": "ZOOM",
            "meetingId": "81234567890",
            "meetingTime": int(time.time()) + 30 * 24 * 3600,
        }
        response = probe.call(
            deployment, owner, JOIN_AGAIN, {"input": {**again, "summaryProfile": "integ-no-such-profile"}}
        )
        assert _data(response, "joinAgainVirtualParticipant") is None, response
        message = " ".join(error.get("message", "") for error in response.get("errors") or [])
        assert "no summary profile 'integ-no-such-profile'" in message, response
        assert "default" in message, "the refusal names the profiles that exist"

        listed = _data(probe.call(deployment, owner, PROFILES, {}), "listSummaryProfiles") or []
        named = [p["Name"] for p in listed if p and p.get("Name") not in (None, "default")]
        if not named:
            pytest.skip("the deployment holds no summary profile besides default")
        response = probe.call(deployment, owner, JOIN_AGAIN, {"input": {**again, "summaryProfile": named[0]}})
        created = _data(response, "joinAgainVirtualParticipant")
        assert created and created.get("id"), response.get("errors")
        made.append(created["id"])
        assert created["summaryProfile"] == named[0]
    finally:
        response = probe.call(deployment, owner, DELETE, {"input": {"ids": made}})
        if f"Successfully deleted {len(made)}" not in (_data(response, "deleteVirtualParticipants") or {}).get(
            "Result", ""
        ):
            _delete_rows(deployment, made)


def _start_meeting() -> tuple[str, str] | None:
    value = os.environ.get(START_MEETING_VARIABLE, "").strip()
    if not value:
        return None
    platform, _, meeting = value.partition(" ")
    return platform.strip().upper(), meeting.strip()


@pytest.mark.external_meeting
@pytest.mark.skipif(
    _start_meeting() is None,
    reason=f"launches a Virtual Participant: set {START_MEETING_VARIABLE} to '<PLATFORM> <meeting id or URL>'",
)
def test_the_owner_starts_a_virtual_participant_once(deployment, users) -> None:
    platform, meeting = _start_meeting() or ("", "")
    owner, other = users["owner"], users["other"]
    created = _create(
        deployment,
        owner,
        meetingName="integ start now",
        meetingPlatform=platform,
        meetingId=meeting,
        status="INITIALIZING",
        enableVideoRecording=False,
    )
    vp_id = created["id"]
    table = _vp_table(deployment)
    try:
        response = probe.call(deployment, other, START, {"input": {"id": vp_id}})
        assert response.get("errors") and _data(response, "startVirtualParticipant") is None
        assert "launchRequestedAt" not in table.get_item(Key={"id": vp_id}, ConsistentRead=True)["Item"]

        response = probe.call(deployment, owner, START, {"input": {"id": vp_id}})
        started = _data(response, "startVirtualParticipant")
        assert started and started["id"] == vp_id, response.get("errors")

        again = probe.call(deployment, owner, START, {"input": {"id": vp_id}})
        assert again.get("errors") and _data(again, "startVirtualParticipant") is None

        def status() -> str:
            return table.get_item(Key={"id": vp_id}, ConsistentRead=True)["Item"].get("status", "")

        assert _wait(lambda: status() in LAUNCHED_STATUSES, 240, step=5), f"still {status()}"
        row = table.get_item(Key={"id": vp_id}, ConsistentRead=True)["Item"]
        assert row["Owner"] == owner.username
        assert row.get("launchRequestedAt")
        # FAILED is a launch only when the Virtual Participant itself reported it
        # (a meeting that has ended, say); the launch state machine's own failure
        # is recorded as "VP launch failed: ...".
        assert not str(row.get("errorMessage") or "").startswith("VP launch failed"), row.get("errorMessage")
    finally:
        probe.call(
            deployment,
            owner,
            END,
            {"input": {"id": vp_id, "endReason": "integration test finished", "endedBy": "integ"}},
        )
        probe.call(deployment, owner, DELETE, {"input": {"ids": [vp_id]}})
        _delete_rows(deployment, [vp_id])
        # The Virtual Participant saves the owner's browser profile as it exits,
        # and the account is deleted after the module, so the profile goes first:
        # once it is there (or after two minutes, for a run that saves none).
        def profile_saved() -> bool:
            status = _data(
                probe.call(deployment, owner, "query S { getMyChromeProfileStatus { present } }", {}),
                "getMyChromeProfileStatus",
            )
            return bool((status or {}).get("present"))

        _wait(profile_saved, 120, step=10)
        probe.call(deployment, owner, "mutation P { deleteMyChromeProfile }", {})
