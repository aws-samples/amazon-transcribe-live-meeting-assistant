# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the Virtual Participant CloudFormation template.

These are static-analysis tests (no AWS): they parse template.yaml and assert
the invariants that are easy to break and expensive to discover at deploy time —
in particular that the scheduler state-machine definition still renders as valid
JSON for every VPLaunchType, and that adding MICROVM did not disturb the ECS
launch paths.

Run via `make test-vp-template` or pytest directly.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

TEMPLATE = Path(__file__).resolve().parents[1] / "template.yaml"

# The state machine definition is a !Sub of a JSON string plus a substitution
# map. To validate it we render each launch type's substitutions and re-parse.
LAUNCH_TYPES = ["EC2", "FARGATE", "MICROVM"]


class _CfnLoader(yaml.SafeLoader):
    """YAML loader that tolerates CloudFormation short-form intrinsics."""


def _intrinsic(loader: yaml.Loader, tag_suffix: str, node: yaml.Node):  # noqa: ANN202
    name = f"Fn::{tag_suffix}" if tag_suffix != "Ref" else "Ref"
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node)}
    return {name: loader.construct_mapping(node)}


for _tag in (
    "Ref",
    "Sub",
    "GetAtt",
    "If",
    "Equals",
    "And",
    "Or",
    "Not",
    "Join",
    "Select",
    "Split",
    "FindInMap",
    "Base64",
    "Condition",
    "ImportValue",
    "GetAZs",
):
    _CfnLoader.add_constructor(
        f"!{_tag}", lambda loader, node, tag=_tag: _intrinsic(loader, tag, node)
    )
_CfnLoader.add_multi_constructor("!", _intrinsic)


@pytest.fixture(scope="module")
def template() -> dict:
    return yaml.load(TEMPLATE.read_text(), Loader=_CfnLoader)


@pytest.fixture(scope="module")
def raw() -> str:
    return TEMPLATE.read_text()


LAUNCHER_SRC = TEMPLATE.parent / "lambda_functions" / "microvm_launcher" / "index.py"


@pytest.fixture(scope="module")
def launcher() -> str:
    """The MicroVM launcher Lambda's source.

    It is a real deployment package (not inline `Code: ZipFile`) because it
    imports microvm_client.py, and inline code is one file capped at 4 KB.
    """
    return LAUNCHER_SRC.read_text()


# Regions where AWS Lambda MicroVMs are available. Every region LMA publishes to
# must be in this set, because MICROVM is now the default launch type AND
# cloudformation:ValidateTemplate (which publish calls per region) rejects the VP
# template outright where AWS::Lambda::MicrovmImage is unknown -- regardless of
# the parameter value. Verified in ap-southeast-2.
MICROVM_REGIONS = {
    "us-east-1",
    "us-east-2",
    "us-west-2",
    "ap-northeast-1",
    "eu-west-1",
}


def test_microvm_is_an_allowed_launch_type(template: dict) -> None:
    allowed = template["Parameters"]["VPLaunchType"]["AllowedValues"]
    assert set(allowed) == {"EC2", "FARGATE", "MICROVM"}
    # MICROVM is the default: it is faster to start, has no warm-instance cost,
    # and needs no ALB / autoscaling / host patching. Published regions are
    # restricted to those that support it (see test_published_regions_*).
    assert template["Parameters"]["VPLaunchType"]["Default"] == "MICROVM"


def test_launch_type_default_matches_across_all_three_templates() -> None:
    """lma-main, the VP stack and the AI stack must agree on the default.

    lma-main always passes VPLaunchType explicitly, so a mismatch is invisible in
    a normal deploy — but the AI stack's default decides whether the VNC ALB is
    created, so a standalone deploy of it would either pay for an idle load
    balancer or omit one the ECS paths need.
    """
    repo = TEMPLATE.parents[1]
    paths = {
        "lma-main.yaml": repo / "lma-main.yaml",
        "vp-stack": TEMPLATE,
        "ai-stack": repo / "lma-ai-stack" / "deployment" / "lma-ai-stack.yaml",
    }
    defaults = {}
    for label, path in paths.items():
        doc = yaml.load(path.read_text(), Loader=_CfnLoader)
        defaults[label] = doc["Parameters"]["VPLaunchType"]["Default"]
    assert len(set(defaults.values())) == 1, f"VPLaunchType defaults differ: {defaults}"


def test_published_regions_all_support_microvms() -> None:
    """aws-release.sh must not publish to a region without MicroVM support.

    publish calls cloudformation:ValidateTemplate on the VP template in the target
    region, and that call fails with "Unrecognized resource types:
    [AWS::Lambda::MicrovmImage]" where the type is unknown -- so publishing to
    such a region aborts the release, whatever VPLaunchType says.
    """
    release = (TEMPLATE.parents[1] / "aws-release.sh").read_text()
    published = set(re.findall(r"^\./publish\.sh\s+\S+\s+\S+\s+(\S+)", release, re.M))
    assert published, "no publish.sh invocations found in aws-release.sh"
    unsupported = published - MICROVM_REGIONS
    assert not unsupported, (
        f"aws-release.sh publishes to region(s) without Lambda MicroVM support: "
        f"{sorted(unsupported)}. Either remove them or stop defaulting to MICROVM."
    )


def test_cli_template_urls_match_published_regions() -> None:
    """`lma deploy --region X` resolves a public template from this map.

    A region in aws-release.sh but missing here cannot be deployed with the CLI
    without an explicit --template-url; a region here but not published points at
    an S3 object that does not exist.
    """
    repo = TEMPLATE.parents[1]
    release = (repo / "aws-release.sh").read_text()
    published = set(re.findall(r"^\./publish\.sh\s+\S+\s+\S+\s+(\S+)", release, re.M))
    cli = (
        repo / "lib" / "lma_cli_pkg" / "lma_cli" / "commands" / "stack.py"
    ).read_text()
    block = cli[cli.index("TEMPLATE_URLS = {") : cli.index("}", cli.index("TEMPLATE_URLS = {"))]
    mapped = set(re.findall(r'^\s*"([a-z0-9-]+)":', block, re.M))
    assert mapped == published, (
        f"CLI TEMPLATE_URLS regions {sorted(mapped)} do not match published "
        f"regions {sorted(published)}"
    )


def test_readme_launch_buttons_match_published_regions() -> None:
    """A Launch Stack button for an unpublished region 404s on the template URL."""
    repo = TEMPLATE.parents[1]
    release = (repo / "aws-release.sh").read_text()
    published = set(re.findall(r"^\./publish\.sh\s+\S+\s+\S+\s+(\S+)", release, re.M))
    readme = (repo / "README.md").read_text()
    # Only the Quick Deploy table's console links, not arbitrary doc links.
    button_regions = set(
        re.findall(r"https://([a-z0-9-]+)\.console\.aws\.amazon\.com/cloudformation", readme)
    )
    assert button_regions == published, (
        f"README Launch Stack regions {sorted(button_regions)} do not match "
        f"published regions {sorted(published)}"
    )


def test_launch_type_conditions_exist(template: dict) -> None:
    conditions = template["Conditions"]
    for name in (
        "UseEC2LaunchType",
        "UseFargateLaunchType",
        "UseMicrovmLaunchType",
        "UseECSLaunchType",
    ):
        assert name in conditions, f"missing condition {name}"


def test_use_ecs_launch_type_is_ec2_or_fargate(template: dict) -> None:
    # If this ever became "not MICROVM" it would silently include future launch
    # types in the ECS-only resources.
    cond = template["Conditions"]["UseECSLaunchType"]
    assert "Fn::Or" in cond
    branches = json.dumps(cond["Fn::Or"])
    assert "UseEC2LaunchType" in branches
    assert "UseFargateLaunchType" in branches


def test_microvm_resources_are_conditional(template: dict) -> None:
    """Nothing MicroVM-specific may be created for ECS deployments."""
    resources = template["Resources"]
    for name in (
        "VPMicrovmImage",
        "VPMicrovmBuildRole",
        "VPMicrovmLauncherRole",
        "VPMicrovmLauncherFunction",
        "VPScheduleInvokeLauncherRole",
    ):
        assert name in resources, f"{name} missing from template"
        assert resources[name].get("Condition") == "UseMicrovmLaunchType", (
            f"{name} must be gated on UseMicrovmLaunchType"
        )


def test_ecs_service_not_created_under_microvm(template: dict) -> None:
    # ECS::Service only accepts LaunchType EC2|FARGATE, and its sole purpose is
    # the ALB target-group association that MicroVMs do not have.
    svc = template["Resources"]["VirtualParticipantService"]
    assert svc.get("Condition") == "UseECSLaunchType"


def test_ec2_only_resources_still_gated_on_ec2(template: dict) -> None:
    """Adding MICROVM must not widen the EC2-only infrastructure."""
    resources = template["Resources"]
    for name in (
        "VPCapacityProvider",
        "VPClusterCapacityProviderAssociation",
    ):
        assert resources[name].get("Condition") == "UseEC2LaunchType"


def test_microvm_image_hooks_configured_for_snapshot_correctness(
    template: dict,
) -> None:
    props = template["Resources"]["VPMicrovmImage"]["Properties"]
    hooks = props["Hooks"]
    # /ready gates the snapshot: without it Lambda may snapshot a half-booted
    # stack, so every launch would redo part of the boot.
    assert hooks["MicrovmImageHooks"]["Ready"] == "ENABLED"
    # /validate lets Lambda prefetch the snapshot pages actually touched.
    assert hooks["MicrovmImageHooks"]["Validate"] == "ENABLED"
    # /run delivers per-meeting config; without it the VP has no meeting to join.
    assert hooks["MicrovmHooks"]["Run"] == "ENABLED"
    assert hooks["MicrovmHooks"]["Terminate"] == "ENABLED"
    # Hook port must match HOOK_PORT in the container (src/microvm-supervisor.ts).
    assert hooks["Port"] == 9000


def test_microvm_image_requests_chromium_capabilities(template: dict) -> None:
    props = template["Resources"]["VPMicrovmImage"]["Properties"]
    # Chromium's sandbox needs more than the default restricted capability set.
    assert props["AdditionalOsCapabilities"] == ["ALL"]
    # Observed peak ~1650 MB for Chromium + avatar + voice, plus X and audio.
    # An 8 GB baseline was tried for faster browser launch and changed nothing
    # (135s at 4 GB vs 149s at 8 GB), so the extra cost was not justified.
    assert props["Resources"][0]["MinimumMemoryInMiB"] >= 4096


def test_microvm_image_suppresses_only_the_missing_schema_rule(template: dict) -> None:
    # cfn-lint has no schema for AWS::Lambda::MicrovmImage yet, so E3006 must be
    # ignored — but narrowly, at this resource, not globally.
    meta = template["Resources"]["VPMicrovmImage"]["Metadata"]
    assert meta["cfn-lint"]["config"]["ignore_checks"] == ["E3006"]


def _state_machine_definition(template: dict) -> tuple[str, dict]:
    sub = template["Resources"]["LMAVirtualParticipantSchedulerStateMachine"][
        "Properties"
    ]["DefinitionString"]["Fn::Sub"]
    assert isinstance(sub, list) and len(sub) == 2, "expected !Sub [template, vars]"
    return sub[0], sub[1]


def _render_definition(
    template: dict, *, is_microvm: bool, is_ec2: bool = False
) -> dict:
    """Resolve the !Sub substitutions the way CloudFormation would, then parse."""
    body, variables = _state_machine_definition(template)

    dispatch_frag = variables["DispatchStates"]["Fn::If"][1 if is_microvm else 2]
    if isinstance(dispatch_frag, dict):
        dispatch_frag = dispatch_frag["Fn::Sub"]

    rendered = body.replace("${DispatchStates}", dispatch_frag)
    for name in re.findall(r"\$\{([A-Za-z0-9_.]+)\}", rendered):
        if name in ("DispatchStateName", "ScheduledMeetingTarget"):
            continue
        rendered = rendered.replace("${" + name + "}", "PLACEHOLDER")

    dispatch = "RunMicrovm" if is_microvm else "RunTask"
    rendered = rendered.replace("${DispatchStateName}", dispatch)
    rendered = rendered.replace(
        "${ScheduledMeetingTarget}",
        _render_target(variables["ScheduledMeetingTarget"], is_microvm),
    )
    return json.loads(rendered)


def _rendered_states(template: dict, *, is_microvm: bool) -> dict:
    return _render_definition(template, is_microvm=is_microvm)["States"]


@pytest.mark.parametrize("launch_type", LAUNCH_TYPES)
def test_state_machine_renders_valid_json(template: dict, launch_type: str) -> None:
    """The definition must parse as JSON for every launch type.

    This is the test that would have caught an unbalanced or mis-quoted
    substitution fragment — a class of bug that otherwise only shows up as a
    CloudFormation failure ~30 minutes into a deploy.
    """
    is_microvm = launch_type == "MICROVM"
    parsed = _render_definition(
        template, is_microvm=is_microvm, is_ec2=(launch_type == "EC2")
    )
    dispatch = "RunMicrovm" if is_microvm else "RunTask"
    assert "States" in parsed
    assert parsed["States"][dispatch], f"{dispatch} state must exist"
    # MergeZoomSecret is the hand-off point; it must route to this launch type's
    # dispatch state, or the meeting silently never starts.
    assert parsed["States"]["MergeZoomSecret"]["Next"] == dispatch


