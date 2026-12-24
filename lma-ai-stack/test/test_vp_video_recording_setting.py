# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Meeting Recording › Record Virtual Participant meeting video, on the API side.

createVirtualParticipant reads the setting (the pipeline's second function, by
the meeting preparation resolver Lambda) and, when it is off and the request
asks for video, stores why on the row (videoRecordingOffReason). The Virtual
Participant writes the same field when it starts, through
updateVirtualParticipant. The Create Virtual Participant form reads the
setting with getVirtualParticipantVideoRecording.

The port of the create pipeline (lma_api.ops) is held to AppSync's recorded
behaviour by test_api_ops_match_appsync.py.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = (AI_STACK / "source" / "api" / "schema.graphql").read_text(encoding="utf-8")
ROUTES = json.loads(
    (AI_STACK / "source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json").read_text(
        encoding="utf-8"
    )
)["fields"]
UI = AI_STACK / "source" / "ui" / "src"


def _block(header: str) -> str:
    start = SCHEMA.index(header)
    return SCHEMA[start : SCHEMA.index("\n}", start)]


def test_the_schema_declares_the_reason_and_the_read() -> None:
    assert re.search(
        r"^\tvideoRecordingOffReason: String$", _block("type VirtualParticipant "), re.M
    )
    update = _block("input UpdateVirtualParticipantInput")
    assert "\tvideoRecordingOffReason: String" in update
    assert "\tclearVideoRecordingOffReason: Boolean" in update
    # Never a create input: the resolver decides it.
    assert "videoRecordingOffReason" not in _block("input CreateVirtualParticipantInput")
    assert re.search(
        r"^\tgetVirtualParticipantVideoRecording: Boolean "
        r'@aws_cognito_user_pools\(cognito_groups: \["Admin", "User"\]\) @aws_iam$',
        _block("type Query"),
        re.M,
    )


def test_the_create_reads_the_setting_from_the_meeting_preparation_function() -> None:
    create = ROUTES["createVirtualParticipant"]
    assert create["route"] == "ops"
    assert create["invokes"] == ["MeetingPreparationResolverFunction"]
    read = ROUTES["getVirtualParticipantVideoRecording"]
    assert (read["route"], read["function"]) == ("lambda", "MeetingPreparationResolverFunction")


def test_the_ui_reads_the_reason_and_the_setting() -> None:
    details = (
        UI / "components" / "virtual-participant-layout" / "VirtualParticipantDetails.jsx"
    ).read_text(encoding="utf-8")
    assert re.search(r"^\s+videoRecordingOffReason$", details, re.M)
    hook = (UI / "hooks" / "use-vp-video-recording-setting.js").read_text(encoding="utf-8")
    assert "getVirtualParticipantVideoRecording" in hook


def test_the_vp_task_carries_the_deployment_switch() -> None:
    template = (AI_STACK.parent / "lma-virtual-participant-stack" / "template.yaml").read_text(
        encoding="utf-8"
    )
    assert re.search(
        r"- Name: DEPLOYMENT_VIDEO_RECORDING\n\s+Value: !Ref EnableVideoRecording\n", template
    ), (
        "the Virtual Participant task does not pass EnableVideoRecording as DEPLOYMENT_VIDEO_RECORDING"
    )
