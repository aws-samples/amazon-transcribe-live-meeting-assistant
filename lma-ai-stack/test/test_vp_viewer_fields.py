# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may write a Virtual Participant's live viewer fields.

vncEndpoint, vncPort and vncReady tell the web UI where the live viewer of a
Virtual Participant is and whether it is ready. The Virtual Participant writes
them through updateVirtualParticipant with IAM credentials; the resolver refuses
them from a signed-in caller, whether Admin or owner, and leaves every other
field of the update to the rules it already had.

The tests run the dispatcher's port of the resolver's request template
(lma_api.ops.virtual_participants.update_vp_request) offline.
"""

from __future__ import annotations

import json

import pytest
from port_evaluate import evaluate, port

update_vp_request = port("virtual_participants", "update_vp_request")

OWNER = {"username": "owner@example.com", "groups": [], "sub": "sub-1"}
ADMIN = {"username": "admin@example.com", "groups": ["Admin"], "sub": "sub-2"}
BACKEND = {"userArn": "arn:aws:sts::123456789012:assumed-role/VPTaskRole/session"}
VIEWER = {"vncEndpoint": "wss://viewer.example.com/vnc/vp-1", "vncPort": 5901, "vncReady": True}


def _evaluate(identity: dict, fields: dict) -> dict:
    return evaluate(
        update_vp_request,
        {"arguments": {"input": {"id": "vp-1", **fields}}, "identity": identity},
    )


@pytest.mark.parametrize("field", sorted(VIEWER))
@pytest.mark.parametrize("identity", [OWNER, ADMIN], ids=["owner", "admin"])
def test_user_caller_cannot_set_vnc_endpoint(identity, field) -> None:
    response = _evaluate(identity, {field: VIEWER[field]})
    assert response.get("error"), f"{field} from a signed-in caller was accepted: {response}"
    assert "set by the Virtual Participant" in response["error"]["message"]


def test_user_caller_still_updates_other_fields() -> None:
    response = _evaluate(OWNER, {"joinMethod": "browser"})
    assert not response.get("error"), response.get("error")
    update = json.loads(response["evaluationResult"])["update"]
    assert "#joinMethod" in update["expressionNames"]
    assert "#vncEndpoint" not in update["expressionNames"]


def test_backend_caller_sets_viewer_fields() -> None:
    response = _evaluate(BACKEND, VIEWER)
    assert not response.get("error"), response.get("error")
    values = json.loads(response["evaluationResult"])["update"]["expressionValues"]
    assert values[":vncEndpoint"] == {"S": VIEWER["vncEndpoint"]}
    assert values[":vncPort"]["N"] in (5901, "5901")
    assert values[":vncReady"] == {"BOOL": True}