def _render_target(fragment: object, is_microvm: bool) -> str:
    """Resolve the ScheduledMeetingTarget !If down to its JSON fragment."""
    assert isinstance(fragment, dict) and "Fn::If" in fragment
    _cond, if_true, if_false = fragment["Fn::If"]
    chosen = if_true if is_microvm else if_false
    text = chosen["Fn::Sub"] if isinstance(chosen, dict) else chosen
    return re.sub(r"\$\{[A-Za-z0-9_.:]+\}", "PLACEHOLDER", text)


@pytest.mark.parametrize("launch_type", LAUNCH_TYPES)
def test_only_the_active_launch_types_states_are_emitted(
    template: dict, launch_type: str
) -> None:
    """Step Functions rejects unreachable states.

    An earlier attempt kept BOTH dispatch blocks in one static definition and
    switched only the entry point. CloudFormation accepted it; Step Functions did
    not:
      MISSING_TRANSITION_TARGET: State "RunTask" is not reachable.
    So the states are substituted per launch type, and the other set must be
    absent entirely.
    """
    is_microvm = launch_type == "MICROVM"
    states = _rendered_states(template, is_microvm=is_microvm)

    microvm_states = {"RunMicrovm", "MicrovmLaunched", "MarkMicrovmSoftFailure"}
    ecs_states = {"RunTask", "CheckRunTaskFailures", "MarkRunTaskSoftFailure"}
    present, absent = (
        (microvm_states, ecs_states) if is_microvm else (ecs_states, microvm_states)
    )
    for name in present:
        assert name in states, f"{launch_type} must include {name}"
    for name in absent:
        assert name not in states, (
            f"{launch_type} must NOT include {name} — it would be unreachable"
        )


@pytest.mark.parametrize("launch_type", LAUNCH_TYPES)
def test_no_unreachable_or_dangling_states(template: dict, launch_type: str) -> None:
    """Every state reachable from StartAt, every target existing.

    This is exactly the invariant Step Functions enforces at deploy time, so
    checking it here converts a failed stack update into a local test failure.
    """
    is_microvm = launch_type == "MICROVM"
    definition = _render_definition(
        template, is_microvm=is_microvm, is_ec2=(launch_type == "EC2")
    )
    states = definition["States"]

    targets = {definition["StartAt"]}

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("Next", "Default") and isinstance(value, str):
                    targets.add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(definition)

    unreachable = sorted(s for s in states if s not in targets)
    dangling = sorted(t for t in targets if t not in states)
    assert not unreachable, f"{launch_type}: unreachable states {unreachable}"
    assert not dangling, f"{launch_type}: transitions to missing states {dangling}"


def test_microvm_soft_failures_route_to_the_existing_failure_state(
    template: dict,
) -> None:
    # Soft failures (quota, image not ready) do not throw, so — exactly like
    # CheckRunTaskFailures for ECS — they must be inspected and routed, or the
    # UI would show a VP that silently never starts.
    # Parse the states rather than string-splitting: the Pass state contains a
    # nested "Parameters" object, so splitting on the first "}," stops early.
    states = _rendered_states(template, is_microvm=True)

    choice = states["MicrovmLaunched"]
    assert choice["Type"] == "Choice"
    assert choice["Choices"][0]["BooleanEquals"] is False
    assert choice["Choices"][0]["Next"] == "MarkMicrovmSoftFailure"

    soft = states["MarkMicrovmSoftFailure"]
    assert soft["Next"] == "MarkVPFailed"
    # Reuses the same failure state as the ECS path, so the UI reporting and
    # DynamoDB status update are identical for both launch types.
    assert "MarkVPFailed" in states


# The condition every writer of a VP's status outside the container carries, so
# none of them can overwrite a row whose outcome is already settled. Declared by
# VPTaskReaperFunction (in Python, inline in this template) and used verbatim by
# the state-machine states below; the container's entrypoint.sh carries the same
# expression on its BOOTING write.
TERMINAL_STATUS_GUARD = (
    "attribute_exists(id) AND NOT (#s IN (:failed, :completed, :ended, :cancelled))"
)

# Every state-machine state that writes a status to the VP record, with the
# attribute values its update is expected to need beyond the guard's four.
STATUS_WRITING_STATES = {
    "MarkVPFailed": {":err", ":now"},
    "MarkWaitingForCapacity": {":status", ":now"},
}


@pytest.mark.parametrize("state_name", sorted(STATUS_WRITING_STATES))
def test_status_writing_states_carry_the_terminal_status_guard(
    template: dict, state_name: str
) -> None:
    """A settled VP must keep its outcome.

    Nothing offline can evaluate a DynamoDB condition expression — the Step
    Functions SDK integration passes it through as an opaque string and
    ValidateStateMachineDefinition does not look inside it — so the guard is
    asserted literally, and against the reaper's wording rather than a copy, so
    the three writers cannot drift apart.
    """
    states = _rendered_states(template, is_microvm=False)
    parameters = states[state_name]["Parameters"]
    assert parameters.get("ConditionExpression") == TERMINAL_STATUS_GUARD
    assert parameters["ExpressionAttributeNames"]["#s"] == "status"


def test_the_reaper_uses_the_same_terminal_status_guard(raw: str) -> None:
    """The guard above is the reaper's, not a second opinion about it."""
    # The reaper builds it as an adjacent pair of Python string literals, so the
    # comparison is against the concatenation with the quoting removed.
    reaper_source = raw[raw.index("def _mark_failed("):]
    reaper_source = reaper_source[: reaper_source.index("ExpressionAttributeNames")]
    collapsed = re.sub(r"'\s*\n\s*'", "", reaper_source)
    assert TERMINAL_STATUS_GUARD in collapsed


@pytest.mark.parametrize("state_name", sorted(STATUS_WRITING_STATES))
def test_status_writing_states_declare_no_unused_expression_values(
    template: dict, state_name: str
) -> None:
    """DynamoDB rejects an update that declares a value it never references.

    It rejects it at run time, which for these states is in the middle of a
    launch, so the VP is left showing whatever status it had instead of the one
    the state exists to write.
    """
    states = _rendered_states(template, is_microvm=False)
    parameters = states[state_name]["Parameters"]
    referenced = " ".join(
        (parameters["UpdateExpression"], parameters.get("ConditionExpression", ""))
    )
    declared = set(parameters["ExpressionAttributeValues"])
    unused = {value for value in declared if value not in referenced}
    assert not unused, f"{state_name} declares unreferenced values: {sorted(unused)}"
    # And the other direction: every placeholder used has to be declared.
    used = set(re.findall(r":[A-Za-z][A-Za-z0-9_]*", referenced))
    assert used - declared == set(), f"{state_name} uses undeclared values"
    expected = STATUS_WRITING_STATES[state_name] | {
        ":failed",
        ":completed",
        ":ended",
        ":cancelled",
    }
    assert declared == expected


def test_booting_status_write_carries_the_terminal_status_guard() -> None:
    """The container's own first status write is guarded the same way.

    entrypoint.sh writes BOOTING before Node starts, through backend/src/vp-record.ts,
    and ignores every failure, so a refused condition there is simply a no-op,
    which is the intent for a VP that was cancelled while its task was still
    being placed.
    """
    entrypoint = (TEMPLATE.parent / "backend" / "entrypoint.sh").read_text()
    booting = entrypoint[entrypoint.index("push_booting_status() {") :]
    booting = booting[: booting.index("\n}")]
    assert "node /srv/dist/vp-record.js booting" in booting
    helper = (TEMPLATE.parent / "backend" / "src" / "vp-record.ts").read_text()
    assert f"'{TERMINAL_STATUS_GUARD}'" in helper
    for value, status in (
        (":failed", "FAILED"),
        (":completed", "COMPLETED"),
        (":ended", "ENDED"),
        (":cancelled", "CANCELLED"),
    ):
        assert f"'{value}': {{ S: '{status}' }}" in helper, f"{value} is used but never declared"


def test_scheduled_ecs_target_is_unchanged(template: dict) -> None:
    """The ECS scheduled-meeting target must be preserved exactly.

    Scheduled meetings are a separate dispatch path from "start now"; a
    regression here would only surface when a booked meeting failed to start.
    """
    _body, variables = _state_machine_definition(template)
    ecs_target = _render_target(variables["ScheduledMeetingTarget"], is_microvm=False)
    parsed = json.loads("{" + ecs_target + "}")["Target"]

    assert parsed["EcsParameters"]["TaskCount"] == 1
    assert (
        parsed["EcsParameters"]["NetworkConfiguration"]["AwsvpcConfiguration"][
            "AssignPublicIp"
        ]
        == "DISABLED"
    )
    env = parsed["Input"]["containerOverrides"][0]["environment"]
    # Note the mixed key casing: the LMA_USER entry uses Name/Value while the
    # others use name/value. The meeting password is not among them: the VP
    # reads it from its record at startup.
    assert env[0] == {"name": "MEETING_PLATFORM", "value.$": "$.data.meetingPlatform"}
    assert env[1] == {"name": "MEETING_ID", "value.$": "$.data.meetingID"}
    assert env[2] == {"name": "MEETING_NAME", "value.$": "$.data.meetingName"}
    assert env[3] == {"Name": "LMA_USER", "Value.$": "$.data.userName"}
    assert len(env) == 4


def test_scheduled_microvm_target_invokes_the_launcher(template: dict) -> None:
    # EventBridge Scheduler has a native ECS runTask target but none for
    # lambda-microvms, so scheduled MICROVM meetings must go via the Lambda.
    _body, variables = _state_machine_definition(template)
    target = _render_target(variables["ScheduledMeetingTarget"], is_microvm=True)
    parsed = json.loads("{" + target + "}")["Target"]
    assert "EcsParameters" not in parsed
    data = parsed["Input"]["data"]
    for key in ("meetingPlatform", "meetingId", "meetingName", "virtualParticipantId"):
        assert f"{key}.$" in data, f"scheduled MICROVM target must pass {key}"


@pytest.mark.parametrize("is_microvm", [True, False])
def test_a_schedule_stores_no_cognito_token(template: dict, is_microvm: bool) -> None:
    # A schedule's target input is kept by EventBridge Scheduler until it fires;
    # the launch needs no user token, so none is kept there.
    _body, variables = _state_machine_definition(template)
    target = _render_target(variables["ScheduledMeetingTarget"], is_microvm=is_microvm)
    for name in ("accessToken", "idToken", "rereshToken", "refreshToken", "USER_ACCESS_TOKEN", "USER_ID_TOKEN"):
        assert name not in target, f"the scheduled target carries {name}"


def test_launcher_field_map_matches_container_per_meeting_keys(launcher: str) -> None:
    """The launcher's FIELD_MAP must cover the container's PER_MEETING_KEYS.

    These are two separate files (inline Python here, TypeScript in the
    container). A value present in one but not the other is silently dropped,
    so keep them in step.
    """
    ts = (TEMPLATE.parent / "backend" / "src" / "launch-mode.ts").read_text()
    # Parse ONLY the PER_MEETING_KEYS array — the file also contains
    # BLOCKED_ENV_KEYS, which the same loose pattern would otherwise pick up.
    ts_block = ts.split("PER_MEETING_KEYS = [", 1)[1].split("]", 1)[0]
    ts_keys = set(re.findall(r"'([A-Z_]+)'", ts_block))
    py_block = launcher.split("FIELD_MAP = {", 1)[1].split("}", 1)[0]
    py_keys = set(re.findall(r'"([A-Z_]+)":', py_block))

    assert ts_keys, "could not parse PER_MEETING_KEYS from launch-mode.ts"
    assert py_keys == ts_keys, (
        "launcher FIELD_MAP and container PER_MEETING_KEYS disagree: "
        f"only in template={sorted(py_keys - ts_keys)}, "
        f"only in container={sorted(ts_keys - py_keys)}"
    )


def test_launcher_payload_limit_matches_container(launcher: str) -> None:
    # Both sides must refuse the same size, or one truncates auth tokens.
    ts = (TEMPLATE.parent / "backend" / "src" / "launch-mode.ts").read_text()
    ts_limit = int(re.search(r"RUN_HOOK_PAYLOAD_MAX_BYTES = (\d+)", ts).group(1))
    py_limit = int(re.search(r"RUN_HOOK_PAYLOAD_MAX_BYTES = (\d+)", launcher).group(1))
    # 4096, not the 16384 the developer guide states: the service model says
    # {"max": 4096} and a live launch failed at that boundary. Both sides must
    # agree, or one silently builds a payload the service rejects.
    assert ts_limit == py_limit == 4096


def test_launcher_disables_auto_suspend(launcher: str) -> None:
    """A suspended VP stops capturing audio and would miss meeting content."""
    block = launcher.split("idlePolicy={", 1)[1].split("}", 1)[0]
    assert '"autoResumeEnabled": False' in block
    assert "MAX_DURATION_SECONDS" in launcher
    # MicroVMs cap at 8 hours (28800s); the launcher must not request more.
    assert re.search(r"MAX_DURATION_SECONDS = 28800", launcher)


def test_microvm_reuses_the_ecs_task_role(template: dict) -> None:
    """The MicroVM execution role IS TaskRole, deliberately.

    A separate hand-written role drifted from TaskRole and the VP failed at run
    time on missing appsync:EventConnect, the VP profiles bucket (S3 403 on
    profile restore), Bedrock, Secrets Manager and more. Sharing the role means
    the MicroVM path inherits every permission the VP application needs, and
    there is only one place to update.
    """
    assert "VPMicrovmExecutionRole" not in template["Resources"], (
        "the separate MicroVM execution role should be gone; TaskRole is shared"
    )
    trust = template["Resources"]["TaskRole"]["Properties"]["AssumeRolePolicyDocument"]
    services = trust["Statement"][0]["Principal"]["Service"]
    # Compare as a SET, not with `in`. `services` is a YAML-parsed list of service
    # principals, so `"x" in services` is exact list membership -- but CodeQL reads
    # it as substring-sanitization of a URL (py/incomplete-url-substring-sanitization,
    # 2 high alerts). Set equality is both stricter and unambiguous.
    assert isinstance(services, list), "Principal.Service must be a list of principals"
    assert set(services) == {"ecs-tasks.amazonaws.com", "lambda.amazonaws.com"}, (
        "TaskRole must be assumable by ECS tasks AND by Lambda (for MicroVMs)"
    )


