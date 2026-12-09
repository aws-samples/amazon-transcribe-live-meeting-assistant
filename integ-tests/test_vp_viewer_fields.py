# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may write a Virtual Participant's live viewer fields, on a deployed stack.

vncEndpoint, vncPort and vncReady tell the web UI where a Virtual Participant's
live viewer is. The Virtual Participant writes them through
updateVirtualParticipant with IAM credentials. lma-ai-stack/test/test_vp_viewer_fields.py
evaluates the resolver's request template; only a deployed stack shows the
resolver AppSync runs, with the identity AppSync supplies for each kind of
caller. No meeting is needed: the Virtual Participant is scheduled a month
ahead, so it never launches, and it is deleted at the end with
deleteVirtualParticipants, which also removes its EventBridge schedule.

The resolver accepts the viewer fields and the CallId only from backend roles
with IAM credentials, which it detects by an assumed-role ARN, as the Virtual
Participant's task role is. The suite's credentials must therefore be role
credentials (an assumed role, as an SSO or instance profile gives); with an IAM
user's long-term keys the backend caller's writes are refused.

``test_user_caller_cannot_set_vnc_endpoint``
    The owner (a throwaway User) and a throwaway Admin are refused each viewer
    field, and the row keeps the value the IAM caller wrote.
``test_owner_still_updates_other_fields``
    The same owner's update of another field (joinMethod) is accepted, so the
    refusal above is about the viewer fields and not about the row.
``test_backend_caller_sets_viewer_fields``
    The suite's IAM credentials, as the Virtual Participant's own, set them.
``test_user_caller_cannot_set_a_vp_call_id``
    The owner and the Admin are refused a CallId for the Virtual Participant,
    which the Virtual Participant sets itself when it starts, and the row keeps
    the CallId it had (none).

    AWS_PROFILE=default python -m pytest integ-tests/test_vp_viewer_fields.py --stack-name <stack>
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest
import role_access_probe as probe

pytest.importorskip("pycognito")

CREATE = """mutation Create($input: CreateVirtualParticipantInput!) {
  createVirtualParticipant(input: $input) { id Owner }
}"""
DELETE = """mutation Delete($input: DeleteVirtualParticipantsInput!) {
  deleteVirtualParticipants(input: $input) { Result }
}"""
UPDATE = """mutation Update($input: UpdateVirtualParticipantInput!) {
  updateVirtualParticipant(input: $input) { id joinMethod vncEndpoint vncPort vncReady }
}"""

#: What the Virtual Participant publishes for an ECS-hosted viewer; the host is
#: never contacted by this test.
PUBLISHED = "wss://viewer-integ.invalid/vnc/{vp_id}"
OTHER = "wss://other-integ.invalid/vnc/{vp_id}"


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def users(deployment: probe.Deployment):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = probe.create_role_users(deployment, stamp, (("vnc-owner", "User"), ("vnc-admin", "Admin")))
    try:
        for user in made:
            probe.sign_in(deployment, user)
        owner, admin = made
        yield {"owner": owner, "admin": admin}
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def vp_id(deployment: probe.Deployment, users):
    response = probe.call(
        deployment,
        users["owner"],
        CREATE,
        {
            "input": {
                "meetingName": "integ viewer fields (never launched)",
                "meetingPlatform": "ZOOM",
                "meetingId": "81234567890",
                "status": "SCHEDULED",
                "isScheduled": True,
                "meetingTime": int(time.time()) + 30 * 24 * 3600,
            }
        },
    )
    created = (response.get("data") or {}).get("createVirtualParticipant")
    assert created and created.get("id"), response.get("errors")
    try:
        yield created["id"]
    finally:
        # deleteVirtualParticipants removes the row and its EventBridge schedule;
        # the row is deleted directly only if that call did not.
        response = probe.call(deployment, users["owner"], DELETE, {"input": {"ids": [created["id"]]}})
        result = ((response.get("data") or {}).get("deleteVirtualParticipants") or {}).get("Result", "")
        if "Successfully deleted 1" not in result:
            table = deployment.session.resource("dynamodb").Table(
                deployment.ai_resources["VirtualParticipantTable"]
            )
            table.delete_item(Key={"id": created["id"]})


def _row(deployment: probe.Deployment, vp_id: str) -> dict:
    table = deployment.session.resource("dynamodb").Table(deployment.ai_resources["VirtualParticipantTable"])
    return table.get_item(Key={"id": vp_id}, ConsistentRead=True)["Item"]


def test_backend_caller_sets_viewer_fields(client, deployment, vp_id) -> None:
    endpoint = PUBLISHED.format(vp_id=vp_id)
    written = client.appsync.graphql(
        UPDATE, {"input": {"id": vp_id, "vncEndpoint": endpoint, "vncPort": 5901, "vncReady": True}}
    )["updateVirtualParticipant"]
    assert written["vncEndpoint"] == endpoint, written
    row = _row(deployment, vp_id)
    assert row["vncEndpoint"] == endpoint
    assert row["vncReady"] is True


@pytest.mark.parametrize("who", ["owner", "admin"])
@pytest.mark.parametrize(
    "field, value", [("vncEndpoint", OTHER), ("vncPort", 1), ("vncReady", False)], ids=["endpoint", "port", "ready"]
)
def test_user_caller_cannot_set_vnc_endpoint(deployment, users, vp_id, who, field, value) -> None:
    before = _row(deployment, vp_id)
    if isinstance(value, str):
        value = value.format(vp_id=vp_id)
    response = probe.call(deployment, users[who], UPDATE, {"input": {"id": vp_id, field: value}})
    assert response.get("errors"), f"{who}'s {field} update was accepted: {response}"
    assert not (response.get("data") or {}).get("updateVirtualParticipant"), response
    after = _row(deployment, vp_id)
    for name in ("vncEndpoint", "vncPort", "vncReady"):
        assert after.get(name) == before.get(name), f"{who}'s refused update changed {name}"


def test_owner_still_updates_other_fields(deployment, users, vp_id) -> None:
    response = probe.call(deployment, users["owner"], UPDATE, {"input": {"id": vp_id, "joinMethod": "browser"}})
    assert not response.get("errors"), response.get("errors")
    assert response["data"]["updateVirtualParticipant"]["joinMethod"] == "browser"


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_user_caller_cannot_set_a_vp_call_id(deployment, users, vp_id, who) -> None:
    """The Virtual Participant makes its meeting's CallId when it starts and
    writes it with IAM credentials; a signed-in caller's CallId is refused."""
    before = _row(deployment, vp_id)
    response = probe.call(
        deployment, users[who], UPDATE, {"input": {"id": vp_id, "CallId": f"integ-vp-callid-{vp_id}"}}
    )
    assert response.get("errors"), f"{who}'s CallId update was accepted: {response}"
    assert not (response.get("data") or {}).get("updateVirtualParticipant"), response
    assert _row(deployment, vp_id).get("CallId") == before.get("CallId")
