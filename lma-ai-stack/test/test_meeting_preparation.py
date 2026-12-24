# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Static contract tests for the meeting preparation (no AWS).

A meeting's labels, audience, meeting context and checklist are fields on the
meeting record, written through five browser-reachable mutations answered by
one Lambda, and given to a Virtual Participant at creation through a pipeline
that checks them with the same Lambda. What has to hold is spread across the
schema, the API routes, the stack template, the Virtual Participant and
the browser, so these tests read them all and assert the parts that would fail
silently if they drifted. The rules themselves are tested in the configuration
layer (lma_meeting_preparation/test_rules.py) and the resolver beside it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ai_stack_templates import flattened, function_layers, function_source

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
ROUTES = json.loads(
    (
        AI_STACK / "source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json"
    ).read_text()
)["fields"]
UI_QUERIES = AI_STACK / "source" / "ui" / "src" / "graphql" / "queries"
VP_SRC = AI_STACK.parent / "lma-virtual-participant-stack" / "backend" / "src"

MUTATIONS = (
    "updateCallMeetingContext",
    "updateCallChecklist",
    "updateCallChecklistItem",
    "updateCallLabels",
    "updateCallAudience",
)
CALL_FIELDS = (
    "Labels",
    "Audience",
    "MeetingMetadataUpdatedAt",
    "MeetingContext",
    "MeetingContextUpdatedBy",
    "MeetingContextUpdatedAt",
    "Checklist",
    "ChecklistUpdatedAt",
)


@pytest.fixture(scope="module")
def resources() -> dict:
    """The AI stack's resources, its nested templates' included; see ai_stack_templates."""
    return flattened()["Resources"]


@pytest.fixture(scope="module")
def schema_sdl() -> str:
    return SCHEMA.read_text(encoding="utf-8")


def _block(sdl: str, header: str) -> str:
    start = sdl.index(header)
    return sdl[start : sdl.index("\n}", start)]


# ── the schema ──────────────────────────────────────────────────────────────


def test_the_call_type_has_the_fixed_fields(schema_sdl):
    call = _block(schema_sdl, "type Call implements DynamoDbBase")
    for line in (
        "Labels: [CallLabel]",
        "Audience: String",
        "MeetingContext: String",
        "MeetingContextUpdatedBy: String",
        "MeetingContextUpdatedAt: AWSDateTime",
        "Checklist: [ChecklistItem]",
        "ChecklistUpdatedAt: AWSDateTime",
        "MeetingMetadataUpdatedAt: AWSDateTime",
    ):
        assert f"\t{line}\n" in call + "\n", line


def test_the_item_types_have_the_fixed_fields_and_are_readable_by_backend_roles(schema_sdl):
    expected = {
        "type CallLabel": ["Key: String!", "Value: String!"],
        "type ChecklistEvidence": ["SegmentId: String", "StartTime: Float", "Quote: String"],
        "type ChecklistItem ": [
            "ItemId: String!",
            "Text: String!",
            "Kind: String!",
            "Priority: String",
            "Source: String",
            "Status: String!",
            "StatusSource: String",
            "Evidence: [ChecklistEvidence]",
            "Note: String",
            "UpdatedBy: String",
            "UpdatedAt: AWSDateTime",
        ],
    }
    for header, fields in expected.items():
        block = _block(schema_sdl, header)
        assert "@aws_cognito_user_pools" in block and "@aws_iam" in block, header
        declared = [
            line.strip()
            for line in block.splitlines()[2:]
            if line.strip() and not line.strip().startswith("#")
        ]
        assert declared == fields, header


def test_each_mutation_is_for_signed_in_users_and_backend_roles_and_published(schema_sdl):
    lines = schema_sdl.splitlines()
    for mutation in MUTATIONS:
        line = next(line for line in lines if line.strip().startswith(f"{mutation}("))
        assert line.strip().endswith(
            '): Call @aws_cognito_user_pools(cognito_groups: ["Admin", "User"]) @aws_iam'
        ), mutation
    on_update = next(i for i, line in enumerate(lines) if line.strip().startswith("onUpdateCall("))
    subscribe = next(line for line in lines[on_update:] if "@aws_subscribe" in line)
    for mutation in MUTATIONS:
        assert f'"{mutation}"' in subscribe