def test_launcher_can_pass_only_the_task_role(template: dict) -> None:
    """iam:PassRole must be scoped by Resource, and carry NO PassedToService.

    RunMicrovm does not populate the iam:PassedToService context key, so a
    condition on it evaluates to a deny — verified with
    `aws iam simulate-principal-policy` (implicitDeny when the key is absent)
    after a live launch failed with "no identity-based policy allows the
    iam:PassRole action". Least privilege comes from naming the single role.
    """
    role = template["Resources"]["VPMicrovmLauncherRole"]
    statements = role["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    pass_role = [s for s in statements if s.get("Action") == "iam:PassRole"]
    assert len(pass_role) == 1, "expected exactly one iam:PassRole statement"
    # Must target exactly the role the MicroVM runs as, never "*".
    resource = json.dumps(pass_role[0]["Resource"])
    assert "TaskRole" in resource
    assert pass_role[0]["Resource"] != "*"
    assert "Condition" not in pass_role[0], (
        "a PassedToService condition here denies the call; see the docstring"
    )


def test_microvm_image_uses_the_root_dockerfile_artifact(template: dict) -> None:
    """CreateMicrovmImage needs the Dockerfile at the ZIP ROOT.

    The main VP source zip is rooted at the stack directory, so its Dockerfile
    lands at `backend/Dockerfile`, and codeArtifact accepts only a bare URI —
    there is no way to point it at a subdirectory. The publish step therefore
    produces a second artifact rooted at backend/, and the image must reference
    THAT one.
    """
    props = template["Resources"]["VPMicrovmImage"]["Properties"]
    uri = json.dumps(props["CodeArtifact"]["Uri"])
    assert "MicrovmSourceCodeLocation" in uri
    assert "SourceCodeLocation}" not in uri.replace("MicrovmSourceCodeLocation}", "")


def test_microvm_source_location_parameter_exists(template: dict) -> None:
    param = template["Parameters"]["MicrovmSourceCodeLocation"]
    # Defaults to empty so ECS deployments need not supply it.
    assert param.get("Default") == ""


def test_build_role_reads_the_microvm_artifact(template: dict) -> None:
    role = template["Resources"]["VPMicrovmBuildRole"]
    text = json.dumps(role)
    assert "MicrovmSourceCodeLocation" in text


def test_the_image_is_copied_only_for_the_ecs_launch_types(template: dict) -> None:
    """Under MICROVM Lambda builds the MicroVM image, so nothing is copied; the
    ECS launch types run the image the publish built, which ImageBootstrap copies
    into ImageRepo. No CodeBuild project builds anything while the stack deploys."""
    resources = template["Resources"]
    assert not [n for n, r in resources.items() if r["Type"] == "AWS::CodeBuild::Project"]
    for name in ("ImageBootstrap", "ImageBootstrapFunction", "ImageBootstrapPolicy", "ImageBootstrapRole"):
        assert resources[name]["Condition"] == "UseECSLaunchType", name


def test_the_task_definition_pins_the_completed_image_by_digest(template: dict) -> None:
    """The ECS launch types run the image ImageBootstrap completed with the
    deploy-time components, by the digest it answers; the MICROVM branch, never
    run, still names the published image."""
    (container,) = template["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"]
    condition, ecs, microvm = container["Image"]["Fn::If"]
    assert condition == "UseECSLaunchType"
    assert ecs == {"Fn::Sub": "${ImageBootstrap.RepositoryUri}@${ImageBootstrap.ImageDigest}"}
    assert "@<IMAGE_DIGEST:virtual-participant>" in json.dumps(microvm)
    assert ":latest" not in json.dumps(container["Image"])


def test_microvm_image_sets_launch_type_env(template: dict) -> None:
    """The container dispatches to the supervisor on this variable."""
    env = template["Resources"]["VPMicrovmImage"]["Properties"]["EnvironmentVariables"]
    assert {"Key": "VP_LAUNCH_TYPE", "Value": "MICROVM"} in env


# Env var on the VP task definition -> CloudFormation parameter backing it.
TEAMS_WATCHDOG_PARAMS = {
    "VP_ATTENDEE_POLL_MS": "VPAttendeePollMs",
    "VP_POLLS_BEFORE_END": "VPPollsBeforeEnd",
    "VP_POLLS_BEFORE_END_MISSING": "VPPollsBeforeEndMissing",
}

# Which WATCHDOG_LIMITS entry in backend/src/teams.ts bounds each parameter. The
# template's MinValue/MaxValue must not let through a value the container would
# reject anyway, and the limits are parsed from the source rather than restated
# here so that lowering one there cannot silently leave the template permissive.
TEAMS_WATCHDOG_LIMIT_KEYS = {
    "VPAttendeePollMs": "pollMs",
    "VPPollsBeforeEnd": "polls",
    "VPPollsBeforeEndMissing": "polls",
}


def _container_watchdog_limits() -> dict[str, dict[str, int]]:
    """{'pollMs': {'minimum': 1000, 'maximum': 120000}, 'polls': {...}} from teams.ts.

    NOTE: coupled to the `name: { minimum: N, maximum: N }` shape of
    WATCHDOG_LIMITS. If that declaration is restructured this raises "not found"
    rather than drifting silently -- update the pattern instead of assuming the
    limits disappeared.
    """
    teams_src = (TEMPLATE.parent / "backend" / "src" / "teams.ts").read_text()
    block = re.search(r"WATCHDOG_LIMITS\s*=\s*\{(.*?)\n\}", teams_src, re.DOTALL)
    assert block, "WATCHDOG_LIMITS not found in teams.ts"
    limits = {
        name: {"minimum": int(lo.replace("_", "")), "maximum": int(hi.replace("_", ""))}
        for name, lo, hi in re.findall(
            r"(\w+)\s*:\s*\{\s*minimum\s*:\s*([\d_]+)\s*,\s*maximum\s*:\s*([\d_]+)\s*\}",
            block.group(1),
        )
    }
    assert "pollMs" in limits and "polls" in limits, f"parsed only {sorted(limits)}"
    return limits


def _task_definition_env(template: dict) -> dict[str, object]:
    containers = template["Resources"]["TaskDefinition"]["Properties"][
        "ContainerDefinitions"
    ]
    return {item["Name"]: item["Value"] for item in containers[0]["Environment"]}


def test_teams_watchdog_tunables_come_from_parameters(template: dict) -> None:
    """Issue #660: an operator must be able to change these on a stack update.

    Both launch types consume the revision-pinned `!Ref TaskDefinition` ARN, so a
    task-definition revision registered by hand is never used -- the only route
    that takes effect is a CloudFormation parameter. `!Sub` rather than `!Ref`
    because these are Number parameters and an ECS environment Value must be a
    String. The MicroVM launcher also skips any variable whose value is empty, so
    each of these must resolve to a number on every deploy.
    """
    env = _task_definition_env(template)
    for name, parameter in TEAMS_WATCHDOG_PARAMS.items():
        assert name in env, f"{name} missing from the VP task definition"
        assert env[name] == {"Fn::Sub": f"${{{parameter}}}"}, (
            f"{name} must be substituted from the {parameter} parameter, got {env[name]!r}"
        )
        assert parameter in template["Parameters"], f"{parameter} is not declared"


def test_teams_watchdog_parameters_are_bounded(template: dict) -> None:
    """A mistyped value must be rejected at the parameters page, not at run time.

    An extra zero on the missing-badge count would otherwise leave a Virtual
    Participant outliving its meeting by most of an hour, and a huge poll interval
    is clamped by Node to a 1 ms timer -- the opposite of what was asked for. The
    container defends itself too, but failing parameter validation is a much
    better experience than a silently ignored setting.
    """
    limits = _container_watchdog_limits()
    for parameter, key in TEAMS_WATCHDOG_LIMIT_KEYS.items():
        spec = template["Parameters"][parameter]
        assert spec["Type"] == "Number"
        assert "MinValue" in spec, f"{parameter} needs a MinValue"
        assert "MaxValue" in spec, f"{parameter} needs a MaxValue"
        assert spec["MinValue"] >= limits[key]["minimum"], (
            f"{parameter} MinValue {spec['MinValue']} is below the container floor "
            f"{limits[key]['minimum']}"
        )
        assert spec["MaxValue"] <= limits[key]["maximum"], (
            f"{parameter} MaxValue {spec['MaxValue']} exceeds the container ceiling "
            f"{limits[key]['maximum']}"
        )


def test_missing_badge_bound_is_wider_than_the_alone_bound(template: dict) -> None:
    """The asymmetry is part of the #660 fix and must survive edits to either value.

    A roster badge that is present and reads <=1 is a direct measurement of an
    empty meeting. An absent badge measures nothing -- Teams also drops it during
    content share and toolbar collapse -- so it needs a much wider bound. Bounded
    on both sides: at least four minutes, or a screen share ends a live meeting;
    at most ten, or an ended meeting keeps recording and holding a voice session.
    """
    params = template["Parameters"]
    poll_ms = params["VPAttendeePollMs"]["Default"]
    alone = params["VPPollsBeforeEnd"]["Default"]
    missing = params["VPPollsBeforeEndMissing"]["Default"]

    assert missing > alone
    assert missing * poll_ms >= 240_000, "a missing badge must be tolerated for 4+ minutes"
    assert missing * poll_ms <= 600_000, "an ended meeting must not linger past ten minutes"


def test_teams_watchdog_defaults_match_the_container(template: dict) -> None:
    """The parameter defaults restate the container's; drift makes one of them a lie.

    src/teams.ts owns the defaults -- they apply when the variables are unset, as
    in a container run locally -- and the template repeats them as parameter
    defaults. Nothing forces the two to agree, so this test does.

    NOTE: the regex is coupled to the `: AttendeeWatchdogConfig` annotation on the
    declaration. Rewriting it as `satisfies AttendeeWatchdogConfig`, or moving the
    defaults to another module, fails here with "not found" even though the
    constant still exists -- update the pattern rather than assuming it drifted.
    """
    teams_src = (TEMPLATE.parent / "backend" / "src" / "teams.ts").read_text()
    block = re.search(
        r"DEFAULT_ATTENDEE_WATCHDOG_CONFIG\s*:\s*AttendeeWatchdogConfig\s*=\s*\{(.*?)\}",
        teams_src,
        re.DOTALL,
    )
    assert block, "DEFAULT_ATTENDEE_WATCHDOG_CONFIG not found in teams.ts"
    body = block.group(1)

    def _numeric(field: str) -> int:
        match = re.search(rf"{field}\s*:\s*([\d_]+)", body)
        assert match, f"{field} not found in DEFAULT_ATTENDEE_WATCHDOG_CONFIG"
        return int(match.group(1).replace("_", ""))

    params = template["Parameters"]
    assert _numeric("pollMs") == params["VPAttendeePollMs"]["Default"]
    assert _numeric("pollsBeforeEnd") == params["VPPollsBeforeEnd"]["Default"]
    assert _numeric("pollsBeforeEndMissing") == params["VPPollsBeforeEndMissing"]["Default"]


def test_the_teams_watchdog_values_are_settings_not_main_stack_parameters(template: dict) -> None:
    """Since 0.4.0 an operator sets these on the Configuration page, not with parameters.

    lma-main.yaml declares and passes none of them; the nested stack's own
    parameters stay at their defaults as the task's fallback, and those defaults
    are the settings' shipped ones.
    """
    import json

    main = yaml.load((TEMPLATE.parents[1] / "lma-main.yaml").read_text(), Loader=_CfnLoader)
    passed = main["Resources"]["VIRTUALPARTICIPANTSTACK"]["Properties"]["Parameters"]
    shipped = json.loads(
        (
            TEMPLATE.parents[1]
            / "lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/setting_defaults.json"
        ).read_text()
    )["virtual_participant"]
    # Only the settings that were a parameter; a newer one never had one.
    by_parameter = {
        spec["formerParameter"]: spec["default"] for spec in shipped.values() if "formerParameter" in spec
    }
    for parameter in TEAMS_WATCHDOG_PARAMS.values():
        assert parameter not in main["Parameters"], f"{parameter} is still a main-stack parameter"
        assert parameter not in passed, f"{parameter} is still passed to the VP stack"
        assert template["Parameters"][parameter]["Default"] == by_parameter[parameter]


def test_the_display_name_is_a_setting_with_the_parameter_as_its_fallback(template: dict) -> None:
    """The display name is set on the Configuration page; the parameter is the fallback.

    lma-main.yaml neither declares nor passes LMAIdentity, so the nested stack's
    parameter is always at its default, and that default must be the setting's
    shipped one or a VP that cannot read the configuration joins under a
    different name from one that can.
    """
    import json

    main = yaml.load((TEMPLATE.parents[1] / "lma-main.yaml").read_text(), Loader=_CfnLoader)
    passed = main["Resources"]["VIRTUALPARTICIPANTSTACK"]["Properties"]["Parameters"]
    shipped = json.loads(
        (
            TEMPLATE.parents[1]
            / "lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/setting_defaults.json"
        ).read_text()
    )["virtual_participant"]["displayName"]
    assert shipped["formerParameter"] == "LMAIdentity"
    assert "LMAIdentity" not in main["Parameters"]
    assert "LMAIdentity" not in passed
    assert template["Parameters"]["LMAIdentity"]["Default"] == shipped["default"]
    assert _task_definition_env(template)["LMA_IDENTITY"] == {"Ref": "LMAIdentity"}
    details = (TEMPLATE.parent / "backend" / "src" / "details.ts").read_text()
    assert f"process.env.LMA_IDENTITY || '{shipped['default']}'" in details


def test_the_intro_message_parameter_is_only_the_settings_fallback(template: dict) -> None:
    """lma-main.yaml neither declares nor passes IntroMessage.

    docs/virtual-participant.md says so: the Configuration page setting is
    where the message is set, and the nested stack's parameter keeps its
    default as the fallback.
    """
    main = yaml.load((TEMPLATE.parents[1] / "lma-main.yaml").read_text(), Loader=_CfnLoader)
    passed = main["Resources"]["VIRTUALPARTICIPANTSTACK"]["Properties"]["Parameters"]
    assert "IntroMessage" not in main["Parameters"]
    assert "IntroMessage" not in passed
    assert "IntroMessage" in template["Parameters"]


def test_launcher_passes_the_watchdog_tunables_as_static_config(launcher: str) -> None:
    """The MicroVM path must inherit these, and MICROVM is the default launch type.

    `_static_config()` keeps every task-definition variable that is NOT a
    per-meeting field, so listing any of these in FIELD_MAP would silently drop
    them and leave the default compiled into the image in force.
    """
    block = re.search(r"FIELD_MAP\s*=\s*\{(.*?)\n\}", launcher, re.DOTALL)
    assert block, "FIELD_MAP not found in the launcher"
    per_meeting_keys = set(re.findall(r'"([A-Z0-9_]+)"\s*:', block.group(1)))
    assert per_meeting_keys, "parsed no FIELD_MAP keys — the regex needs updating"
    for name in TEAMS_WATCHDOG_PARAMS:
        assert name not in per_meeting_keys, (
            f"{name} is a per-meeting FIELD_MAP key, so _static_config() would drop it"
        )


def test_nova_sonic_region_is_a_parameter_reaching_the_container(template: dict) -> None:
    """Issue #508: Nova Sonic is in fewer regions than LMA, so it must be selectable.

    Empty means "the stack's own region", which is what every existing deployment
    gets, so the default must stay empty and the pattern must accept it.
    """
    spec = template["Parameters"]["AmazonNovaSonicRegion"]
    assert spec["Default"] == ""
    # fullmatch, not match: CloudFormation anchors AllowedPattern at both ends, so
    # re.match would accept a value with trailing junk that CloudFormation rejects.
    pattern = spec["AllowedPattern"]
    for valid in ("", "eu-north-1", "us-gov-west-1", "ap-southeast-4", "eusc-de-east-1"):
        assert re.fullmatch(pattern, valid), f"{valid!r} is a real region and must be accepted"
    for invalid in ("eu_north_1", "eu-north-1 ", " eu-north-1", "*", "eu-north", "EU-NORTH-1"):
        assert not re.fullmatch(pattern, invalid), f"{invalid!r} must be rejected"
    # The pattern admits only region-shaped values, so the conditional grant below
    # always resolves to a single named region.
    assert not re.fullmatch(pattern, "*")

    env = _task_definition_env(template)
    assert env["AMAZON_NOVA_SONIC_REGION"] == {"Ref": "AmazonNovaSonicRegion"}


def test_nova_sonic_region_is_granted_in_iam(template: dict) -> None:
    """Pointing the client elsewhere without the matching grant just fails at run time.

    The task role scopes the Nova model to the stack's region, so a cross-region
    call is denied by IAM before it reaches Bedrock -- which surfaces as a voice
    assistant that will not start, not as anything resembling a misconfiguration.
    """
    policies = template["Resources"]["TaskRole"]["Properties"]["Policies"]
    # Some entries are Fn::If-wrapped and carry no PolicyName of their own.
    bedrock = next(p for p in policies if p.get("PolicyName") == "BedrockPolicy")
    resources = bedrock["PolicyDocument"]["Statement"][0]["Resource"]
    rendered = json.dumps(resources)

    # The stack's own region is still granted...
    assert "${AWS::Region}::foundation-model/amazon.nova-*" in rendered

    # ...and the configured region, conditionally. Asserted STRUCTURALLY, on the
    # branches: a substring check over the rendered Fn::If passes even with the
    # branches inverted -- granting the cross-region ARN only when the parameter is
    # EMPTY -- which is the one state in which the feature cannot work.
    conditional = [r for r in resources if isinstance(r, dict) and "Fn::If" in r]
    assert len(conditional) == 1, f"expected one conditional resource, got {len(conditional)}"
    condition_name, when_true, when_false = conditional[0]["Fn::If"]
    assert condition_name == "HasCustomNovaSonicRegion"
    assert "${AmazonNovaSonicRegion}::foundation-model/amazon.nova-*" in json.dumps(when_true), (
        "the TRUE branch must grant the Nova model in the configured region"
    )
    assert when_false == {"Ref": "AWS::NoValue"}, (
        "the FALSE branch must add nothing, so an unset parameter grants nothing new"
    )
    assert template["Conditions"][condition_name] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "AmazonNovaSonicRegion"}, ""]}]
    }

    # Partition-qualified, so the grant is not aws-partition-only.
    assert "arn:aws:bedrock" not in rendered, "use ${AWS::Partition} rather than a literal"


