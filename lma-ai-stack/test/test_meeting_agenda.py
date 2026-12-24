# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Static contract tests for the meeting agenda (no AWS).

The agenda is one set of fields on the meeting record, written through one
browser-reachable mutation. What has to hold is spread across the schema, the
API's route for it, the stack template and the browser, so these tests read
them and assert the parts that would fail silently if they drifted. The
write's access rule, provenance and conditional write are the dispatcher's
port (lma_api.ops), held to AppSync's recorded behaviour by
test_api_ops_match_appsync.py.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from ai_stack_templates import flattened

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
LAYER = AI_STACK / "source" / "lambda_layers" / "configuration_layer"
ROUTES = json.loads((LAYER / "lma_api" / "specs" / "api_routes.json").read_text())["fields"]
UI_SRC = AI_STACK / "source" / "ui" / "src"
VP_SRC = AI_STACK.parent / "lma-virtual-participant-stack" / "backend" / "src"
CALL_FIELDS = (
    AI_STACK
    / "source"
    / "lambda_layers"
    / "transcript_enrichment_layer"
    / "graphql_helpers"
    / "call_fields.py"
)

AGENDA_FIELDS = ("Agenda", "AgendaSource", "AgendaUpdatedBy", "AgendaUpdatedAt")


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


# ── schema ──────────────────────────────────────────────────────────────────


def test_the_call_type_declares_every_agenda_field(schema_sdl: str) -> None:
    call = _block(schema_sdl, "type Call implements DynamoDbBase")
    for field in AGENDA_FIELDS:
        assert f"\t{field}:" in call, f"Call does not declare {field}"


def test_the_agenda_mutation_is_reachable_by_signed_in_users_and_backend_roles(
    schema_sdl: str,
) -> None:
    line = next(line for line in schema_sdl.splitlines() if "updateCallAgenda(" in line)
    assert "@aws_cognito_user_pools" in line
    assert "@aws_iam" in line
    # Every Admin and User (role-matrix.json); access is then per meeting,
    # decided in the template.
    assert 'cognito_groups: ["Admin", "User"]' in line


def test_an_agenda_write_is_published_to_the_meeting_subscription(schema_sdl: str) -> None:
    lines = schema_sdl.splitlines()
    on_update = next(i for i, line in enumerate(lines) if line.strip().startswith("onUpdateCall("))
    subscribe = next(line for line in lines[on_update:] if "@aws_subscribe" in line)
    assert '"updateCallAgenda"' in subscribe


# ── the API ─────────────────────────────────────────────────────────────────


def test_the_agenda_write_is_served_by_its_port_on_the_meeting_table() -> None:
    route = ROUTES["updateCallAgenda"]
    assert (route["route"], route["op"], route["tables"]) == (
        "ops",
        "updateCallAgenda",
        ["EventSourcingTable"],
    )


def test_the_agenda_length_is_bounded() -> None:
    ports = (LAYER / "lma_api" / "ops" / "segment_writes.py").read_text(encoding="utf-8")
    assert "MAX_AGENDA_CHARS = 10000" in ports
    agenda_js = (UI_SRC / "components" / "common" / "agenda.js").read_text(encoding="utf-8")
    assert "MAX_AGENDA_CHARS = 10000" in agenda_js


# ── browser ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "operation",
    [
        "getCall.js",
        "onUpdateCall.js",
        "updateCallAgenda.js",
        "updateSpeakerIdentities.js",
        "updateCallSummaryText.js",
    ],
)
def test_the_browser_selects_the_agenda_wherever_it_reads_a_whole_meeting(operation: str) -> None:
    body = (UI_SRC / "graphql" / "queries" / operation).read_text(encoding="utf-8")
    for field in AGENDA_FIELDS:
        assert f"      {field}\n" in body, f"{operation} does not select {field}"


def test_the_pipeline_selector_does_not_name_the_agenda() -> None:
    """The shared selector is built against the schema the API is running, so a
    field it names must already be deployed when the layer ships. Leaving the
    agenda out keeps the two independently deployable, as SpeakerIdentities and
    CallSummaryState are; the browser carries the agenda over instead."""
    source = CALL_FIELDS.read_text(encoding="utf-8")
    for field in AGENDA_FIELDS:
        assert f"schema.Call.{field}," not in source


def test_the_browser_carries_the_agenda_over_a_pipeline_update() -> None:
    hook = (UI_SRC / "hooks" / "use-calls-graphql-api.js").read_text(encoding="utf-8")
    assert "...(call.AgendaUpdatedAt" in hook
    for field in AGENDA_FIELDS:
        assert f"{field}: existing?.{field}," in hook