def test_a_virtual_participant_takes_the_four_inputs_at_creation_and_in_an_edit(schema_sdl):
    for header in (
        "input CreateVirtualParticipantInput",
        "input UpdateScheduledVirtualParticipantInput",
    ):
        block = _block(schema_sdl, header)
        for line in (
            "labels: [CallLabelInput!]",
            "audience: String",
            "meetingContext: String",
            "checklist: [ChecklistItemInput!]",
        ):
            assert line in block, (header, line)
    create_call = _block(schema_sdl, "input CreateCallInput")
    for field in CALL_FIELDS:
        assert f"\t{field}:" in create_call, field


# ── the stack template ──────────────────────────────────────────────────────


def test_each_mutation_is_answered_by_the_lambda_in_the_subscription_s_form():
    for mutation in MUTATIONS:
        route = ROUTES[mutation]
        assert (route["route"], route["function"], route["response"]) == (
            "lambda",
            "MeetingPreparationResolverFunction",
            "shared_with_published",
        ), mutation


def test_a_virtual_participant_is_checked_before_it_is_stored():
    for field in ("createVirtualParticipant", "updateScheduledVirtualParticipant"):
        assert ROUTES[field]["invokes"] == ["MeetingPreparationResolverFunction"], field


def test_the_lambda_writes_meeting_rows_only(resources):
    role = resources["MeetingPreparationResolverFunctionExecutionRole"]["Properties"]
    statements = role["Policies"][0]["PolicyDocument"]["Statement"]
    dynamo = next(s for s in statements if "dynamodb:UpdateItem" in s["Action"])
    assert dynamo["Action"] == ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    assert dynamo["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["c#*"]
    function = resources["MeetingPreparationResolverFunction"]
    assert function_layers(function) == ["configuration_layer"]
    assert function_source(function).endswith("meeting_preparation_resolver")


# ── the Virtual Participant ─────────────────────────────────────────────────


def test_the_vp_reads_the_four_inputs_with_the_agenda_and_sends_them_in_start():
    status_manager = (VP_SRC / "status-manager.ts").read_text(encoding="utf-8")
    stream = (VP_SRC / "kinesis-stream.ts").read_text(encoding="utf-8")
    getter = status_manager[status_manager.index("STARTUP_FIELDS = `") :]
    getter = getter[: getter.index("`;")]
    for field in (
        "labels { Key Value }",
        "audience",
        "meetingContext",
        "checklist { ItemId Text Kind Priority Source }",
    ):
        assert field in getter
    # A failed read with the preparation falls back to the CallId and session
    # alone, so the preparation never fails a launch.
    session = status_manager[status_manager.index("async getCallSession()") :]
    session = session[: session.index("\n  }\n")]
    assert "query(VirtualParticipantStatusManager.SESSION_FIELDS)" in session
    assert session.index("STARTUP_FIELDS") < session.index("SESSION_FIELDS")
    start = stream[stream.index("async sendStartMeeting()") :]
    start = start[: start.index("await this.sendRecord(record);")]
    assert "...preparationStartFields(this.preparation, details.lmaUser)," in start


# ── the browser ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("query", ["getCall.js", "onUpdateCall.js"])
def test_the_meeting_page_reads_every_field(query):
    text = (UI_QUERIES / query).read_text(encoding="utf-8")
    for field in CALL_FIELDS:
        assert f"\n      {field}" in text, (query, field)


@pytest.mark.parametrize("mutation", MUTATIONS)
def test_each_page_mutation_selects_what_the_subscription_needs(mutation):
    text = (UI_QUERIES / f"{mutation}.js").read_text(encoding="utf-8")
    for field in ("CallId", "Owner", "SharedWith", *CALL_FIELDS):
        assert field in text, (mutation, field)