def test_nova_sonic_region_reaches_the_vp_stack_from_lma_main(template: dict) -> None:
    """A parameter only the nested stack declares cannot be set by an operator."""
    main = yaml.load((TEMPLATE.parents[1] / "lma-main.yaml").read_text(), Loader=_CfnLoader)
    assert "AmazonNovaSonicRegion" in main["Parameters"]
    passed = main["Resources"]["VIRTUALPARTICIPANTSTACK"]["Properties"]["Parameters"]
    assert passed.get("AmazonNovaSonicRegion") == {"Ref": "AmazonNovaSonicRegion"}
    for field in ("Default", "AllowedPattern"):
        assert (
            main["Parameters"]["AmazonNovaSonicRegion"][field]
            == template["Parameters"]["AmazonNovaSonicRegion"][field]
        ), f"AmazonNovaSonicRegion {field} differs between lma-main.yaml and the VP stack"


# ---------------------------------------------------------------------------
# Schema validation for AWS::Lambda::MicrovmImage
#
# cfn-lint ships no schema for this resource type yet (service launched
# 2026-06), so a malformed property is otherwise only caught by CloudFormation
# — several minutes into a deploy, followed by a full stack rollback. That
# happened once during development: five property errors at once, including
# EnvironmentVariables being a map where the resource wants an array.
#
# schemas/AWS-Lambda-MicrovmImage.json is the real provider schema, captured via
#   aws cloudformation describe-type --type RESOURCE \
#     --type-name AWS::Lambda::MicrovmImage --query Schema
# Refresh it the same way if the resource gains properties.
# ---------------------------------------------------------------------------

SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "AWS-Lambda-MicrovmImage.json"
)


CONNECTOR_SCHEMA_PATH = (
    Path(__file__).resolve().parent / "schemas" / "AWS-Lambda-NetworkConnector.json"
)


_PLACEHOLDERS = {
    "BuildRoleArn": "arn:aws:iam::123456789012:role/placeholder",
    "BaseImageArn": "arn:aws:lambda:us-west-2:aws:microvm-image:al2023-1",
    "EgressNetworkConnectors": (
        "arn:aws:lambda:us-west-2:aws:network-connector:aws-network-connector:INTERNET_EGRESS"
    ),
    "OperatorRole": "arn:aws:iam::123456789012:role/placeholder",
    # subnet-/sg- prefixed: the connector schema pattern-checks these.
    "SubnetIds": "subnet-0123456789abcdef0",
    "SecurityGroupIds": "sg-0123456789abcdef0",
    "Uri": "s3://bucket/key.zip",
    "LogGroup": "/aws/lambda-microvms/placeholder",
}


