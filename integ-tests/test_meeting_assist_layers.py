# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed meeting assistant has its own layers, and the MCP layer it should keep.

Read-only, seconds, runs against any stack:

``test_meeting_assistant_keeps_its_own_layers``
    The meeting assistant function has the boto3, Strands and configuration
    layers its stack attaches, whatever an MCP server install has done since.

``test_meeting_assistant_has_the_recorded_mcp_layer``
    The MCP servers layer the AI stack records (its
    ``MCPServersLayerParameterName`` output) is the one attached to the
    function, or, when the record is ``none``, no MCP servers layer at all may
    be required. The meeting assistant's stack lists the recorded layer when it
    sets the function's layers, so this holds after a stack update as well as
    after an install.

``test_mcp_layer_leaves_out_the_meeting_assistant_s_pinned_packages``
    The attached MCP servers layer holds no Strands, boto3, botocore or
    s3transfer distribution, so the function imports the versions its own
    layers provide. Downloads the layer (tens of MB). With no layer attached
    and the AI stack's record ``none`` (or absent), no MCP server is installed
    and there is nothing to check: the test skips, marked ``optional_feature``
    so that ``--no-skips`` (the scheduled run) leaves the skip alone, since
    whether a stack has an MCP server is a choice about that stack, not a gap in
    the run. With no layer attached but a layer recorded, it fails.

The unit tests in ``lma-ai-stack/test/test_mcp_layer_attach.py`` run the layer
build's attach step against a stand-in AWS CLI; this checks the result on a
real stack.
"""

from __future__ import annotations

import re
import tempfile
import urllib.request
import zipfile

import boto3
import pytest

#: The distributions the MCP layer build leaves out (LAYER_EXCLUDED_PACKAGES).
PINNED_ELSEWHERE = {"strands-agents", "boto3", "botocore", "s3transfer"}


def _resource_id(cfn, stack: str, logical_id: str) -> str:
    for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack):
        for resource in page["StackResourceSummaries"]:
            if resource["LogicalResourceId"] == logical_id:
                return resource["PhysicalResourceId"]
    pytest.fail(f"{logical_id} not found in {stack}")


def _layers(stack_name: str, region: str | None) -> list[str]:
    client = boto3.Session(region_name=region).client("lambda")
    try:
        config = client.get_function_configuration(
            FunctionName=f"STRANDS-{stack_name}-MeetingAssist"
        )
    except client.exceptions.ResourceNotFoundException:
        pytest.skip("this stack has no Strands meeting assistant function")
    return [layer["Arn"] for layer in config.get("Layers", [])]


def _layer_name(arn: str) -> str:
    # arn:<partition>:lambda:<region>:<account>:layer:<name>:<version>
    return arn.split(":")[6]


def test_meeting_assistant_keeps_its_own_layers(stack_name: str, region: str | None):
    names = [_layer_name(arn) for arn in _layers(stack_name, region)]
    assert "Boto3Layer" in names, names
    assert f"{stack_name}-strands-layer" in names, names
    # lma-main.yaml always gives the meeting assistant its configuration layer.
    assert f"{stack_name}-configuration-layer" in names, names


def _recorded_mcp_layer(stack_name: str, region: str | None) -> str | None:
    """The MCP servers layer the AI stack records, ``none``, or None with no record."""
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    ai_stack = _resource_id(cfn, stack_name, "AISTACK")
    outputs = {
        o["OutputKey"]: o["OutputValue"]
        for o in cfn.describe_stacks(StackName=ai_stack)["Stacks"][0].get("Outputs", [])
    }
    parameter = outputs.get("MCPServersLayerParameterName")
    if not parameter:
        return None
    return session.client("ssm").get_parameter(Name=parameter)["Parameter"]["Value"]


def test_meeting_assistant_has_the_recorded_mcp_layer(stack_name: str, region: str | None):
    recorded = _recorded_mcp_layer(stack_name, region)
    if recorded is None:
        pytest.skip("this stack's AI stack does not record the MCP servers layer yet")
    attached = [arn for arn in _layers(stack_name, region) if "mcp-servers" in _layer_name(arn)]
    if recorded == "none":
        # A build with no packaged server may still attach a layer, which holds
        # no packages; nothing requires it, so either is correct.
        assert len(attached) <= 1, attached
    else:
        assert attached == [recorded], f"recorded {recorded}, attached {attached}"


def test_mcp_layer_leaves_out_the_meeting_assistant_s_pinned_packages(
    stack_name: str, region: str | None, request: pytest.FixtureRequest
):
    attached = [arn for arn in _layers(stack_name, region) if "mcp-servers" in _layer_name(arn)]
    if not attached:
        recorded = _recorded_mcp_layer(stack_name, region)
        if recorded not in (None, "none"):
            pytest.fail(f"the AI stack records {recorded}, but no MCP servers layer is attached")
        # No MCP server is installed, so there is no layer to check, and
        # --no-skips leaves this skip alone (conftest.py).
        request.node.add_marker(pytest.mark.optional_feature)
        pytest.skip("no MCP server is installed on this stack, so no MCP servers layer is attached")
    client = boto3.Session(region_name=region).client("lambda")
    location = client.get_layer_version_by_arn(Arn=attached[-1])["Content"]["Location"]
    with tempfile.TemporaryFile() as tmp:
        with urllib.request.urlopen(location, timeout=300) as response:  # nosec B310 - a Lambda layer download URL
            while chunk := response.read(1 << 20):
                tmp.write(chunk)
        tmp.seek(0)
        with zipfile.ZipFile(tmp) as archive:
            names = archive.namelist()
    dists = {
        re.sub(r"[-_.]+", "-", m.group(1)).lower()
        for n in names
        if (m := re.fullmatch(r"python/([^/]+)-[^/-]+\.dist-info/METADATA", n))
    }
    assert not dists & PINNED_ELSEWHERE, sorted(dists & PINNED_ELSEWHERE)
    # A module another distribution adds to one of these directories may stay.
    for package in ("boto3", "botocore", "s3transfer", "strands"):
        assert f"python/{package}/__init__.py" not in names, package
