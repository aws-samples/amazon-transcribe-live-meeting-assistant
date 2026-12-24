# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""CodeBuild Starter Lambda Function

Starts a CodeBuild build for a ``Custom::CodeBuildRun`` resource and polls it until
it ends. A resource with ``McpLayer`` properties (the AI stack's
``MCPLayerCodeBuildRun``) first asks :func:`mcp_layer.decide` whether the build is
needed; when it is not, the resource completes at once, without starting a build or
waiting for crhelper's first poll.
"""

import logging
import time
from os import getenv

import boto3
import mcp_layer
from botocore.config import Config as BotoCoreConfig
from crhelper import CfnResource

LOGGER = logging.getLogger(__name__)
LOG_LEVEL = getenv("LOG_LEVEL", "INFO")
HELPER = CfnResource(
    json_logging=True,
    log_level=LOG_LEVEL,
)
# Responds at once, without polling: used when no build is started.
NO_BUILD_HELPER = CfnResource(
    json_logging=True,
    log_level=LOG_LEVEL,
)
#: Seconds of the invocation kept for crhelper's own response after the decision.
RESPONSE_RESERVE_SECONDS = 20
#: The event key the decision is handed to NO_BUILD_HELPER's handler under.
DECISION_KEY = "McpLayerDecision"

# global init code goes here so that it can pass failure in case
# of an exception
try:
    # boto3 client
    CLIENT_CONFIG = BotoCoreConfig(
        retries={"mode": "adaptive", "max_attempts": 5},
    )
    CLIENT = boto3.client("codebuild", config=CLIENT_CONFIG)
    DYNAMODB = boto3.client("dynamodb", config=CLIENT_CONFIG)
    LAMBDA = boto3.client("lambda", config=CLIENT_CONFIG)
    SSM = boto3.client("ssm", config=CLIENT_CONFIG)
except Exception as init_exception:  # pylint: disable=broad-except
    HELPER.init_failure(init_exception)
    NO_BUILD_HELPER.init_failure(init_exception)


@HELPER.create
@HELPER.update
def create_or_update(event, _):
    """Create or Update Resource"""
    resource_type = event["ResourceType"]
    resource_properties = event["ResourceProperties"]

    if resource_type == "Custom::CodeBuildRun":
        try:
            project_name = resource_properties["BuildProjectName"]
            response = CLIENT.start_build(projectName=project_name)
            build_id = response["build"]["id"]
            HELPER.Data["build_id"] = build_id
        except Exception as exception:  # pylint: disable=broad-except
            LOGGER.error("failed to start build - exception: %s", exception)
            raise

        return

    raise ValueError(f"invalid resource type: {resource_type}")


@HELPER.poll_create
@HELPER.poll_update
def poll_create_or_update(event, _):
    """Create or Update Poller"""
    resource_type = event["ResourceType"]
    helper_data = event["CrHelperData"]

    if resource_type == "Custom::CodeBuildRun":
        try:
            build_id = helper_data["build_id"]
            response = CLIENT.batch_get_builds(ids=[build_id])
            LOGGER.info(response)

            builds = response["builds"]
            if not builds:
                raise RuntimeError("could not find build")

            build = builds[0]
            build_status = build["buildStatus"]
            LOGGER.info("build status: [%s]", build_status)

            if build_status == "SUCCEEDED":
                LOGGER.info("returning True")
                return True

            if build_status == "IN_PROGRESS":
                LOGGER.info("returning None")
                return None

            raise RuntimeError(f"build did not complete - status: [{build_status}]")

        except Exception as exception:  # pylint: disable=broad-except
            LOGGER.error("build poller - exception: %s", exception)
            raise

    raise RuntimeError(f"Invalid resource type: {resource_type}")


@HELPER.delete
def delete_no_op(event, _):
    """Delete Resource"""
    LOGGER.info("delete event ignored: %s", event)


@NO_BUILD_HELPER.create
@NO_BUILD_HELPER.update
def no_build(event, _):
    """Complete without a build: what the decision found is the resource's data."""
    NO_BUILD_HELPER.Data["Action"] = event.get(DECISION_KEY, "skip")


def mcp_layer_decision(event, deadline=None):
    """The MCP layer decision for this request, or ``None`` when there is none to make."""
    if event.get("RequestType") not in ("Create", "Update") or "CrHelperPoll" in event:
        return None
    if event.get("ResourceType") != "Custom::CodeBuildRun":
        return None
    properties = (event.get("ResourceProperties") or {}).get("McpLayer")
    if not properties:
        return None
    decision = mcp_layer.decide(
        properties, DYNAMODB, LAMBDA, LOGGER.warning, deadline, ssm_client=SSM
    )
    LOGGER.info("MCP layer: %s (%s)", decision.action, decision.reason)
    return decision


def needs_build(event, deadline=None) -> bool:
    """False when this request is an MCP layer run whose build is not needed."""
    decision = mcp_layer_decision(event, deadline)
    if decision is None or decision.action == "build":
        return True
    event[DECISION_KEY] = decision.action
    return False


def handler(event, context):
    """Lambda Handler"""
    deadline = None
    if context is not None:
        remaining = context.get_remaining_time_in_millis() / 1000
        deadline = time.monotonic() + remaining - RESPONSE_RESERVE_SECONDS
    try:
        build = needs_build(event, deadline)
    except Exception as exception:  # pylint: disable=broad-except
        # Includes clients that failed to initialise; HELPER reports that failure.
        LOGGER.warning("MCP layer decision failed, so building: %r", exception)
        build = True
    if build:
        HELPER(event, context)
    else:
        NO_BUILD_HELPER(event, context)