def _resolve_intrinsics(value, prop_name=None):
    """Replace CFN intrinsics with representative strings so the shape can be
    validated against the JSON schema (which knows nothing about !Sub/!Ref)."""
    if isinstance(value, dict):
        if len(value) == 1:
            key = next(iter(value))
            if key in (
                "Ref",
                "Fn::Sub",
                "Fn::GetAtt",
                "Fn::Join",
                "Fn::Select",
                "Fn::ImportValue",
            ):
                # Several properties carry ARN/URI regex patterns, so the
                # stand-in must be shaped like the real thing. The caller
                # passes the property name to pick a plausible value.
                return _PLACEHOLDERS.get(prop_name, "resolved-value")
            if key == "Fn::If":
                # Validate the "true" branch; both branches are shape-identical
                # for the properties we care about.
                return _resolve_intrinsics(value[key][1], prop_name)
        return {k: _resolve_intrinsics(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_intrinsics(v, prop_name) for v in value]
    return value


def test_microvm_image_matches_the_provider_schema(template: dict) -> None:
    """Validate VPMicrovmImage against the real CloudFormation schema.

    This is the test that turns a ~7-minute deploy + rollback into a sub-second
    local failure.
    """
    # Hard import (not importorskip): jsonschema is a declared dev dependency
    # in lib/lma_sdk. Skipping would silently disable the one check that catches
    # this failure class before a deploy.
    import jsonschema

    schema = json.loads(SCHEMA_PATH.read_text())
    props = _resolve_intrinsics(template["Resources"]["VPMicrovmImage"]["Properties"])

    # Read-only attributes are outputs, never inputs.
    validatable = {
        k: v
        for k, v in schema.items()
        if k in ("properties", "definitions", "additionalProperties", "required")
    }
    for read_only in schema.get("readOnlyProperties", []):
        name = read_only.split("/")[-1]
        validatable.get("required", []) and None
        if name in props:
            del props[name]

    jsonschema.validate(instance=props, schema=validatable)


def test_egress_connector_matches_the_provider_schema(template: dict) -> None:
    """Validate VPMicrovmEgressConnector against the real CloudFormation schema.

    Same rationale as the MicrovmImage schema test: this resource type is new
    enough that cfn-lint has no schema for it, so without this the first
    validation is a live deploy. Note the schema alone is NOT sufficient -- it
    marks OperatorRole optional while the service requires it for VPC_EGRESS
    (see test_egress_connector_sets_an_operator_role).
    """
    import jsonschema

    schema = json.loads(CONNECTOR_SCHEMA_PATH.read_text())
    props = _resolve_intrinsics(
        template["Resources"]["VPMicrovmEgressConnector"]["Properties"]
    )
    validatable = {
        k: v
        for k, v in schema.items()
        if k in ("properties", "definitions", "additionalProperties", "required")
    }
    for read_only in schema.get("readOnlyProperties", []):
        props.pop(read_only.split("/")[-1], None)

    jsonschema.validate(instance=props, schema=validatable)


def test_microvm_image_sets_every_required_property(template: dict) -> None:
    """The CFN resource marks ALL properties required, unlike the API.

    Relying on service-side defaults (as the API allows) fails validation, so
    each one must be set explicitly.
    """
    schema = json.loads(SCHEMA_PATH.read_text())
    props = template["Resources"]["VPMicrovmImage"]["Properties"]
    read_only = {p.split("/")[-1] for p in schema.get("readOnlyProperties", [])}
    missing = [r for r in schema["required"] if r not in props and r not in read_only]
    assert not missing, f"VPMicrovmImage is missing required properties: {missing}"


def test_microvm_image_is_arm64(template: dict) -> None:
    # ARM_64 is the only value the schema permits, and the reason the ARM64
    # CloakBrowser Chromium question was the gating one for this whole change.
    props = template["Resources"]["VPMicrovmImage"]["Properties"]
    assert props["CpuConfigurations"] == [{"Architecture": "ARM_64"}]


def test_microvm_environment_variables_are_key_value_pairs(template: dict) -> None:
    # A plain map here is valid-looking YAML but fails CFN validation with
    # "expected type: JSONArray, found: JSONObject".
    env = template["Resources"]["VPMicrovmImage"]["Properties"]["EnvironmentVariables"]
    assert isinstance(env, list)
    for item in env:
        assert set(item) == {"Key", "Value"}, f"bad env var entry: {item}"
    # The container dispatches to the supervisor on this variable.
    assert any(e["Key"] == "VP_LAUNCH_TYPE" and e["Value"] == "MICROVM" for e in env)


def test_base_image_version_is_a_bare_major_version(template: dict) -> None:
    """BaseImageVersion must be a single major version number.

    "1.0" passes CloudFormation's schema validation (it is just a string) but is
    rejected by the service at create time:
      Invalid baseMicroVMImageVersion: 1.0. Expected a single major version
      number (e.g., 1).
    Valid values come from `list-managed-microvm-image-versions`.
    """
    version = template["Resources"]["VPMicrovmImage"]["Properties"]["BaseImageVersion"]
    assert re.fullmatch(r"\d+", str(version)), (
        f"BaseImageVersion must be a bare major version, got {version!r}"
    )


def test_getatt_references_to_microvm_image_use_real_attributes(raw: str) -> None:
    """Every !GetAtt on VPMicrovmImage must name a real read-only attribute.

    CloudFormation rejects an unknown one at CREATE time ("Requested attribute
    Arn does not exist in schema for AWS::Lambda::MicrovmImage") — after the
    image has already been built, so the failed deploy is an expensive one. The
    attribute here is ImageArn, not the conventional Arn.
    """
    schema = json.loads(SCHEMA_PATH.read_text())
    valid = {p.split("/")[-1] for p in schema.get("readOnlyProperties", [])}
    used = set(re.findall(r"!GetAtt\s+VPMicrovmImage\.([A-Za-z0-9]+)", raw))
    assert used, "expected at least one !GetAtt on VPMicrovmImage"
    invalid = used - valid
    assert not invalid, (
        f"invalid VPMicrovmImage attributes {sorted(invalid)}; valid: {sorted(valid)}"
    )


def _inline_lambda_source(raw: str, marker: str) -> str:
    """Extract and de-indent an inline `Code: ZipFile: |` Python body."""
    block = raw.split(marker, 1)[1].split("ZipFile: |\n", 1)[1]
    lines: list[str] = []
    for line in block.split("\n"):
        if line.strip() == "":
            lines.append("")
            continue
        # The block ends at the first line indented less than its body.
        if not line.startswith("          "):
            break
        lines.append(line)
    indent = min(
        (len(x) - len(x.lstrip()) for x in lines if x.strip()),
        default=0,
    )
    return "\n".join(x[indent:] if len(x) >= indent else x for x in lines)


def test_launcher_python_is_syntactically_valid(launcher: str) -> None:
    """Compile the launcher's inline source.

    An inline ZipFile body is never checked by cfn-lint or any linter, so a
    syntax error would deploy successfully and only fail when the first meeting
    tries to start.
    """
    import ast

    ast.parse(launcher)  # raises SyntaxError on malformed code
    assert "def lambda_handler" in launcher


def test_launcher_attaches_an_ingress_connector(launcher: str) -> None:
    """Without ingress the MicroVM endpoint forwards nothing.

    RunMicrovm succeeds and returns an endpoint either way, so omitting this
    surfaces only as a VNC viewer that cannot connect.
    """
    assert "ingressNetworkConnectors=" in launcher
    assert "ALL_INGRESS" in launcher
    assert "egressNetworkConnectors=" in launcher


def test_launcher_reads_the_egress_connector_arn_from_the_environment(
    launcher: str,
) -> None:
    """The VPC egress connector ARN cannot be constructed.

    Unlike the Lambda-managed connectors (whose ARNs end in a well-known name
    like ALL_INGRESS), a customer-owned connector's ARN embeds a
    service-generated id -- `network-connector:nc-<uuid>` -- with no relation to
    the Name property. Building it by string format would silently produce an
    ARN that does not exist, and RunMicrovm would fail every meeting.
    """
    assert 'os.environ.get("EGRESS_CONNECTOR_ARN")' in launcher


def test_egress_connector_uses_private_subnets_and_the_vp_security_group(
    template: dict,
) -> None:
    """Egress must match the ECS path: out through the VPC's NAT gateway.

    The Lambda-managed INTERNET_EGRESS pool uses AWS-owned shared addresses, and
    Zoom redirected anonymous joins from those to a sign-in page with reCAPTCHA
    while the byte-identical container on ECS joined fine. Only the private
    subnets carry a NAT route, so public subnets here would break egress.
    """
    conn = template["Resources"]["VPMicrovmEgressConnector"]
    assert conn["Condition"] == "UseMicrovmLaunchType"
    cfg = conn["Properties"]["Configuration"]["VpcEgressConfiguration"]
    assert cfg["SubnetIds"] == [{"Ref": "PrivateSubnet1"}, {"Ref": "PrivateSubnet2"}]
    assert cfg["SecurityGroupIds"] == [{"Ref": "VPSecurityGroupId"}]
    # "MicroVm" is the only value the service accepts today.
    assert cfg["AssociatedComputeResourceTypes"] == ["MicroVm"]


def test_egress_connector_operator_role_has_no_source_account_condition(
    template: dict,
) -> None:
    """CreateNetworkConnector does not populate aws:SourceAccount.

    A confused-deputy condition on the trust policy therefore evaluates to a
    DENY, and the connector create fails with "The service is unable to assume
    the provided NetworkConnectorOperatorRole." This is the same trap as the
    iam:PassedToService condition on VPMicrovmLauncherRole -- both cost a full
    deploy cycle to discover, so both are pinned here.

    Confidentiality is preserved by the role's minimal permission set (ENI
    management only) rather than by a condition key the service never sends.
    """
    role = template["Resources"]["VPMicrovmEgressOperatorRole"]
    for statement in role["Properties"]["AssumeRolePolicyDocument"]["Statement"]:
        assert "Condition" not in statement, (
            "aws:SourceAccount is not populated by CreateNetworkConnector; "
            "a condition here makes the connector un-assumable"
        )


def test_egress_connector_sets_an_operator_role(template: dict) -> None:
    """Required by the service even though the CFN schema marks it optional.

    A live create without it fails with "NetworkConnectorOperatorRole is
    required for VPC_EGRESS connector type". Lambda assumes this role to manage
    the ENIs that carry egress traffic.
    """
    conn = template["Resources"]["VPMicrovmEgressConnector"]
    assert conn["Properties"]["OperatorRole"] == {
        "Fn::GetAtt": "VPMicrovmEgressOperatorRole.Arn"
    }


def test_microvm_image_egresses_through_the_vpc_connector(
    template: dict,
) -> None:
    """The image and the run call must agree on the egress path."""
    image = template["Resources"]["VPMicrovmImage"]
    assert image["Properties"]["EgressNetworkConnectors"] == [
        {"Fn::GetAtt": "VPMicrovmEgressConnector.Arn"}
    ]


def test_launcher_may_pass_the_vpc_egress_connector(template: dict) -> None:
    """PassNetworkConnector is checked against the connector resource itself.

    RunMicrovm permission alone is not sufficient, so switching the egress
    connector without updating this policy would fail every launch.
    """
    role = template["Resources"]["VPMicrovmLauncherRole"]
    statements = role["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    pass_stmt = next(
        s for s in statements if s.get("Action") == "lambda:PassNetworkConnector"
    )
    assert {"Fn::GetAtt": "VPMicrovmEgressConnector.Arn"} in pass_stmt["Resource"]


def test_both_microvm_roles_can_decrypt_the_dynamodb_key(template: dict) -> None:
    """Registry access needs KMS as well as DynamoDB.

    Both tables use the customer-managed key. The launcher stages the VP's
    configuration there and the container reads it back (the runHookPayload limit
    is 4096, too small for the real config), so a missing grant means the VP
    starts with no configuration at all.
    """
    for role_name in ("TaskRole", "VPMicrovmLauncherRole"):
        # str(), not json.dumps: the resource tree contains intrinsics that are
        # not JSON-serialisable once parsed by the CFN loader.
        text = str(template["Resources"][role_name])
        assert "kms:Decrypt" in text, f"{role_name} needs kms:Decrypt"
        assert "CustomerManagedEncryptionKeyArn" in text, (
            f"{role_name} must scope KMS to the stack's key"
        )


def test_run_hook_payload_carries_only_a_pointer(launcher: str) -> None:
    """The service enforces 4096 bytes, not the documented 16 KB.

    Three Cognito JWTs alone are ~3.6 KB, so the launcher must stage the full
    config in the registry and send only the vpId. Sending it inline fails with
    "Member must have length less than or equal to 4096".
    """
    assert "_write_config_to_registry" in launcher
    # The payload built for RunMicrovm must contain nothing but the id.
    payload_line = [
        line
        for line in launcher.splitlines()
        if "run_hook_payload = json.dumps" in line
    ]
    assert payload_line, "could not find the runHookPayload construction"
    assert "VIRTUAL_PARTICIPANT_ID" in payload_line[0]
    assert "payload_config" not in payload_line[0], (
        "the full config must not be sent inline; it exceeds the 4096-byte limit"
    )


def test_image_carries_the_bootstrap_env_vars(template: dict) -> None:
    """The container needs enough env to FIND its staged config.

    Config is staged in the VP task registry (runHookPayload caps at 4096), but
    the container cannot read the registry without the table name — and the table
    name is itself part of that config. A live launch failed exactly this way:
    "VP_TASK_REGISTRY_TABLE_NAME not set; no staged config", after which the VP
    ran with defaults (platform Chime, empty meeting id) and never reported
    status.

    Keep this set MINIMAL: every value here is baked into the image, so adding one
    means a stack parameter change forces an image rebuild.
    """
    env = template["Resources"]["VPMicrovmImage"]["Properties"]["EnvironmentVariables"]
    keys = {item["Key"] for item in env}
    # VP_AWS_REGION, not AWS_REGION: the latter is reserved by the service and
    # rejected at image-build time (see test_image_env_avoids_reserved_keys).
    required = {"VP_LAUNCH_TYPE", "VP_TASK_REGISTRY_TABLE_NAME", "VP_AWS_REGION"}
    missing = required - keys
    assert not missing, f"image is missing bootstrap env vars: {sorted(missing)}"
    # Guard against the image quietly becoming the config channel again.
    assert len(keys) <= 5, (
        f"image env should stay minimal (bootstrap only), found {sorted(keys)}"
    )


# Keys the Lambda runtime owns. The MicroVM image build rejects these outright:
# "Environment variable key 'AWS_REGION' is reserved" — which failed a deploy
# after the image had already spent minutes building. Sourced from the documented
# Lambda reserved environment variables.
RESERVED_ENV_KEYS = frozenset(
    {
        "_HANDLER",
        "_X_AMZN_TRACE_ID",
        "AWS_DEFAULT_REGION",
        "AWS_REGION",
        "AWS_EXECUTION_ENV",
        "AWS_LAMBDA_FUNCTION_NAME",
        "AWS_LAMBDA_FUNCTION_MEMORY_SIZE",
        "AWS_LAMBDA_FUNCTION_VERSION",
        "AWS_LAMBDA_INITIALIZATION_TYPE",
        "AWS_LAMBDA_LOG_GROUP_NAME",
        "AWS_LAMBDA_LOG_STREAM_NAME",
        "AWS_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_LAMBDA_RUNTIME_API",
        "LAMBDA_TASK_ROOT",
        "LAMBDA_RUNTIME_DIR",
    }
)


def test_image_env_avoids_reserved_keys(template: dict) -> None:
    """No image environment variable may use a reserved Lambda key.

    These are rejected at image-build time, so the failure costs a full build
    plus a stack rollback. AWS_REGION is the one that actually bit us — pass the
    region under a non-reserved name (VP_AWS_REGION) instead.
    """
    env = template["Resources"]["VPMicrovmImage"]["Properties"]["EnvironmentVariables"]
    used = {item["Key"] for item in env}
    clashes = used & RESERVED_ENV_KEYS
    assert not clashes, f"reserved env keys in the MicroVM image: {sorted(clashes)}"


def test_launcher_field_names_match_the_state_machine(raw: str, launcher: str) -> None:
    """Every FIELD_MAP candidate must name a real $.data key.

    A live join failed with an EMPTY meeting id — and a misleading "Invalid
    meeting ID" from Zoom — because the launcher read "meetingId" while the
    scheduler state machine sends "meetingID" (capital D). Nothing else catches a
    silent field-name mismatch: the value is simply absent and the app falls back
    to its default.
    """
    authoritative = set(re.findall(r"\$\.data\.([a-zA-Z]+)", raw))
    assert authoritative, "could not find any $.data.* keys in the template"

    block = launcher.split("FIELD_MAP = {", 1)[1].split("\n}", 1)[0]
    entries = re.findall(r'"([A-Z_]+)":\s*\(([^)]*)\)', block)
    assert entries, "could not parse FIELD_MAP"

    # Keys the launcher may source from elsewhere (e.g. the DynamoDB row rather
    # than the state machine payload).
    row_only = {"id", "owner", "refreshToken", "meetingId"}

    for env_key, raw_candidates in entries:
        candidates = [
            c.strip().strip("\"'") for c in raw_candidates.split(",") if c.strip()
        ]
        matched = [c for c in candidates if c in authoritative or c in row_only]
        assert matched, (
            f"{env_key} maps to {candidates}, none of which the template sends; "
            f"available: {sorted(authoritative)}"
        )


# ----------------------------------------------------------------------
# VPScheduler Lambda: the DynamoDB-stream scheduled-launch path
# ----------------------------------------------------------------------
# This is a SECOND scheduling path, separate from the state machine's
# ScheduledMeetingTarget above: the UI writes an isScheduled row and the
# DynamoDB stream drives this Lambda. It was missed when MICROVM was added,
# so it forwarded VP_LAUNCH_TYPE straight into an ecs:runTask LaunchType and
# every scheduled MICROVM meeting silently failed to launch (issue #613).
# These tests run the inline code for real rather than grepping it.


def _scheduler_source(raw: str) -> str:
    """The VPScheduler Lambda's inline `Code: ZipFile` body, dedented."""
    lines = raw.split("\n")
    for i, line in enumerate(lines):
        if "ZipFile: |" not in line:
            continue
        indent = len(line) - len(line.lstrip()) + 2
        body = []
        for candidate in lines[i + 1 :]:
            if not candidate.strip():
                body.append("")
                continue
            if len(candidate) - len(candidate.lstrip()) < indent:
                break
            body.append(candidate[indent:])
        # Several inline functions exist in this template; pick the scheduler by
        # the API only it calls.
        if any("scheduler_client.create_schedule(" in code for code in body):
            return "\n".join(body)
    raise AssertionError("could not find the VPScheduler inline code")


class _FakeScheduler:
    """Captures create_schedule kwargs instead of calling EventBridge."""

    def __init__(self) -> None:
        self.created: list[dict] = []

    def create_schedule(self, **kwargs):  # noqa: ANN003
        self.created.append(kwargs)
        return {"ScheduleArn": "arn:aws:scheduler:::schedule/g/n"}


SCHEDULER_ENV = {
    "TASK_DEFINITION_ARN": "arn:aws:ecs:us-west-2:1:task-definition/vp:1",
    "CLUSTER_ARN": "arn:aws:ecs:us-west-2:1:cluster/vp",
    "SECURITY_GROUPS": '["sg-1"]',
    "SUBNETS": '["subnet-1", "subnet-2"]',
    "CONTAINER_NAME": "scribe",
    "SCHEDULE_GROUP_NAME": "stack-vp-schedules",
    "SCHEDULER_ROLE_ARN": "arn:aws:iam::1:role/EcsTarget",
    "MICROVM_LAUNCHER_ARN": "arn:aws:lambda:us-west-2:1:function:Launcher",
    "SCHEDULE_INVOKE_LAUNCHER_ROLE_ARN": "arn:aws:iam::1:role/InvokeLauncher",
    "VP_TASK_REGISTRY_TABLE_NAME": "registry",
    "LMA_STACK_NAME": "stack",
}

# A realistic isScheduled row, matching what the UI writes (captured from a
# live stream event).
SCHEDULED_ROW = {
    "id": {"S": "vp-1"},
    "isScheduled": {"BOOL": True},
    "meetingTime": {"N": "1788299100"},
    "meetingPlatform": {"S": "TEAMS"},
    "meetingId": {"S": "25582977335241"},
    "meetingPassword": {"S": "secret"},
    "meetingName": {"S": "Teams Schedule"},
    "owner": {"S": "user@example.com"},
    "userSub": {"S": "sub-1"},
    "enableVideoRecording": {"BOOL": True},
}


def _run_scheduler(raw: str, launch_type: str, lambda_client=None, extra_env=None) -> dict:
    """Execute the inline scheduler on one INSERT event; return the schedule."""
    import types
    from unittest import mock

    fake = _FakeScheduler()
    module = types.ModuleType("vpscheduler")
    module.__dict__["__name__"] = "vpscheduler"
    env = {**SCHEDULER_ENV, "VP_LAUNCH_TYPE": launch_type, **(extra_env or {})}

    def client(service, *a, **k):
        if service == "scheduler":
            return fake
        if service == "lambda" and lambda_client is not None:
            return lambda_client
        return mock.Mock()

    with mock.patch.dict("os.environ", env, clear=False), mock.patch(
        "boto3.client", side_effect=client
    ):
        exec(compile(_scheduler_source(raw), "vpscheduler", "exec"), module.__dict__)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
        event = {
            "Records": [
                {
                    "eventName": "INSERT",
                    "dynamodb": {"Keys": {"id": {"S": "vp-1"}}, "NewImage": SCHEDULED_ROW},
                }
            ]
        }
        result = module.lambda_handler(event, None)

    assert result["statusCode"] == 200, result
    assert len(fake.created) == 1, f"expected one schedule, got {fake.created}"
    return fake.created[0]


@pytest.mark.parametrize("launch_type", ["FARGATE", "EC2"])
def test_scheduled_ecs_launch_types_still_use_run_task(raw: str, launch_type: str) -> None:
    schedule = _run_scheduler(raw, launch_type)
    target = schedule["Target"]

    assert target["Arn"] == "arn:aws:scheduler:::aws-sdk:ecs:runTask"
    assert target["RoleArn"] == SCHEDULER_ENV["SCHEDULER_ROLE_ARN"]
    params = json.loads(target["Input"])
    # The valid launch type must still reach ECS verbatim.
    assert params["LaunchType"] == launch_type
    assert params["ClientToken"] == "vp-1"
    env = {e["Name"]: e["Value"] for e in params["Overrides"]["ContainerOverrides"][0]["Environment"]}
    assert env["MEETING_ID"] == "25582977335241"
    assert env["VIRTUAL_PARTICIPANT_ID"] == "vp-1"
    assert env["ENABLE_VIDEO_RECORDING"] == "true"


def _scheduled_environment(schedule: dict) -> dict:
    params = json.loads(schedule["Target"]["Input"])
    return {e["Name"]: e["Value"] for e in params["Overrides"]["ContainerOverrides"][0]["Environment"]}


class _FakeKeyFunction:
    """Stands in for the GovCloud transform's live view key function."""

    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict] = []

    def invoke(self, **kwargs):
        import io

        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"Payload": io.BytesIO(json.dumps(self.result).encode())}


