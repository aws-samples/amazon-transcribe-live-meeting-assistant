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

The API's side is the dispatcher's ports of the createCall and
updateVirtualParticipant request templates (lma_api.ops), run here offline.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from ai_stack_templates import flattened
from port_evaluate import evaluate, port

CREATE_CALL = port("meeting_writes", "create_call_request")
UPDATE_VP = port("virtual_participants", "update_vp_request")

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


def test_the_transcriber_writes_only_metering_and_file_name_rows() -> None:
    text = TRANSCRIBER.read_text(encoding="utf-8")
    block = text[text.index("- Action: dynamodb:PutItem") :]
    block = block[: block.index("- !Ref AWS::NoValue")]
    assert re.findall(r'- "([a-z]+#\*)"', block) == ["mtr#*", "sn#*"]


def test_the_backfill_runs_again_for_the_file_name_rows(resources: dict) -> None:
    backfill = next(r for r in resources.values() if r.get("Type") == "Custom::GSIBackfill")
    assert backfill["Properties"]["BackfillVersion"] == "1.3"


# ── the API ─────────────────────────────────────────────────────────────────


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


@pytest.mark.parametrize("call_id", CALL_IDS)
def test_the_api_names_the_file_as_the_lambda_functions_do(call_id) -> None:
    response = evaluate(
        CREATE_CALL,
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
        env={"EventSourcingTable": "meetings"},
    )
    assert "error" not in response, response.get("error")
    record, _listed, name_row = json.loads(response["evaluationResult"])["transactItems"]
    assert record["key"]["PK"] == {"S": f"c#{call_id}"}
    expected = f"sn#{posixify_filename(call_id)}"
    assert name_row["key"] == {"PK": {"S": expected}, "SK": {"S": expected}}
    assert name_row["update"]["expressionValues"][":callId"] == {"S": call_id}
    assert int(name_row["update"]["expressionValues"][":expiresAfter"]["N"]) == 1900000000
    # First writer keeps it, and the row never fails the transaction.
    assert "#CallId = if_not_exists(#CallId, :callId)" in name_row["update"]["expression"]
    assert "condition" not in name_row


@pytest.mark.parametrize("identity", [OWNER, ADMIN], ids=["owner", "admin"])
def test_signed_in_caller_cannot_set_a_vp_call_id(identity) -> None:
    response = evaluate(
        UPDATE_VP,
        {"arguments": {"input": {"id": "vp-1", "CallId": "m 1"}}, "identity": identity},
    )
    assert response.get("error"), f"a CallId from a signed-in caller was accepted: {response}"
    assert "set by the Virtual Participant" in response["error"]["message"]


def test_the_virtual_participant_sets_its_call_id() -> None:
    response = evaluate(
        UPDATE_VP,
        {"arguments": {"input": {"id": "vp-1", "CallId": "m 1"}}, "identity": BACKEND},
    )
    assert not response.get("error"), response.get("error")
    values = json.loads(response["evaluationResult"])["update"]["expressionValues"]
    assert values[":CallId"] == {"S": "m 1"}
