# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""No read of a Virtual Participant returns its meeting password.

The password is stored on the row for the launch paths, which take it from the
row (the VPScheduler Lambda, from the table's stream) or from their own input
(the launcher state machine and the MicroVM launcher). Every GraphQL answer that
carries a VirtualParticipant -- getVirtualParticipant, listVirtualParticipants,
and the create, update and end mutations whose answers are also published to
the onCreate/onUpdate subscriptions -- answers null for meetingPassword, to
every caller.

The answers are built by the dispatcher's Python ports (``lma_api.ops``) and,
for the fields the Virtual Participant manager Lambda answers, by the
``vp_status_body`` response shape; these tests run them offline.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

AI_STACK = Path(__file__).resolve().parents[1]
REPO = AI_STACK.parent
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
LAYER = AI_STACK / "source" / "lambda_layers" / "configuration_layer"
sys.path.insert(0, str(LAYER))

from lma_api import payloads  # noqa: E402
from lma_api.appsync import Context  # noqa: E402
from lma_api.ops import virtual_participants as vp  # noqa: E402

ROUTES = json.loads((LAYER / "lma_api" / "specs" / "api_routes.json").read_text())["fields"]

OWNER = "owner@example.com"
IDENTITIES = {
    "owner": {"username": OWNER, "groups": []},
    "admin": {"username": "admin@example.com", "groups": ["Admin"]},
    "backend": {"userArn": "arn:aws:sts::123456789012:assumed-role/LambdaRole/session"},
}
ROW = {"id": "vp1", "Owner": OWNER, "SharedWith": "", "meetingPassword": "pw", "meetingId": "1"}


def test_the_schema_keeps_the_field_and_marks_it_deprecated() -> None:
    sdl = SCHEMA.read_text(encoding="utf-8")
    start = sdl.index("type VirtualParticipant ")
    block = sdl[start : sdl.index("\n}", start)]
    assert re.search(r"^\tmeetingPassword: String @deprecated\(reason: ", block, re.M)


def test_no_graphql_client_in_the_repository_reads_the_password() -> None:
    """The launch paths read it from the row or their input, never through
    GraphQL; a selection of it would only ever receive null."""
    readers = []
    for directory in ("lma-ai-stack/source", "lib", "lma-virtual-participant-stack/backend/src"):
        for path in (REPO / directory).rglob("*"):
            if path.suffix not in {".py", ".ts", ".js", ".jsx"}:
                continue
            if {"node_modules", "dist", "build"} & set(path.parts) or path.name == "mutations.js":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for query in re.findall(
                r"(?:query|subscription)\s+\w+[^`\"]*?\{[^`]*?(?:`|\"\"\")", text
            ):
                if re.search(r"^\s*meetingPassword\s*$", query, re.M):
                    readers.append(path.relative_to(REPO).as_posix())
    assert not readers, readers


def _row() -> dict:
    return dict(ROW)


@pytest.mark.parametrize("caller", sorted(IDENTITIES))
def test_get_answers_no_password_to_any_caller(caller: str) -> None:
    answer = vp.get_vp_response(Context({"id": "vp1"}, IDENTITIES[caller], result=_row()))
    assert "meetingPassword" not in answer
    assert answer["hasMeetingPassword"] is True


@pytest.mark.parametrize("caller", ["owner", "admin"])
def test_list_answers_no_password_to_any_caller(caller: str) -> None:
    answer = vp.list_vp_response(Context({}, IDENTITIES[caller], result={"items": [_row()]}))
    assert answer and all("meetingPassword" not in item for item in answer)


def test_update_and_create_answers_carry_no_password() -> None:
    for respond in (vp.update_vp_response, vp.create_vp_response):
        answer = respond(Context({"input": {}}, IDENTITIES["owner"], result=_row()))
        assert not (answer or {}).get("meetingPassword"), respond.__name__


@pytest.mark.parametrize(
    "field",
    ["endVirtualParticipant", "rejoinVirtualParticipant", "joinAgainVirtualParticipant"],
)
def test_each_lambda_answered_mutation_drops_the_password(field: str) -> None:
    """The Virtual Participant manager Lambda answers these with the row; the
    response shape the dispatcher applies nulls the password.
    joinAgainVirtualParticipant's row can hold a copied password."""
    route = ROUTES[field]
    assert route["response"] == "vp_status_body"
    answer = payloads.shape(route["response"], {"statusCode": 200, "body": _row()})
    assert answer["meetingPassword"] is None