KEY_FUNCTION_ENV = {"VNC_VIEWER_KEY_FUNCTION_ARN": "arn:aws-us-gov:lambda:us-gov-west-1:1:function:Key"}


def test_scheduled_ecs_launch_carries_no_viewer_key_without_a_key_function(raw: str) -> None:
    env = _scheduled_environment(_run_scheduler(raw, "FARGATE"))
    assert "VNC_VIEWER_KEY" not in env


def test_scheduled_ecs_launch_carries_the_participants_viewer_key(raw: str) -> None:
    key_function = _FakeKeyFunction({"key": "k-vp-1"})
    schedule = _run_scheduler(raw, "EC2", lambda_client=key_function, extra_env=KEY_FUNCTION_ENV)
    assert _scheduled_environment(schedule)["VNC_VIEWER_KEY"] == "k-vp-1"
    assert len(key_function.calls) == 1
    call = key_function.calls[0]
    assert call["FunctionName"] == KEY_FUNCTION_ENV["VNC_VIEWER_KEY_FUNCTION_ARN"]
    assert json.loads(call["Payload"]) == {"virtualParticipantId": "vp-1"}


@pytest.mark.parametrize(
    "key_function",
    [
        _FakeKeyFunction(error=RuntimeError("unreachable")),
        _FakeKeyFunction({"errorMessage": "boom"}),
        _FakeKeyFunction(["not", "a", "dict"]),
    ],
)
def test_scheduled_ecs_launch_still_schedules_with_an_empty_key_when_none_is_issued(
    raw: str, key_function
) -> None:
    schedule = _run_scheduler(raw, "FARGATE", lambda_client=key_function, extra_env=KEY_FUNCTION_ENV)
    assert _scheduled_environment(schedule)["VNC_VIEWER_KEY"] == ""


def test_scheduled_ecs_target_takes_the_partition_of_the_scheduler_role(raw: str, monkeypatch) -> None:
    monkeypatch.setitem(
        SCHEDULER_ENV, "SCHEDULER_ROLE_ARN", "arn:aws-us-gov:iam::1:role/EcsTarget"
    )
    target = _run_scheduler(raw, "FARGATE")["Target"]
    assert target["Arn"] == "arn:aws-us-gov:scheduler:::aws-sdk:ecs:runTask"


def test_scheduled_microvm_invokes_the_launcher_not_run_task(raw: str) -> None:
    """The regression from issue #613.

    ECS RunTask accepts only EC2/FARGATE/EXTERNAL, so a schedule carrying
    LaunchType=MICROVM fails at fire time. Because the schedule is
    ActionAfterCompletion=DELETE it then deletes itself, leaving the VP row at
    SCHEDULED with nothing in the console to show why.
    """
    schedule = _run_scheduler(raw, "MICROVM")
    target = schedule["Target"]

    assert target["Arn"] == SCHEDULER_ENV["MICROVM_LAUNCHER_ARN"]
    assert target["RoleArn"] == SCHEDULER_ENV["SCHEDULE_INVOKE_LAUNCHER_ROLE_ARN"]
    assert "runTask" not in json.dumps(schedule), "MICROVM must not target ecs:runTask"
    assert "MICROVM" not in target["Input"], "MICROVM must never appear as an ECS LaunchType"


def test_scheduled_microvm_payload_is_readable_by_the_launcher(
    raw: str, launcher: str
) -> None:
    """Every key the target sends must be one the launcher's FIELD_MAP reads.

    The two sides are different files. A field the launcher does not recognise
    is silently dropped and the meeting joins with a default instead — which is
    how an empty meeting id previously reached Zoom.
    """
    payload = json.loads(_run_scheduler(raw, "MICROVM")["Target"]["Input"])

    # Strip comments BEFORE parsing: the FIELD_MAP block explains the meetingID
    # / meetingId spelling trap in prose, so a naive scan of the whole block
    # would treat any key merely *mentioned* in a comment as supported.
    block = launcher.split("FIELD_MAP = {", 1)[1].split("\n}", 1)[0]
    code_only = "\n".join(
        line for line in block.splitlines() if not line.strip().startswith("#")
    )
    entries = dict(re.findall(r'"([A-Z_]+)":\s*\(([^)]*)\)', code_only))
    assert entries, "could not parse FIELD_MAP"
    known = {c.strip().strip("\"'") for cands in entries.values() for c in cands.split(",") if c.strip()}

    unknown = sorted(set(payload) - known)
    assert not unknown, f"launcher FIELD_MAP does not read {unknown}"

    # The other direction, which is the one that actually matters: the MICROVM
    # payload must carry every per-meeting value the ECS branch sets as a
    # container env var, or a scheduled MicroVM VP silently launches with less
    # configuration than a scheduled Fargate one.
    ecs_env = {
        e["Name"]
        for e in json.loads(_run_scheduler(raw, "FARGATE")["Target"]["Input"])[
            "Overrides"
        ]["ContainerOverrides"][0]["Environment"]
    }
    # These four are per-STACK, not per-meeting: the launcher reads them from the
    # ECS task definition via _static_config() instead of the schedule payload.
    from_task_definition = {
        "GRAPHQL_ENDPOINT",
        "CALL_DATA_STREAM_NAME",
        "RECORDINGS_BUCKET_NAME",
        "VP_TASK_REGISTRY_TABLE_NAME",
    }
    # env var name -> the payload key(s) FIELD_MAP resolves it from
    supplied = {
        env_key
        for env_key, cands in entries.items()
        if any(c.strip().strip("\"'") in payload for c in cands.split(",") if c.strip())
    }
    missing = sorted(ecs_env - from_task_definition - supplied)
    assert not missing, (
        f"the MICROVM schedule payload drops {missing}, which the ECS "
        "scheduled path passes to the container"
    )

    # The values the VP cannot join without.
    assert payload["virtualParticipantId"] == "vp-1"
    assert payload["meetingId"] == "25582977335241"
    assert payload["meetingPlatform"] == "TEAMS"
    # meetingTime is the real meeting time, not the (2-min-earlier) fire time.
    assert payload["meetingTime"] == "1788299100"


def test_scheduled_launch_fires_before_the_meeting_starts(raw: str) -> None:
    # Both paths must leave boot headroom, or the VP joins late.
    for launch_type in ("FARGATE", "MICROVM"):
        expression = _run_scheduler(raw, launch_type)["ScheduleExpression"]
        fires_at = datetime.strptime(
            expression, "at(%Y-%m-%dT%H:%M:%S)"
        ).replace(tzinfo=timezone.utc)
        meeting = datetime.fromtimestamp(1788299100, tz=timezone.utc)
        assert 0 < (meeting - fires_at).total_seconds() <= 300, launch_type


# Moving a schedule. updateScheduledVirtualParticipant changes the launch
# settings of a row that is still SCHEDULED; the stream delivers that as a
# MODIFY, and the scheduler rewrites the one schedule named for the VP.


class _ScheduleNotFound(Exception):
    pass


class _MovableScheduler(_FakeScheduler):
    """Also captures update_schedule, and can answer that there is no schedule."""

    class exceptions:  # noqa: N801 -- mirrors the boto3 client attribute
        ResourceNotFoundException = _ScheduleNotFound

    def __init__(self, missing: bool = False) -> None:
        super().__init__()
        self.updated: list[dict] = []
        self.missing = missing

    def update_schedule(self, **kwargs):  # noqa: ANN003
        if self.missing:
            raise _ScheduleNotFound("no schedule")
        self.updated.append(kwargs)
        return {"ScheduleArn": "arn:aws:scheduler:::schedule/g/n"}


def _future_row(**changes) -> dict:
    """SCHEDULED_ROW, still waiting, with a meeting an hour away."""
    import time

    row = {
        **SCHEDULED_ROW,
        "status": {"S": "SCHEDULED"},
        "meetingTime": {"N": str(int(time.time()) + 3600)},
    }
    row.update(changes)
    return row


def _run_modify(raw: str, old: dict, new: dict, missing: bool = False, launch_type="FARGATE"):
    """Execute the inline scheduler on one MODIFY event."""
    import types
    from unittest import mock

    fake = _MovableScheduler(missing=missing)
    dynamodb = mock.Mock()
    module = types.ModuleType("vpscheduler")
    env = {**SCHEDULER_ENV, "VP_LAUNCH_TYPE": launch_type, "VP_TABLE_NAME": "vp-table"}
    clients = {"scheduler": fake, "dynamodb": dynamodb}
    with mock.patch.dict("os.environ", env, clear=False), mock.patch(
        "boto3.client",
        side_effect=lambda service, *a, **k: clients.get(service, mock.Mock()),
    ):
        exec(compile(_scheduler_source(raw), "vpscheduler", "exec"), module.__dict__)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
        record = {
            "eventName": "MODIFY",
            "dynamodb": {"Keys": {"id": {"S": "vp-1"}}, "OldImage": old, "NewImage": new},
        }
        result = module.lambda_handler({"Records": [record]}, None)
    assert result["statusCode"] == 200, result
    return fake, dynamodb