# ── carried in from starting or scheduling a Virtual Participant ───────────


def test_create_call_accepts_the_agenda_fields(schema_sdl: str) -> None:
    """createCall writes its whole input, so declaring the fields is what lets a
    START event create the meeting with its agenda."""
    create = _block(schema_sdl, "input CreateCallInput")
    for field in AGENDA_FIELDS:
        assert f"\t{field}:" in create, f"CreateCallInput does not declare {field}"


def test_the_vp_row_declares_its_agenda(schema_sdl: str) -> None:
    vp = _block(schema_sdl, "type VirtualParticipant ")
    assert "\tagenda: String" in vp
    assert "\tagendaSource: String" in vp
    create_input = _block(schema_sdl, "input CreateVirtualParticipantInput")
    assert "\tagenda: String" in create_input
    # The source is decided by the resolver from the caller, never sent.
    assert "agendaSource" not in create_input


def test_the_vp_reads_its_agenda_from_its_row_and_sends_it_in_start() -> None:
    status_manager = (VP_SRC / "status-manager.ts").read_text(encoding="utf-8")
    stream = (VP_SRC / "kinesis-stream.ts").read_text(encoding="utf-8")
    index = (VP_SRC / "index.ts").read_text(encoding="utf-8")
    # One read of the row at startup, shared with the CallId and session.
    fields = status_manager[status_manager.index("STARTUP_FIELDS = `") :]
    fields = fields[: fields.index("`;")]
    assert "agenda\n            agendaSource" in fields
    session = status_manager[status_manager.index("async getCallSession()") :]
    session = session[: session.index("\n  }\n")]
    assert "STARTUP_FIELDS" in session and "this.meetingInputs = this.meetingInputsFrom(" in session
    start = stream[stream.index("async sendStartMeeting()") :]
    start = start[: start.index("await this.sendRecord(record);")]
    assert "...agendaStartFields(this.agenda, details.lmaUser)," in start
    # Read before the meeting starts, where the CallId is linked.
    assert "const meetingInputs = await statusManager.getMeetingInputs();" in index
    assert "agendaStream.setAgenda(meetingInputs.agenda);" in index


def test_the_scheduling_form_sends_the_agenda() -> None:
    form = (
        UI_SRC / "components" / "virtual-participant-layout" / "VirtualParticipantList.jsx"
    ).read_text(encoding="utf-8")
    assert "if (agendaText) vpInput.agenda = agendaText;" in form
    assert "agenda: data.agenda || prev.agenda," in form


# ── the two MCP endpoints advertise the same arguments ─────────────────────

MCP_INDEX = AI_STACK / "source" / "lambda_functions" / "mcp_analytics" / "index.py"


def _api_key_endpoint_tools() -> dict:
    """MCP_TOOLS from the MCP Lambda: what the API-key endpoint's tools/list returns."""
    tree = ast.parse(MCP_INDEX.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "MCP_TOOLS" for t in node.targets
        ):
            return {tool["name"]: tool for tool in ast.literal_eval(node.value)}
    raise AssertionError("MCP_TOOLS not found")


def _gateway_tools(resources: dict) -> dict:
    """The AgentCore Gateway target's inline tool list: what the OAuth endpoint offers."""
    for resource in resources.values():
        config = (resource.get("Properties") or {}).get("TargetConfiguration") or {}
        payload = ((config.get("Mcp") or {}).get("Lambda") or {}).get("ToolSchema", {})
        if "InlinePayload" in payload:
            return {tool["Name"]: tool for tool in payload["InlinePayload"]}
    raise AssertionError("no gateway target with an inline tool schema")


@pytest.mark.parametrize("tool", ["start_meeting_now", "schedule_meeting"])
def test_both_mcp_endpoints_offer_the_agenda_argument(resources: dict, tool: str) -> None:
    """The OAuth endpoint (an AgentCore Gateway target) declares its own copy of
    each tool's schema in the stack template; a client on it learns only the
    arguments that copy names, so an argument added to one list alone is
    invisible to half the clients."""
    gateway = _gateway_tools(resources)[tool]["InputSchema"]
    api_key = _api_key_endpoint_tools()[tool]["inputSchema"]
    assert gateway["Properties"]["agenda"]["Type"] == "string"
    assert api_key["properties"]["agenda"]["type"] == "string"
    assert "agenda" not in gateway.get("Required", [])
    assert "agenda" not in api_key.get("required", [])
    # The meeting preparation arguments are the API key endpoint's alone
    # (test_mcp_tool_schemas.py GATEWAY_WITHOUT).
    preparation = {
        "labels",
        "audience",
        "context",
        "checklist",
        "shareWith",
        "summaryProfile",
        "guidance",
        "participants",
        "playbook",
    }
    assert set(gateway["Properties"]) == set(api_key["properties"]) - preparation


