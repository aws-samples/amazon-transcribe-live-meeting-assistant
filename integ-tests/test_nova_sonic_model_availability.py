# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The voice assistant's default model is offered where the deployed stack calls it.

Read-only, seconds, runs against any stack:

``test_the_default_voice_assistant_model_is_active_where_the_vp_calls_it``
    The Virtual Participant stack's ``NovaModelId`` (the VP's fallback) and the
    shipped Nova Sonic settings' ``modelId`` (what the configuration seeder writes)
    are the same model, and Amazon Bedrock lists it as ACTIVE, on-demand, with
    speech input and output, in the region the voice assistant calls: the stack's
    ``AmazonNovaSonicRegion`` when set, else the stack's own region.

A Virtual Participant actually speaking through the model in a meeting is not
covered here; that needs a real meeting (see the ``live`` tests).
"""

from __future__ import annotations

import json
from pathlib import Path

import boto3
import pytest

SHIPPED = (
    Path(__file__).resolve().parent.parent
    / "lma-ai-stack/source/lambda_functions/configuration_seeder/defaults/NovaSonicConfig.json"
)


def _nested_stack(cfn, stack: str, logical_id: str) -> str:
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        for resource in page["StackResourceSummaries"]:
            if resource["LogicalResourceId"] == logical_id:
                return resource["PhysicalResourceId"]
    pytest.skip(f"{logical_id} is not deployed in {stack}")


def test_the_default_voice_assistant_model_is_active_where_the_vp_calls_it(
    stack_name: str, region: str | None
):
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    vp_stack = _nested_stack(cfn, stack_name, "VIRTUALPARTICIPANTSTACK")
    parameters = {
        p["ParameterKey"]: p.get("ParameterValue") or ""
        for p in cfn.describe_stacks(StackName=vp_stack)["Stacks"][0].get("Parameters", [])
    }
    model_id = parameters.get("NovaModelId", "")
    shipped = json.loads(SHIPPED.read_text(encoding="utf-8"))["modelId"]
    assert model_id == shipped, (
        f"the VP stack's NovaModelId {model_id!r} is not the shipped default {shipped!r}"
    )

    sonic_region = parameters.get("AmazonNovaSonicRegion") or session.region_name
    bedrock = session.client("bedrock", region_name=sonic_region)
    offered = {
        m["modelId"]
        for m in bedrock.list_foundation_models(byOutputModality="SPEECH")["modelSummaries"]
    }
    if not any("sonic" in m for m in offered):
        pytest.skip(f"{sonic_region} offers no Nova Sonic model, so no voice assistant runs")
    assert model_id in offered, f"{model_id} is not offered in {sonic_region}: {sorted(offered)}"

    details = bedrock.get_foundation_model(modelIdentifier=model_id)["modelDetails"]
    assert details["modelLifecycle"]["status"] == "ACTIVE", details["modelLifecycle"]
    assert "ON_DEMAND" in details["inferenceTypesSupported"], details["inferenceTypesSupported"]
    assert "SPEECH" in details["inputModalities"], details["inputModalities"]