@pytest.mark.parametrize("launch_type", ["FARGATE", "MICROVM"])
def test_a_changed_time_moves_the_one_schedule(raw: str, launch_type: str) -> None:
    old = _future_row()
    new_time = int(old["meetingTime"]["N"]) + 1800
    new = _future_row(meetingTime={"N": str(new_time)}, meetingId={"S": "999"})
    fake, dynamodb = _run_modify(raw, old, new, launch_type=launch_type)

    assert fake.created == [], "a move must never create a second schedule"
    assert len(fake.updated) == 1
    schedule = fake.updated[0]
    assert schedule["Name"] == "vp-1"
    assert schedule["GroupName"] == SCHEDULER_ENV["SCHEDULE_GROUP_NAME"]
    fires_at = datetime.strptime(schedule["ScheduleExpression"], "at(%Y-%m-%dT%H:%M:%S)")
    assert fires_at.replace(tzinfo=timezone.utc).timestamp() == new_time - 120
    assert "999" in schedule["Target"]["Input"]
    assert str(new_time) in schedule["Target"]["Input"]
    # A successful move clears any earlier note that the schedule was not moved.
    dynamodb.update_item.assert_called_once()
    cleared = dynamodb.update_item.call_args.kwargs
    assert cleared["UpdateExpression"] == "REMOVE #e"
    assert cleared["ExpressionAttributeNames"]["#e"] == "errorMessage"
    assert cleared["ConditionExpression"] == "#s = :scheduled AND attribute_exists(#e)"


def test_an_edit_that_moves_nothing_keeps_an_earlier_schedule_note(raw: str) -> None:
    """The note from a failed move still applies when the next edit changes only the agenda."""
    note = {"S": "The changed launch settings were saved, but ... launches as it was scheduled before."}
    old = _future_row(errorMessage=note)
    new = _future_row(errorMessage=note, agenda={"S": "1. Budget"})
    fake, dynamodb = _run_modify(raw, old, new)

    assert fake.updated == [] and fake.created == []
    dynamodb.update_item.assert_not_called()


def test_a_moved_schedule_is_defined_as_a_new_one_would_be(raw: str) -> None:
    old = _future_row()
    new = _future_row(meetingName={"S": "Renamed"})
    fake, _ = _run_modify(raw, old, new)
    created = _run_scheduler(raw, "FARGATE")
    assert set(fake.updated[0]) == set(created)
    assert fake.updated[0]["ActionAfterCompletion"] == "DELETE"


def test_a_schedule_that_is_gone_is_not_recreated(raw: str) -> None:
    """Already fired (and deleted itself) or cancelled: creating one would
    launch the VP a second time."""
    old = _future_row()
    new = _future_row(meetingId={"S": "999"})
    fake, dynamodb = _run_modify(raw, old, new, missing=True)

    assert fake.created == []
    dynamodb.update_item.assert_called_once()
    note = dynamodb.update_item.call_args.kwargs
    assert note["ConditionExpression"] == "#s = :scheduled"
    assert "launches as it was scheduled before" in note["ExpressionAttributeValues"][":e"]["S"]


def test_a_new_fire_time_already_due_is_not_applied(raw: str) -> None:
    import time

    old = _future_row()
    new = _future_row(meetingTime={"N": str(int(time.time()) + 60)})
    fake, dynamodb = _run_modify(raw, old, new)

    assert fake.updated == [] and fake.created == []
    dynamodb.update_item.assert_called_once()


@pytest.mark.parametrize(
    "old_changes,new_changes",
    [
        # The launch, cancellation or the VP's own progress.
        ({}, {"status": {"S": "INITIALIZING"}}),
        ({}, {"status": {"S": "CANCELLED"}}),
        ({"status": {"S": "INITIALIZING"}}, {"status": {"S": "JOINING"}}),
        # Writes that leave the launch fields alone.
        ({}, {"SharedWith": {"S": "bob@example.com"}}),
        ({}, {"agenda": {"S": "Read by the VP from the row"}}),
        ({}, {"meetingPassword": {"S": "also read by the VP from the row"}}),
        ({}, {"consentMode": {"S": "notify"}}),
        ({}, {"errorMessage": {"S": "a note"}}),
    ],
)
def test_other_writes_leave_the_schedule_alone(
    raw: str, old_changes: dict, new_changes: dict
) -> None:
    old = _future_row(**old_changes)
    new = {**old, **new_changes}
    fake, dynamodb = _run_modify(raw, old, new)
    assert fake.updated == [] and fake.created == []
    dynamodb.update_item.assert_not_called()


def test_the_scheduler_may_move_its_schedules_and_note_the_row(template: dict) -> None:
    policies = template["Resources"]["VirtualParticipantSchedulerRole"]["Properties"]["Policies"]
    statements = policies[0]["PolicyDocument"]["Statement"]
    actions = {a for s in statements for a in s["Action"]}
    assert "scheduler:UpdateSchedule" in actions
    assert "dynamodb:UpdateItem" in actions
    env = template["Resources"]["VirtualParticipantSchedulerFunction"]["Properties"][
        "Environment"
    ]["Variables"]
    assert "VP_TABLE_NAME" in env


def test_scheduler_lambda_can_pass_the_launcher_invoke_role(template: dict) -> None:
    """CreateSchedule needs iam:PassRole on the role it hands to Scheduler.

    Without it the create_schedule call itself fails, so no schedule is ever
    written and the VP row again sits at SCHEDULED.
    """
    policies = template["Resources"]["VirtualParticipantSchedulerRole"]["Properties"][
        "Policies"
    ]
    statements = policies[0]["PolicyDocument"]["Statement"]
    pass_role = [s for s in statements if "iam:PassRole" in s["Action"]]
    assert len(pass_role) == 1, "expected exactly one PassRole statement"

    # Assert on the Fn::If STRUCTURE, not a substring of the whole thing: both
    # role names appear either way round, so a substring check would still pass
    # with the branches inverted -- which cfn-lint flags as W1001 and which
    # would break every MICROVM deploy.
    resource = pass_role[0]["Resource"]
    assert "Fn::If" in resource, "PassRole must be conditional on the launch type"
    condition, if_microvm, if_ecs = resource["Fn::If"]
    assert condition == "UseMicrovmLaunchType", condition

    def _roles(branch: object) -> set[str]:
        return set(re.findall(r"(VP[A-Za-z]+Role)", json.dumps(branch)))

    assert _roles(if_microvm) == {
        "VPSchedulerExecutionRole",
        "VPScheduleInvokeLauncherRole",
    }, "the MICROVM branch must pass BOTH the ECS-target and launcher-invoke roles"
    # VPScheduleInvokeLauncherRole is itself Condition: UseMicrovmLaunchType, so
    # referencing it from the false branch is an unresolvable GetAtt.
    assert _roles(if_ecs) == {"VPSchedulerExecutionRole"}, (
        "the EC2/FARGATE branch must not reference the MicroVM-only role"
    )


def test_launcher_async_retries_are_disabled(template: dict) -> None:
    """A scheduled launch must not be retried into duplicate bots.

    EventBridge Scheduler invokes the launcher asynchronously, so Lambda's
    default async policy would re-run it twice more, minutes apart. If the first
    attempt failed AFTER RunMicrovm succeeded, each retry adds another VP to the
    same meeting.
    """
    config = template["Resources"]["VPMicrovmLauncherAsyncConfig"]
    assert config["Condition"] == "UseMicrovmLaunchType"
    props = config["Properties"]
    assert props["MaximumRetryAttempts"] == 0
    assert "VPMicrovmLauncherFunction" in json.dumps(props["FunctionName"])


def test_launcher_never_raises_after_starting_a_microvm(launcher: str) -> None:
    """The wait-for-RUNNING poll must not propagate transient API errors.

    An exception here escapes the handler, and on the asynchronous
    (EventBridge Scheduler) path that means a retry with a MicroVM already
    running -- i.e. two bots in the meeting.
    """
    after_run = launcher.split('logger.info("Started MicroVM', 1)[1]
    poll = after_run.split("if state != \"RUNNING\"", 1)[0]
    assert "get_microvm" in poll, "could not locate the wait-for-RUNNING loop"
    assert "try:" in poll and "except" in poll, (
        "the wait-for-RUNNING poll must swallow transient GetMicrovm failures"
    )


def test_the_pruner_reruns_whenever_a_version_has_been_added(template: dict) -> None:
    """The trigger property has to be the thing a rebuild changes.

    A custom resource is only invoked when one of its properties changes. The
    image adds a version whenever ANY of its properties change -- a hook
    timeout, a memory floor, an environment variable -- not only when the
    source zip does, so keying the prune on the source location would skip
    exactly the rebuilds that go unnoticed. The active version changes on every
    successful rebuild, which is when there is something to prune.
    """
    props = template["Resources"]["VPMicrovmImagePruner"]["Properties"]
    trigger = json.dumps(props.get("LatestActiveImageVersion"))
    assert "VPMicrovmImage" in trigger and "LatestActiveImageVersion" in trigger
    # The source location is not a sufficient trigger on its own.
    assert "MicrovmSourceCodeLocation" not in json.dumps(props)


def test_the_pruner_never_deletes_the_image_it_prunes(template: dict) -> None:
    """Scoped to the one image, and to reading and removing versions only."""
    policies = template["Resources"]["VPMicrovmImagePrunerRole"]["Properties"]["Policies"]
    (statements,) = [
        p["PolicyDocument"]["Statement"]
        for p in policies
        if p["PolicyName"] == "MicrovmImageVersions"
    ]
    actions = {a for s in statements for a in s["Action"]}
    assert actions == {
        "lambda:GetMicrovmImage",
        "lambda:ListMicrovmImageVersions",
        "lambda:DeleteMicrovmImageVersion",
    }
    assert "lambda:DeleteMicrovmImage" not in actions
    for statement in statements:
        assert statement["Resource"] != "*", "scope these to the image"
        assert "VPMicrovmImage" in json.dumps(statement["Resource"])


def test_the_pruner_logs_to_a_retained_encrypted_group(template: dict) -> None:
    """Its log is the only record of what a prune did, or why it did nothing."""
    resources = template["Resources"]
    group = resources["VPMicrovmImagePrunerLogGroup"]
    assert group["Condition"] == "UseMicrovmLaunchType"
    assert group["Properties"]["RetentionInDays"] == {
        "Ref": "CloudWatchLogsExpirationInDays"
    }
    assert group["Properties"]["KmsKeyId"] == {"Ref": "CustomerManagedEncryptionKeyArn"}
    function = resources["VPMicrovmImagePrunerFunction"]["Properties"]
    assert function["LoggingConfig"]["LogGroup"] == {
        "Ref": "VPMicrovmImagePrunerLogGroup"
    }, "without this the function logs to an auto-created, unencrypted group"
    assert "FunctionName" in function


def test_every_log_group_in_the_template_has_its_own_name(template: dict) -> None:
    names = [
        json.dumps(resource["Properties"]["LogGroupName"])
        for resource in template["Resources"].values()
        if resource["Type"] == "AWS::Logs::LogGroup"
    ]
    assert len(names) == len(set(names)), f"two log groups share a name: {names}"


def test_both_launch_paths_lma_uses_tell_the_container_its_vp_id(raw: str, launcher: str) -> None:
    """The container reads its own row at start, and the meeting agenda comes
    from that row, so the VP id is the one thing every launch must carry.

    The two paths LMA's own callers reach: the "start now" state machine's
    RunTask (and the MICROVM launcher it invokes), and the VPScheduler Lambda
    the scheduling form drives through the table's stream. The launcher refuses
    a payload without the id rather than starting a VP that cannot find its row.
    """
    assert '"Name": "VIRTUAL_PARTICIPANT_ID",\n              "Value.$": "$.data.virtualParticipantId"' in raw
    assert "{'Name': 'VIRTUAL_PARTICIPANT_ID', 'Value': vp_id}," in raw
    assert '"VIRTUAL_PARTICIPANT_ID": ("virtualParticipantId", "id"),' in launcher
    assert '"no virtualParticipantId in payload"' in launcher


def test_task_role_grants_only_the_kinesis_action_the_vp_calls(template: dict) -> None:
    """The VP writes its events one PutRecord at a time (backend/src/kinesis-stream.ts)."""
    actions: list[str] = []
    for policy in template["Resources"]["TaskRole"]["Properties"]["Policies"]:
        for statement in policy.get("PolicyDocument", {}).get("Statement", []):
            granted = statement.get("Action", [])
            granted = [granted] if isinstance(granted, str) else granted
            actions += [a for a in granted if isinstance(a, str) and a.startswith("kinesis:")]
    assert actions == ["kinesis:PutRecord"]


# ----------------------------------------------------------------------
# What the VP stack's inline Lambdas log
# ----------------------------------------------------------------------

_ROW_SECRETS = ("secret", "25582977335241", "https://zoom.us/j/1?pwd=abc", "Budget review")


