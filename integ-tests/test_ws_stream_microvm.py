# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""A Stream Audio meeting transcribed by the ASR MicroVM engine produces segments.

``test_lma_integration.test_ws_stream_transcribes_to_meeting`` streams with the
engine the stack gives Stream Audio, which is Amazon Transcribe unless an admin
moved the source onto the ASR MicroVM engine. This test streams the same
recording over the same WebSocket and asks for the MicroVM engine in its START
(``asrEngine``, as the desktop apps' --asr-engine does), so an ordinary
transcription session on a MicroVM is exercised whatever the Configuration page
says: launch, the per-channel sessions, the final decode, and the segments it
writes to the meeting.

It asserts the meeting record names the MicroVM engine, so a MicroVM that could
not start (the meeting then falls back to Amazon Transcribe) fails it rather
than passing on Transcribe's segments.

Skipped, as an optional feature under --no-skips, on a stack without the ASR
MicroVM stack (EnableMicrovmAsr=false, or a Region without Lambda MicroVMs).
That is the only skip the marker is meant for. The module-wide marker also lets
the skips for a missing Cognito test user or missing pycognito/websockets pass
under --no-skips; test_ws_stream_transcribes_to_meeting has the same needs
without the marker, so a run missing them still fails there. About 40 seconds
of one MicroVM.
"""

from __future__ import annotations

import boto3
import pytest

import cognito_test_user

pytestmark = pytest.mark.optional_feature


def _has_asr_stack(stack_name: str, region: str | None) -> bool:
    cfn = boto3.Session(region_name=region).client("cloudformation")
    try:
        detail = cfn.describe_stack_resource(
            StackName=stack_name, LogicalResourceId="ASRMICROVMSTACK"
        )["StackResourceDetail"]
    except cfn.exceptions.ClientError:
        return False
    status = detail.get("ResourceStatus", "")
    return bool(detail.get("PhysicalResourceId")) and "COMPLETE" in status and "DELETE" not in status


def test_a_stream_on_the_microvm_engine_is_transcribed_by_it(client) -> None:
    if not _has_asr_stack(client.stack_name, client.region):
        pytest.skip(
            "this stack has no ASR MicroVM stack (EnableMicrovmAsr=false, or no Lambda MicroVMs here)"
        )
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    pytest.importorskip("pycognito")
    pytest.importorskip("websockets")

    from ws_stream_probe import cleanup, no_segments_message, run_probe

    result = run_probe(
        client.stack_name,
        region=client.region,
        start_fields={"asrEngine": "microvm"},
        call_id_prefix="ws-probe-microvm",
    )
    try:
        assert result["connected"], (
            f"WebSocket stream to {result['ws_endpoint']} did not stay OPEN "
            f"(final_state={result['final_state']})."
        )
        assert result["meeting_created"], f"no meeting row written for {result['call_id']}"
        assert result["transcription_engine"] == "MICROVM_ASR", (
            f"{result['call_id']} asked for the ASR MicroVM engine, but its record names "
            f"{result['transcription_engine']!r}: the MicroVM did not start and the meeting "
            f"fell back to Amazon Transcribe, or the meeting's Amazon Transcribe options use "
            f"one the MicroVM engine does not offer. The transcriber log's [ASR] lines for "
            f"the meeting say which."
        )
        assert result["segment_count"] > 0, no_segments_message(result)
    finally:
        cleanup(client.stack_name, result["call_id"], region=client.region)
