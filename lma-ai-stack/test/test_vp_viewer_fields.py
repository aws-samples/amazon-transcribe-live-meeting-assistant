# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may write a Virtual Participant's live viewer fields.

vncEndpoint, vncPort and vncReady tell the web UI where the live viewer of a
Virtual Participant is and whether it is ready. The Virtual Participant writes
them through updateVirtualParticipant with IAM credentials; the resolver refuses
them from a signed-in caller, whether Admin or owner, and leaves every other
field of the update to the rules it already had.

The text tests run everywhere. The `evaluated` tests run the request template
through AppSync's EvaluateMappingTemplate API, which touches no resource; they
run only with LMA_EVALUATE_APPSYNC=1 (and AWS credentials), as in
test_vp_video_recording_setting.py:

    LMA_EVALUATE_APPSYNC=1 AWS_PROFILE=default python -m pytest \
        lma-ai-stack/test/test_vp_viewer_fields.py -q
"""

from __future__ import annotations

import json
import os

import pytest
from ai_stack_templates import flattened

GUARD = (
    '$util.error("vncEndpoint, vncPort and vncReady are set by the Virtual Participant",'
    ' "Unauthorized")'
)


@pytest.fixture(scope="module")
def update_template() -> str:
    request = flattened()["Resources"]["UpdateVirtualParticipantResolver"]["Properties"][
        "RequestMappingTemplate"
    ]
    return request["Fn::Sub"] if isinstance(request, dict) else request


def test_viewer_fields_are_refused_before_they_are_written(update_template: str) -> None:
    guard = update_template.index(GUARD)
    for field in ("vncEndpoint", "vncPort", "vncReady"):
        assert update_template.index(f'$expSet.put("#{field}"') > guard, field
    writer = update_template[update_template.rindex("#set( $vpViewerWriter = false )", 0, guard) :]
    assert '$ctx.identity.userArn.contains(":assumed-role/")' in writer[: writer.index(GUARD)]


# ── evaluated by AppSync ────────────────────────────────────────────────────

_when_asked = pytest.mark.skipif(
    os.environ.get("LMA_EVALUATE_APPSYNC") != "1",
    reason="evaluates templates with the AppSync API; set LMA_EVALUATE_APPSYNC=1 to run",
)


def evaluated(test):
    return pytest.mark.real_aws(_when_asked(test))


OWNER = {"username": "owner@example.com", "groups": [], "sub": "sub-1"}
ADMIN = {"username": "admin@example.com", "groups": ["Admin"], "sub": "sub-2"}
BACKEND = {"userArn": "arn:aws:sts::123456789012:assumed-role/VPTaskRole/session"}
VIEWER = {"vncEndpoint": "wss://viewer.example.com/vnc/vp-1", "vncPort": 5901, "vncReady": True}


@pytest.fixture(scope="module")
def appsync():
    import boto3  # imported here so the module collects without boto3 when skipped

    return boto3.client("appsync", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def _evaluate(appsync, template: str, identity: dict, fields: dict) -> dict:
    return appsync.evaluate_mapping_template(
        template=template,
        context=json.dumps(
            {"arguments": {"input": {"id": "vp-1", **fields}}, "identity": identity}
        ),
    )


@evaluated
@pytest.mark.parametrize("field", sorted(VIEWER))
@pytest.mark.parametrize("identity", [OWNER, ADMIN], ids=["owner", "admin"])
def test_user_caller_cannot_set_vnc_endpoint(appsync, update_template, identity, field) -> None:
    response = _evaluate(appsync, update_template, identity, {field: VIEWER[field]})
    assert response.get("error"), f"{field} from a signed-in caller was accepted: {response}"
    assert "set by the Virtual Participant" in response["error"]["message"]


@evaluated
def test_user_caller_still_updates_other_fields(appsync, update_template) -> None:
    response = _evaluate(appsync, update_template, OWNER, {"joinMethod": "browser"})
    assert not response.get("error"), response.get("error")
    update = json.loads(response["evaluationResult"])["update"]
    assert "#joinMethod" in update["expressionNames"]
    assert "#vncEndpoint" not in update["expressionNames"]


@evaluated
def test_backend_caller_sets_viewer_fields(appsync, update_template) -> None:
    response = _evaluate(appsync, update_template, BACKEND, VIEWER)
    assert not response.get("error"), response.get("error")
    values = json.loads(response["evaluationResult"])["update"]["expressionValues"]
    assert values[":vncEndpoint"] == {"S": VIEWER["vncEndpoint"]}
    assert values[":vncPort"]["N"] in (5901, "5901")
    assert values[":vncReady"] == {"BOOL": True}