def test_the_scheduler_logs_record_ids_not_record_contents(raw: str, caplog) -> None:
    import logging
    import types
    from unittest import mock

    row = {
        **SCHEDULED_ROW,
        "agenda": {"S": "Budget review"},
        "joinLink": {"S": "https://zoom.us/j/1?pwd=abc"},
    }
    changed = {**row, "meetingName": {"S": "Renamed"}}
    records = [
        {"eventName": "INSERT", "dynamodb": {"Keys": {"id": {"S": "vp-1"}}, "NewImage": row}},
        {
            "eventName": "MODIFY",
            "dynamodb": {"Keys": {"id": {"S": "vp-1"}}, "OldImage": row, "NewImage": changed},
        },
    ]
    module = types.ModuleType("vpscheduler")
    env = {**SCHEDULER_ENV, "VP_LAUNCH_TYPE": "FARGATE"}
    with (
        mock.patch.dict("os.environ", env, clear=False),
        mock.patch(
            "boto3.client",
            side_effect=lambda service, *a, **k: (
                _FakeScheduler() if service == "scheduler" else mock.Mock()
            ),
        ),
        caplog.at_level(logging.DEBUG),
    ):
        exec(compile(_scheduler_source(raw), "vpscheduler", "exec"), module.__dict__)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
        module.lambda_handler({"Records": records}, None)

    for value in _ROW_SECRETS:
        assert value not in caplog.text, value
    assert "vp-1" in caplog.text
    assert "MODIFY" in caplog.text
    assert '"changed": ["meetingName"]' in caplog.text


def _inline_handler_source(raw: str, marker: str) -> str:
    """The inline ZipFile body of the resource whose code contains `marker`."""
    lines = raw.split("\n")
    for i, line in enumerate(lines):
        if "ZipFile: |" not in line:
            continue
        indent = len(line) - len(line.lstrip()) + 2
        body = []
        for candidate in lines[i + 1 :]:
            if candidate.strip() and len(candidate) - len(candidate.lstrip()) < indent:
                break
            body.append(candidate[indent:] if candidate.strip() else "")
        if any(marker in code for code in body):
            return "\n".join(body)
    raise AssertionError(f"no inline code contains {marker!r}")


def test_the_task_reaper_logs_the_task_not_its_environment(raw: str) -> None:
    source = _inline_handler_source(raw, "def _build_error_message")
    handler = source[source.index("def lambda_handler") :]
    assert "json.dumps(event" not in handler
    assert "detail.get('taskArn')" in handler


class _ReaperDynamo:
    """The VP table and the task registry, as the reaper reads and writes them."""

    def __init__(self, row: dict, registered: str | None) -> None:
        from botocore.exceptions import ClientError

        self.ClientError = ClientError
        self.row = dict(row)
        self.registry = {"vp-1": {"taskArn": registered}} if registered else {}

    def _conflict(self):
        return self.ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "no"}}, "Op"
        )

    def get_item(self, TableName, Key, **_):
        if TableName == "registry":
            entry = self.registry.get(Key["vpId"]["S"])
            return {"Item": {"taskArn": {"S": entry["taskArn"]}}} if entry else {}
        return {"Item": {"CallId": {"S": self.row["CallId"]}}}

    def update_item(self, ConditionExpression, ExpressionAttributeValues, **_):
        values = ExpressionAttributeValues
        if self.row["status"] in ("FAILED", "COMPLETED", "ENDED", "CANCELLED"):
            raise self._conflict()
        if "#rj" in ConditionExpression and self.row.get("rejoinedAt"):
            if not self.row["rejoinedAt"] < values[":created"]["S"]:
                raise self._conflict()
        self.row.update(status="FAILED", errorMessage=values[":err"]["S"])
        return {}

    def delete_item(self, TableName, Key, ExpressionAttributeValues, **_):
        entry = self.registry.get(Key["vpId"]["S"])
        if entry and entry["taskArn"] != ExpressionAttributeValues[":ta"]["S"]:
            raise self._conflict()
        self.registry.pop(Key["vpId"]["S"], None)
        return {}


def _run_reaper(raw: str, dynamo: _ReaperDynamo, task_arn: str, created_at: str) -> tuple:
    import types
    from unittest import mock

    kinesis = mock.Mock()
    module = types.ModuleType("reaper")
    env = {
        "VP_TABLE_NAME": "vps",
        "VP_TASK_REGISTRY_TABLE_NAME": "registry",
        "KINESIS_STREAM_NAME": "calls",
        "CLUSTER_ARN": "cluster",
    }
    with mock.patch.dict("os.environ", env, clear=False), mock.patch(
        "boto3.client",
        side_effect=lambda service, *a, **k: dynamo if service == "dynamodb" else kinesis,
    ):
        source = _inline_handler_source(raw, "def _build_error_message")
        exec(compile(source, "reaper", "exec"), module.__dict__)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
        event = {
            "detail": {
                "lastStatus": "STOPPED",
                "clusterArn": "cluster",
                "taskArn": task_arn,
                "createdAt": created_at,
                "stopCode": "EssentialContainerExited",
                "overrides": {
                    "containerOverrides": [
                        {"environment": [{"name": "VIRTUAL_PARTICIPANT_ID", "value": "vp-1"}]}
                    ]
                },
            }
        }
        result = module.lambda_handler(event, None)
    return result, kinesis


ACTIVE_ROW = {"id": "vp-1", "status": "ACTIVE", "CallId": "call-1"}


def test_the_reaper_fails_the_run_whose_task_stopped(raw: str) -> None:
    dynamo = _ReaperDynamo(ACTIVE_ROW, registered="task-2")
    result, kinesis = _run_reaper(raw, dynamo, "task-2", "2026-11-19T10:00:00.000Z")
    assert result["flipped"] is True
    assert dynamo.row["status"] == "FAILED"
    assert kinesis.put_record.called, "the meeting is closed"
    assert dynamo.registry == {}


def test_the_reaper_leaves_a_rejoined_run_alone_when_an_earlier_task_stops(raw: str) -> None:
    """The registry holds the rejoined run's task."""
    dynamo = _ReaperDynamo(ACTIVE_ROW, registered="task-2")
    result, kinesis = _run_reaper(raw, dynamo, "task-1", "2026-11-19T09:00:00.000Z")
    assert result["skipped"] == "earlier task"
    assert dynamo.row["status"] == "ACTIVE"
    assert not kinesis.put_record.called
    assert dynamo.registry == {"vp-1": {"taskArn": "task-2"}}


def test_the_reaper_leaves_a_rejoined_run_alone_before_it_registers(raw: str) -> None:
    """No registry entry yet: the task predates the rejoin, which the row records."""
    row = {**ACTIVE_ROW, "status": "INITIALIZING", "rejoinedAt": "2026-11-19T10:00:00.250000+00:00"}
    dynamo = _ReaperDynamo(row, registered=None)
    result, kinesis = _run_reaper(raw, dynamo, "task-1", "2026-11-19T09:00:00.000Z")
    assert result["flipped"] is False
    assert dynamo.row["status"] == "INITIALIZING"
    assert not kinesis.put_record.called


def test_the_reaper_fails_a_rejoined_run_whose_own_task_stopped(raw: str) -> None:
    row = {**ACTIVE_ROW, "rejoinedAt": "2026-11-19T10:00:00.250000+00:00"}
    dynamo = _ReaperDynamo(row, registered=None)
    result, _ = _run_reaper(raw, dynamo, "task-2", "2026-11-19T10:00:05.000Z")
    assert result["flipped"] is True
    assert dynamo.row["status"] == "FAILED"


def test_the_asg_deletion_handler_logs_the_request_not_the_event(raw: str) -> None:
    source = _inline_handler_source(raw, "autoscaling = boto3.client('autoscaling')")
    assert 'logger.info(f"Event: {event}")' not in source
    assert "event.get('RequestType')" in source


# The VP reads its meeting password from its own record at startup
# (backend/src/startup-meeting-password.ts); no launch path carries it.


@pytest.mark.parametrize("launch_type", LAUNCH_TYPES)
def test_state_machine_definition_carries_no_meeting_password(
    template: dict, launch_type: str
) -> None:
    rendered = json.dumps(
        _render_definition(
            template, is_microvm=launch_type == "MICROVM", is_ec2=launch_type == "EC2"
        )
    )
    assert "meetingPassword" not in rendered
    assert "MEETING_PASSWORD" not in rendered


def test_state_machine_template_never_references_meeting_password(template: dict) -> None:
    """Both variants of every fragment, not only the one a launch type renders."""
    definition = json.dumps(
        template["Resources"]["LMAVirtualParticipantSchedulerStateMachine"]["Properties"][
            "DefinitionString"
        ]
    )
    assert "meetingPassword" not in definition
    assert "MEETING_PASSWORD" not in definition


@pytest.mark.parametrize("launch_type", ["FARGATE", "EC2", "MICROVM"])
def test_scheduled_launch_input_carries_no_meeting_password(raw: str, launch_type: str) -> None:
    schedule = _run_scheduler(raw, launch_type)
    target_input = schedule["Target"]["Input"]
    assert SCHEDULED_ROW["meetingPassword"]["S"] not in target_input
    assert "meetingPassword" not in target_input
    assert "MEETING_PASSWORD" not in target_input


def test_scheduler_lambda_source_never_reads_the_meeting_password(raw: str) -> None:
    source = _scheduler_source(raw)
    code = "\n".join(line for line in source.splitlines() if not line.strip().startswith("#"))
    assert "'meetingPassword'" not in code
    assert "MEETING_PASSWORD" not in code


def test_a_changed_password_alone_does_not_move_the_schedule(raw: str) -> None:
    """The VP reads the password from its row when it starts."""
    old = _future_row()
    new = _future_row(meetingPassword={"S": "changed"})
    fake, _ = _run_modify(raw, old, new)
    assert fake.updated == [] and fake.created == []


def _task_role_statements(template: dict) -> list[dict]:
    return [
        statement
        for policy in template["Resources"]["TaskRole"]["Properties"]["Policies"]
        if isinstance(policy, dict) and "PolicyDocument" in policy
        for statement in policy["PolicyDocument"]["Statement"]
    ]


def test_task_role_reads_only_the_password_from_the_vp_table(template: dict) -> None:
    """The ECS task role is also the MicroVM execution role, so this covers both.

    Its one GetItem on the VirtualParticipant table may project only the row's
    id and meetingPassword, which is what the startup read asks for.
    """
    vp_table = "table/${VirtualParticipantTableName}"
    reads = [
        s
        for s in _task_role_statements(template)
        if "dynamodb:GetItem" in json.dumps(s["Action"]) and vp_table in json.dumps(s["Resource"])
    ]
    assert len(reads) == 1, reads
    (read,) = reads
    assert read["Action"] == ["dynamodb:GetItem"]
    assert read["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"] == [
        "id",
        "meetingPassword",
    ]
    assert read["Condition"]["StringEqualsIfExists"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"
    # No other statement grants a read of the table that the condition would not limit.
    for statement in _task_role_statements(template):
        if statement is read:
            continue
        if "VirtualParticipant" in json.dumps(statement.get("Resource")):
            assert "dynamodb:GetItem" not in json.dumps(statement["Action"]), statement


def test_the_startup_read_projects_what_the_task_role_allows() -> None:
    source = (TEMPLATE.parent / "backend" / "src" / "startup-meeting-password.ts").read_text()
    assert "ProjectionExpression: '#id, #pw'" in source
    assert "ExpressionAttributeNames: { '#id': 'id', '#pw': 'meetingPassword' }" in source


# ── the LMA API and the browser command queue ───────────────────────────────


def _container_environment(template: dict) -> dict:
    [container] = template["Resources"]["TaskDefinition"]["Properties"]["ContainerDefinitions"]
    return {entry["Name"]: entry["Value"] for entry in container["Environment"]}


def test_the_container_invokes_its_api_function_when_given_one(template: dict) -> None:
    env = _container_environment(template)
    assert env["LMA_API_TRANSPORT"] == {"Fn::If": ["HasLMAApiFunction", "lambda", ""]}
    assert env["LMA_API_FUNCTION"] == {"Ref": "LMAApiFunctionArn"}
    # No grant on the REST API's IAM route: the role invokes its API function.
    assert "execute-api:Invoke" not in json.dumps(template["Resources"]["TaskRole"], default=str)
    assert "GRAPHQL_ENDPOINT" not in env
    assert "GraphQLEndpoint" not in template["Parameters"]
    # Without the function the container has no LMA API at all (no REST URL).
    assert "LMA_API_URL" not in env and "LMAApiUrl" not in template["Parameters"]
    assert env["REALTIME_TABLE"] == {"Ref": "RealtimeTableName"}
    assert "APPSYNC_EVENTS_URL" not in env
    assert "AppSyncEventApiUrl" not in template["Parameters"]


def test_the_command_queue_grant_reads_and_deletes_only_vpcmd_partitions(template: dict) -> None:
    policies = template["Resources"]["TaskRole"]["Properties"]["Policies"]
    [queue] = [
        p["Fn::If"][1]
        for p in policies
        if isinstance(p, dict) and "Fn::If" in p and p["Fn::If"][1].get("PolicyName") == "BrowserCommandQueuePolicy"
    ]
    assert [p["Fn::If"][0] for p in policies if isinstance(p, dict) and "Fn::If" in p and p["Fn::If"][1] is queue] == [
        "HasRealtimeTable"
    ]
    table, key = queue["PolicyDocument"]["Statement"]
    assert sorted(table["Action"]) == ["dynamodb:DeleteItem", "dynamodb:Query"]
    assert table["Resource"] == {"Ref": "RealtimeTableArn"}
    assert table["Condition"] == {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["vpcmd#*"]}}
    assert key["Action"] == "kms:Decrypt"
    assert "kms:ViaService" in key["Condition"]["StringEquals"]


def test_the_task_role_has_no_events_api_grant(raw: str) -> None:
    for action in ("appsync:EventConnect", "appsync:EventSubscribe", "appsync:EventPublish"):
        assert f'"{action}"' not in raw
