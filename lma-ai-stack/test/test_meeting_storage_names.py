# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""One meeting at a time holds the file name its stored files are named with.

A meeting's files in S3 are named from its CallId by posixify_filename, which
two CallIds can share. The meeting table holds each file name for one meeting
in a row `PK = SK = sn#<file name>` with the meeting's CallId:

- createCall records the row for every new meeting and leaves a row that
  names another meeting as it is (it never refuses a meeting for it);
- the WebSocket transcriber claims the row at a START that creates a meeting,
  and may write only that partition and the metering one;
- the backfill records the row for meetings created before;
- a Virtual Participant's CallId is set by the Virtual Participant alone.

The text tests run everywhere. The `evaluated` tests run the request templates
through AppSync's EvaluateMappingTemplate API, which touches no resource; they
run only with LMA_EVALUATE_APPSYNC=1 (and AWS credentials):

    LMA_EVALUATE_APPSYNC=1 AWS_PROFILE=default python -m pytest \
        lma-ai-stack/test/test_meeting_storage_names.py -q
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened

REPO_ROOT = Path(__file__).resolve().parents[2]
TRANSCRIBER = (
    REPO_ROOT / "lma-websocket-transcriber-stack" / "deployment" / "lma-websocket-transcriber.yaml"
)

# The rule every Lambda function names a meeting's files with.
_INVALID = re.compile(r"[^a-zA-Z0-9_.]")


def posixify_filename(name: str) -> str:
    return re.sub(r"_+$", "", re.sub(r"^_+", "", _INVALID.sub("_", name)))


@pytest.fixture(scope="module")
def resources() -> dict:
    return flattened()["Resources"]


def _inline(resources: dict, name: str) -> str:
    request = resources[name]["Properties"]["RequestMappingTemplate"]
    return request["Fn::Sub"] if isinstance(request, dict) else request


@pytest.fixture(scope="module")
def create_call(resources: dict) -> str:
    return _inline(resources, "CreateCallAppSyncResolver")


@pytest.fixture(scope="module")
def update_vp(resources: dict) -> str:
    return _inline(resources, "UpdateVirtualParticipantResolver")


def test_create_call_records_the_file_name_without_refusing_the_meeting(create_call: str) -> None:
    record, listed, name_row = re.split(r'"operation": "(?:PutItem|UpdateItem)"', create_call)[1:4]
    assert '"PK": $util.dynamodb.toDynamoDBJson($storageNamePk)' in name_row
    assert '"SK": $util.dynamodb.toDynamoDBJson($storageNamePk)' in name_row
    # First writer keeps it, and the row never fails the transaction.
    assert "#CallId = if_not_exists(#CallId, :callId)" in name_row
    assert '"condition"' not in name_row
    assert '#set( $storageNamePk = "sn#${!storageName}" )' in create_call


def test_create_call_names_the_file_by_the_lambda_functions_rule(create_call: str) -> None:
    assert (
        '$ctx.args.input.CallId.replaceAll("[^a-zA-Z0-9_.]", "_")'
        '.replaceAll("^_+", "").replaceAll("_+$", "")'
    ) in create_call


def test_a_vp_call_id_is_refused_from_a_signed_in_caller_before_it_is_written(
    update_vp: str,
) -> None:
    guard = update_vp.index(
        '$util.error("A Virtual Participant\'s CallId is set by the Virtual Participant",'
        ' "Unauthorized")'
    )
    assert update_vp.index('$expSet.put("#CallId"') > guard
    assert update_vp.index("#set( $vpViewerWriter = true )") < guard
    assert "!$vpViewerWriter && !$util.isNullOrBlank($ctx.args.input.CallId)" in update_vp


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def test_the_transcriber_writes_only_metering_and_file_name_rows() -> None:
    template = yaml.load(TRANSCRIBER.read_text(encoding="utf-8"), Loader=_Loader)
    text = TRANSCRIBER.read_text(encoding="utf-8")
    assert template is not None
    block = text[text.index("- Action: dynamodb:PutItem") :]
    block = block[: block.index("- !Ref AWS::NoValue")]
    assert re.findall(r'- "([a-z]+#\*)"', block) == ["mtr#*", "sn#*"]


def test_the_backfill_runs_again_for_the_file_name_rows(resources: dict) -> None:
    backfill = next(r for r in resources.values() if r.get("Type") == "Custom::GSIBackfill")
    assert backfill["Properties"]["BackfillVersion"] == "1.3"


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

CALL_IDS = [
    "Stream Audio - 2026-12-05-10:00:00.123",
    "Stream_Audio___2026_12_05_10_00_00.123",
    "__lead and trail__",
    "Café 会議 \U0001f600 - 1",
    "---",
]


@pytest.fixture(scope="module")
def appsync():
    import boto3  # imported here so the module collects without boto3 when skipped

    return boto3.client("appsync", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def _evaluate(appsync, template: str, context: dict) -> dict:
    return appsync.evaluate_mapping_template(template=template, context=json.dumps(context))


@evaluated
@pytest.mark.parametrize("call_id", CALL_IDS)
def test_appsync_names_the_file_as_the_lambda_functions_do(appsync, create_call, call_id) -> None:
    # ${!x} is CloudFormation's escape for a literal ${x}.
    template = create_call.replace("${EventSourcingTable}", "meetings").replace("${!", "${")
    response = _evaluate(
        appsync,
        template,
        {
            "arguments": {
                "input": {
                    "CallId": call_id,
                    "CreatedAt": "2026-12-05T10:00:00.000Z",
                    "ExpiresAfter": 1900000000,
                    "Owner": "owner@example.com",
                }
            },
            "identity": OWNER,
        },
    )
    assert "error" not in response, response.get("error")
    # The template leaves trailing commas, which AppSync reads and json does not.
    evaluated_text = re.sub(r",(\s*[}\]])", r"\1", response["evaluationResult"])
    record, _listed, name_row = json.loads(evaluated_text)["transactItems"]
    assert record["key"]["PK"] == {"S": f"c#{call_id}"}
    expected = f"sn#{posixify_filename(call_id)}"
    assert name_row["key"] == {"PK": {"S": expected}, "SK": {"S": expected}}
    assert name_row["update"]["expressionValues"][":callId"] == {"S": call_id}
    assert int(name_row["update"]["expressionValues"][":expiresAfter"]["N"]) == 1900000000


@evaluated
@pytest.mark.parametrize("identity", [OWNER, ADMIN], ids=["owner", "admin"])
def test_signed_in_caller_cannot_set_a_vp_call_id(appsync, update_vp, identity) -> None:
    response = _evaluate(
        appsync,
        update_vp,
        {"arguments": {"input": {"id": "vp-1", "CallId": "m 1"}}, "identity": identity},
    )
    assert response.get("error"), f"a CallId from a signed-in caller was accepted: {response}"
    assert "set by the Virtual Participant" in response["error"]["message"]


@evaluated
def test_the_virtual_participant_sets_its_call_id(appsync, update_vp) -> None:
    response = _evaluate(
        appsync,
        update_vp,
        {"arguments": {"input": {"id": "vp-1", "CallId": "m 1"}}, "identity": BACKEND},
    )
    assert not response.get("error"), response.get("error")
    values = json.loads(response["evaluationResult"])["update"]["expressionValues"]
    assert values[":CallId"] == {"S": "m 1"}
