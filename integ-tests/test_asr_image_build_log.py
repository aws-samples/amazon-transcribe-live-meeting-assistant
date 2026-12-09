# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The ASR MicroVM image's build log records each step of the snapshot and its validation.

See docs/microvm-asr.md (Troubleshooting) and issue #1119.

Read-only, seconds, runs against any stack with the ASR MicroVM stack deployed;
skips where it is not (``EnableMicrovmAsr=false``, or a Region without Lambda
MicroVMs).

``test_each_build_of_the_active_image_logs_its_snapshot_and_validation``
    For every build (one per Graviton generation) of the image's newest active
    version, the build's log stream shows, in this order: the hook answering
    ``/ready`` 200 (when Lambda takes the snapshot), the MicroVM restored from
    the snapshot running again (``resumed after about <n>s paused``), the
    validation request reaching the hook (``validate requested (request 1)``),
    and the validation replay's result, or the hook's line saying it answered
    before the replay finished. These are the lines a failed build is
    diagnosed from, and only an image build shows them: the unit tests stub
    Lambda's side of every hook.

    An image built before these lines existed is skipped with that reason, as is
    one whose build log has expired.
"""

from __future__ import annotations

import boto3
import pytest

# The ASR MicroVM stack is a per-stack choice (EnableMicrovmAsr) and is absent
# in Regions without Lambda MicroVMs, so a stack without it keeps this a skip
# under --no-skips rather than a failure (see conftest._is_deselected_by_marker).
pytestmark = pytest.mark.optional_feature

READY = "ready warm=True"
RESUMED = "resumed after about"
VALIDATE_REQUESTED = "validate requested (request 1)"
VALIDATED = "validate workloadExercised="
# The hook answers /validate 200 after its wait even if the replay is still
# running, and Lambda may end the MicroVM before the replay logs its result.
ANSWERED_EARLY = ": answering 200 while the replay is still running"


def _nested_asr_stack(cfn, stack_name: str) -> str | None:
    try:
        resource = cfn.describe_stack_resource(
            StackName=stack_name, LogicalResourceId="ASRMICROVMSTACK"
        )
    except cfn.exceptions.ClientError:
        return None
    physical = resource["StackResourceDetail"].get("PhysicalResourceId")
    status = resource["StackResourceDetail"].get("ResourceStatus", "")
    return physical if physical and "COMPLETE" in status and "DELETE" not in status else None


def _resource(cfn, stack: str, logical_id: str) -> str:
    return cfn.describe_stack_resource(StackName=stack, LogicalResourceId=logical_id)[
        "StackResourceDetail"
    ]["PhysicalResourceId"]


def _messages(logs, group: str, stream: str) -> list[str] | None:
    messages: list[str] = []
    token = None
    try:
        while True:
            kwargs = {"logGroupName": group, "logStreamName": stream, "startFromHead": True}
            if token:
                kwargs["nextToken"] = token
            page = logs.get_log_events(**kwargs)
            messages.extend(event["message"] for event in page["events"])
            if page.get("nextForwardToken") in (None, token):
                return messages
            token = page["nextForwardToken"]
    except logs.exceptions.ResourceNotFoundException:
        return None


def _first_index(messages: list[str], needle: str, start: int = 0) -> int:
    for index in range(start, len(messages)):
        if needle in messages[index]:
            return index
    return -1


@pytest.fixture(scope="module")
def image(stack_name: str, region: str | None) -> dict:
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    nested = _nested_asr_stack(cfn, stack_name)
    if nested is None:
        pytest.skip(
            "this stack has no ASR MicroVM stack (EnableMicrovmAsr=false, or no Lambda MicroVMs here)"
        )
    image_arn = _resource(cfn, nested, "AsrMicrovmImage")
    log_group = _resource(cfn, nested, "AsrMicrovmLogGroup")
    microvms = session.client("lambda-microvms")
    version = microvms.get_microvm_image(imageIdentifier=image_arn).get("latestActiveImageVersion")
    if not version:
        pytest.skip(f"{image_arn} has no active version yet")
    builds = microvms.list_microvm_image_builds(imageIdentifier=image_arn, imageVersion=version)[
        "items"
    ]
    return {
        "arn": image_arn,
        "version": version,
        "builds": builds,
        "log_group": log_group,
        "logs": session.client("logs"),
    }


def test_each_build_of_the_active_image_logs_its_snapshot_and_validation(image: dict) -> None:
    builds = [build for build in image["builds"] if build.get("buildState") == "SUCCESSFUL"]
    assert builds, f"version {image['version']} of {image['arn']} lists no successful build"

    checked = 0
    skipped: list[str] = []
    for build in builds:
        stream = f"{image['version']}/{build['buildId']}"
        label = f"{stream} ({build.get('chipset')} {build.get('chipsetGeneration')})"
        messages = _messages(image["logs"], image["log_group"], stream)
        if messages is None:
            continue  # expired with the log group's retention
        if not any(VALIDATE_REQUESTED in message for message in messages):
            skipped.append(f"{label} was built by a hook server that predates these log lines")
            continue

        ready = _first_index(messages, READY)
        resumed = _first_index(messages, RESUMED, ready + 1)
        requested = _first_index(messages, VALIDATE_REQUESTED, ready + 1)
        validated = _first_index(messages, VALIDATED, ready + 1)
        early = _first_index(messages, ANSWERED_EARLY, ready + 1)
        assert ready >= 0, f"{label}: no '{READY}' line, so no snapshot was taken"
        assert resumed > ready, (
            f"{label}: the MicroVM restored from the snapshot never logged '{RESUMED}'"
        )
        assert requested > ready, f"{label}: the validation request never reached the hook"
        assert validated > requested or early > requested, (
            f"{label}: the validation replay logged no result, and no early answer, after the request"
        )
        if validated > requested:
            assert "workloadExercised=True" in messages[validated], (
                f"{label}: {messages[validated].strip()}"
            )
        checked += 1

    if checked == 0:
        reason = "; ".join(skipped) or f"the build logs of version {image['version']} have expired"
        pytest.skip(reason)