@pytest.mark.parametrize("tool", ["start_meeting_now", "schedule_meeting"])
def test_both_mcp_endpoints_describe_the_meeting_id_and_passcode_alike(
    resources: dict, tool: str
) -> None:
    """The meeting password is described as the invitation's passcode, not a
    link's pwd value, and the meeting ID as taking a whole Zoom join link, in
    the same words on both endpoints."""
    gateway = _gateway_tools(resources)[tool]["InputSchema"]["Properties"]
    api_key = _api_key_endpoint_tools()[tool]["inputSchema"]["properties"]
    for name in ("meetingId", "meetingPassword"):
        assert " ".join(gateway[name]["Description"].split()) == api_key[name]["description"]
    password = api_key["meetingPassword"]["description"]
    assert "Passcode: 1234 5678" in password and "not the pwd= value of a join link" in password
    assert "full join link" in api_key["meetingId"]["description"]


# ── derivation from the transcript ──────────────────────────────────────────


def test_the_derive_mutation_reaches_the_deriver_with_the_callers_identity(
    schema_sdl: str,
) -> None:
    line = next(line for line in schema_sdl.splitlines() if "deriveCallAgenda(" in line)
    assert "@aws_cognito_user_pools" in line and "@aws_iam" in line
    route = ROUTES["deriveCallAgenda"]
    assert (route["route"], route["function"], route["payload"]) == (
        "lambda",
        "AgendaDeriverFunction",
        "args_identity",
    )


def _deriver_statements(resources: dict) -> list:
    role = resources["AgendaDeriverFunctionExecutionRole"]["Properties"]
    return role["Policies"][0]["PolicyDocument"]["Statement"]


def test_the_deriver_writes_the_record_only_for_its_claim_its_count_and_metering(
    resources: dict,
) -> None:
    """The agenda itself goes through the API's IAM route; the direct writes are each held
    to their own partitions: the claim (c#), the caller's daily request count
    (usr#) and the metering records (mtr#)."""
    leading = {}
    for statement in _deriver_statements(resources):
        actions = (
            statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
        )
        for action in actions:
            if action in ("dynamodb:UpdateItem", "dynamodb:PutItem"):
                leading[action] = statement["Condition"]["ForAllValues:StringLike"][
                    "dynamodb:LeadingKeys"
                ]
    assert leading == {"dynamodb:UpdateItem": ["c#*", "usr#*"], "dynamodb:PutItem": ["mtr#*"]}
    grants = json.loads(
        (Path(__file__).resolve().parent / "fixtures" / "api_iam_grants.json").read_text()
    )
    assert grants["lma-ai-api.yaml:AgendaDeriverApiCallerPolicy"] == {
        "allowed": ["updateCallAgenda"],
        "denied": [],
    }


def test_the_event_processor_queues_the_automatic_pass(resources: dict) -> None:
    function = resources["CallEventProcessorFunction"]["Properties"]
    env = function["Environment"]["Variables"]
    # The function's name, read from its ARN (the processor's environment is
    # near Lambda's 4 KB; test_lambda_environment_size.py).
    assert env["AGENDA_DERIVER_ARN"] == {
        "Fn::Select": [6, {"Fn::Split": [":", {"Fn::GetAtt": "AgendaDeriverFunction.Arn"}]}]
    }
    # No stack parameter backs the setting any more: a reader that cannot read
    # the configuration uses the shipped default instead.
    assert "AGENDA_DERIVATION_AFTER_SECONDS" not in env


def test_derivation_is_metered_under_its_own_context() -> None:
    records = (
        AI_STACK
        / "source"
        / "lambda_layers"
        / "configuration_layer"
        / "lma_metering"
        / "records.py"
    ).read_text(encoding="utf-8")
    assert '    "AgendaDerivation",\n' in records
    labels = (UI_SRC / "components" / "common" / "call-cost.js").read_text(encoding="utf-8")
    assert "AgendaDerivation: 'Agenda derivation'," in labels


def test_the_summary_ships_an_agenda_coverage_section_in_both_copies() -> None:
    copies = [
        AI_STACK / "source" / "lambda_functions" / "configuration_seeder" / "defaults",
        AI_STACK.parent / "lma-llm-template-setup-stack" / "source" / "lambda_functions",
    ]
    prompts = [
        json.loads((d / "LLMPromptSummaryTemplate.json").read_text(encoding="utf-8"))[
            "AGENDA COVERAGE"
        ]
        for d in copies
    ]
    assert prompts[0] == prompts[1]
    assert "{agenda}" in prompts[0]
