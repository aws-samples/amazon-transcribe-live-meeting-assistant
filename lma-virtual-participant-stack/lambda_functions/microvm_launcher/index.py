# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Launch one Lambda MicroVM per Virtual Participant meeting.

Invoked two ways:
  - by the VP scheduler state machine (immediate "start now" meetings),
    with the state machine's {apiInfo, data} payload;
  - by EventBridge Scheduler for meetings booked in advance, with a
    flat payload of the same per-meeting fields.

Per-meeting config CANNOT be passed as environment variables: MicroVM
image env vars are baked into the image and shared by every MicroVM
launched from it. It goes in runHookPayload instead, which the
container's /run hook applies before starting the VP app.

Returns {"ok": bool, "reason": str, ...} rather than raising for soft
failures, so the state machine can route them to MarkVPFailed and show
the user a real reason (mirroring how CheckRunTaskFailures inspects
the ECS RunTask result).
"""

import json
import logging
import os
import time

import boto3

from microvm_client import MicrovmClient, MicrovmError

logger = logging.getLogger()
logger.setLevel(getattr(logging, os.environ.get("LOG_LEVEL", "INFO")))

# Not boto3.client("lambda-microvms"): the Lambda runtime's bundled botocore has
# no service model for that service (UnknownServiceError). See microvm_client.py.
microvms = MicrovmClient()
dynamodb = boto3.client("dynamodb")

# Must stay in sync with PER_MEETING_KEYS in the container's
# src/launch-mode.ts. Anything not listed here is ignored by the
# container, so adding a value needs a change in both places. The meeting
# password is not staged: the VP reads it from its record at startup, so a
# meetingPassword in the event is not forwarded.
FIELD_MAP = {
    "VIRTUAL_PARTICIPANT_ID": ("virtualParticipantId", "id"),
    "MEETING_PLATFORM": ("meetingPlatform",),
    # NOTE the capital D in "meetingID": that is what the scheduler state machine
    # and EventBridge Scheduler send ($.data.meetingID). The DynamoDB-stream
    # scheduler path uses "meetingId", so accept both — a live join failed with an
    # EMPTY meeting id (and a misleading "Invalid meeting ID" from Zoom) because
    # only the lowercase spelling was checked.
    "MEETING_ID": ("meetingID", "meetingId"),
    "MEETING_NAME": ("meetingName",),
    "MEETING_TIME": ("meetingTime",),
    "LMA_USER": ("userName", "owner"),
    "LMA_USER_SUB": ("userSub",),
    "USER_ACCESS_TOKEN": ("accessToken",),
    # NOTE: 'rereshToken' is the existing (misspelled) key used by the
    # state machine and the UI. Accept both so this keeps working if
    # the typo is ever fixed.
    "USER_REFRESH_TOKEN": ("rereshToken", "refreshToken"),
    "USER_ID_TOKEN": ("idToken",),
    "ZOOM_CREDENTIALS_SECRET_NAME": ("zoomCredentialsSecretName",),
    "ENABLE_VIDEO_RECORDING": ("enableVideoRecording",),
}

# The container environment variables supplied by the task definition's Secrets
# entries (see _integration_secrets), enumerated so that SECRET_KEYS covers
# them and the launcher's logging redacts them.
#
# Kept in step with the Secrets list on TaskDefinition in template.yaml and with
# SECRET_KEYS in the container's src/launch-mode.ts.
INTEGRATION_SECRET_NAMES = (
    "ZOOM_MEETING_SDK_CLIENT_SECRET",
    "ACS_CONNECTION_STRING",
    "ELEVENLABS_API_KEY",
    "SIMLI_API_KEY",
)

# What _redact replaces with a length. _redact is currently applied only to the
# per-meeting config, which can hold only FIELD_MAP keys, so the integration
# names below are not reached today; they are here so that redaction already
# covers them if _redact is ever applied to the merged payload_config, which is
# where they live.
SECRET_KEYS = {
    "USER_ACCESS_TOKEN",
    "USER_ID_TOKEN",
    "USER_REFRESH_TOKEN",
    # Not a FIELD_MAP key: the VP reads its meeting password from its record at
    # startup. Kept so redaction still covers the name wherever it is logged.
    "MEETING_PASSWORD",
    *INTEGRATION_SECRET_NAMES,
}

# The AWS developer guide says runHookPayload allows 16 KB, but the SERVICE
# enforces 4096 (see RunMicrovmRequestRunHookPayloadString in the
# lambda-microvms service model: {"max": 4096}). A live launch failed with
# "Value at 'runHookPayload' failed to satisfy constraint: Member must have
# length less than or equal to 4096".
#
# 4096 is not enough: three Cognito JWTs alone are ~3.6 KB, so the per-meeting
# values alone measured 4086 bytes with no room for the ~3.7 KB of static stack
# config. So the payload carries only a POINTER — the vpId — and the container
# reads the full configuration from the VP task registry, which the launcher
# writes first. The registry is KMS-encrypted and TTL'd, and the container
# already reads it for the MicroVM endpoint.
RUN_HOOK_PAYLOAD_MAX_BYTES = 4096

# Static, per-stack configuration (GraphQL endpoint, S3 buckets, Transcribe
# settings, voice-assistant config, ...) that the ECS task definition supplies as
# ~60 container environment variables.
#
# These CANNOT be MicroVM image environment variables:
#   - the image caps at 50, and 60 are needed;
#   - they are per-stack values, so baking them into the image would force a full
#     image rebuild (minutes) on every parameter change.
#
# So they travel in runHookPayload alongside the per-meeting values. Measured at
# ~3.7 KB for a real stack, leaving room for the three Cognito JWTs inside the
# 16 KB limit. STATIC_CONFIG_JSON is populated from the CloudFormation template,
# which is where these values already live.
# Read from the ECS task definition rather than duplicating ~60 values into this
# Lambda's environment: the task definition is where they already live, so there
# is exactly one source of truth and no drift when a stack parameter changes.
# (The task definition is created under MICROVM too — it is unused for running
# tasks, but it carries the resolved configuration.)
#
# The DEFINITION is what is cached, not the configuration derived from it. A
# registered task definition revision is immutable and a stack update that
# changes it replaces this Lambda too, so one DescribeTaskDefinition per
# execution environment is enough. What its Secrets entries POINT AT is a
# different matter and is resolved per launch -- see _integration_secrets.
_CONTAINER_DEFINITION_CACHE: dict | None = None


def _container_definition() -> dict:
    """The VP container definition from the ECS task definition, or {}.

    A failed read is not cached, so the next launch tries again rather than
    inheriting an empty configuration for the life of this instance.
    """
    global _CONTAINER_DEFINITION_CACHE
    if _CONTAINER_DEFINITION_CACHE is not None:
        return _CONTAINER_DEFINITION_CACHE

    task_definition = os.environ.get("TASK_DEFINITION_ARN", "")
    if not task_definition:
        logger.warning("TASK_DEFINITION_ARN not set - no static config available")
        return {}

    try:
        described = boto3.client("ecs").describe_task_definition(
            taskDefinition=task_definition
        )
        containers = described["taskDefinition"]["containerDefinitions"]
    except Exception:  # noqa: BLE001 - degrade rather than fail the meeting
        logger.exception("Could not read the task definition")
        return {}

    _CONTAINER_DEFINITION_CACHE = containers[0] if containers else {}
    return _CONTAINER_DEFINITION_CACHE


def _integration_secrets(container: dict) -> dict:
    """Resolve the container definition's Secrets entries to their values.

    On the ECS launch types the ECS agent does this with the task execution
    role, which is why third-party credentials are named by secret ARN on the
    task definition rather than carried in its environment. A MicroVM has no
    ECS agent, so the launcher performs the same resolution and the container
    goes on reading the same environment variable names on both paths.

    Called on every launch, and deliberately not cached alongside the static
    config: a secret holds its current version, which changes whenever an
    operator rotates the credential and without any stack update. Reading it
    per launch is what lets the next meeting to start use a rotated value. The
    cost is up to four GetSecretValue calls against a RunMicrovm plus the wait
    for RUNNING.

    One failed secret is skipped rather than failing the meeting: the container
    reports the feature that needed it as unavailable, which is a far more
    legible outcome than a VP that never joins.
    """
    entries = container.get("secrets") or []
    if not entries:
        return {}

    resolved = {}
    secretsmanager = boto3.client("secretsmanager")
    for entry in entries:
        name = entry.get("name")
        arn = entry.get("valueFrom")
        if not name or not arn:
            continue
        try:
            value = secretsmanager.get_secret_value(SecretId=arn).get("SecretString")
        except Exception:  # noqa: BLE001 - one unavailable integration, not a dead meeting
            # Neither the entry's name nor its ARN is interpolated into the
            # message: nothing read out of the Secrets entry reaches a log
            # record. Which read failed is still identifiable -- the logged
            # traceback carries the API error, which names the resource -- and
            # the summary below gives the count.
            logger.exception("Could not read a secret named by the task definition")
            continue
        if value:
            resolved[name] = value
    logger.info("Resolved %d of %d integration secrets", len(resolved), len(entries))
    return resolved


def _static_config(container: dict) -> dict:
    """Static per-stack config, from the container definition's environment.

    These are task-definition values: the GraphQL endpoint, the bucket and
    table names, the Transcribe and voice-assistant settings. They change only
    on a stack update, which replaces this Lambda anyway, so the definition
    they come from is read once per execution environment (see
    _container_definition) and this derivation is a dict comprehension over it.
    """
    env = container.get("environment") or []
    # Per-meeting values are supplied per launch and must not be frozen here.
    config = {
        item["name"]: item["value"]
        for item in env
        if item["name"] not in FIELD_MAP and item.get("value")
    }
    logger.info("Loaded %d static config values from the task definition", len(config))
    return config

# Meetings can run long, but a MicroVM's hard ceiling is 8 hours.
MAX_DURATION_SECONDS = 28800

# ALL_INGRESS is Lambda-managed and exposes the VM's ports via its dedicated
# HTTPS endpoint (needed for noVNC on 5901), so its ARN is well-known.
_REGION = os.environ.get("AWS_REGION", "us-east-1")
# The partition (aws, aws-us-gov, aws-cn) comes from the Region, so the ARN is
# valid wherever the function runs.
_PARTITION = boto3.session.Session().get_partition_for_region(_REGION)
_CONNECTOR = "arn:{}:lambda:{}:aws:network-connector:aws-network-connector:{}"
INGRESS_CONNECTOR = _CONNECTOR.format(_PARTITION, _REGION, "ALL_INGRESS")

# Egress goes through a customer-owned VPC connector so the VP leaves via the
# VPC's NAT Elastic IP -- the same source address the ECS launch types use, which
# matters because meeting platforms score source-IP reputation.
#
# Read from the environment rather than constructed: the connector ARN embeds a
# service-generated id (network-connector:nc-<uuid>), not its Name. Falls back to
# the Lambda-managed pool so a partially-updated stack still launches rather than
# failing the meeting outright.
EGRESS_CONNECTOR = os.environ.get("EGRESS_CONNECTOR_ARN") or _CONNECTOR.format(
    _PARTITION, _REGION, "INTERNET_EGRESS"
)


def _logging_config() -> dict | None:
    """The RunMicrovm `logging` member naming the stack's MicroVM log group.

    The image's Logging setting governs only its build, snapshot and validate
    output. A running MicroVM's own output goes wherever RunMicrovm says, and
    when RunMicrovm says nothing the service writes it to a group it creates
    itself, named after the image, with no expiry and no customer-managed key.

    None (the member omitted, the service default) only when the variable is
    unset, so a mis-set environment loses log placement rather than the meeting.
    """
    log_group = os.environ.get("MICROVM_LOG_GROUP_NAME")
    if not log_group:
        logger.warning("MICROVM_LOG_GROUP_NAME is not set; the service will pick the log group")
        return None
    return {"cloudWatch": {"logGroup": log_group}}


# A meeting ID can be a join link, which can carry the meeting password in its
# query string; only its host is logged.
LINK_KEYS = {"MEETING_ID"}


def _loggable(key, value):
    if key in SECRET_KEYS:
        return f"<redacted:{len(value)}>"
    if key in LINK_KEYS and "://" in value:
        host = value.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0]
        return f"<link:{host.rsplit('@', 1)[-1]}>"
    return value


def _redact(config):
    return {k: _loggable(k, v) for k, v in config.items()}


def _extract(payload):
    """Pull per-meeting fields out of either payload shape."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    config = {}
    for env_key, candidates in FIELD_MAP.items():
        for candidate in candidates:
            value = data.get(candidate)
            if value not in (None, ""):
                config[env_key] = (
                    str(value).lower() if isinstance(value, bool) else str(value)
                )
                break
    return config


def _client_token(payload, vp_id: str) -> str:
    """RunMicrovm's idempotency token for this launch.

    The VP's id, so a retried invocation of one launch cannot start a second
    MicroVM. A rejoin (docs/virtual-participant.md#rejoin) is a further launch of
    the same VP, and passes a `launchToken` of its own; with the VP's id again,
    RunMicrovm would answer with the first launch's MicroVM.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    data = data if isinstance(data, dict) else (payload if isinstance(payload, dict) else {})
    token = data.get("launchToken")
    return token if isinstance(token, str) and token.strip() else vp_id


def _write_config_to_registry(vp_id: str, config: dict) -> bool:
    """Stage the VP's full configuration in the task registry.

    Written BEFORE RunMicrovm so it is present when the container's /run hook
    fires. The registry table is KMS-encrypted and TTL'd, which matters because
    the config includes three Cognito JWTs, the meeting password, and the
    integration credentials resolved by _integration_secrets (the ElevenLabs
    and Simli API keys, the Zoom Meeting SDK client secret and the ACS
    connection string, for whichever of those the deployment configured). This
    is how a MicroVM is given values that the ECS agent sets directly in the
    container on the other launch types -- see
    docs/infrastructure-and-security.md#integration-credentials.
    """
    try:
        dynamodb.update_item(
            TableName=os.environ["VP_TASK_REGISTRY_TABLE_NAME"],
            Key={"vpId": {"S": vp_id}},
            UpdateExpression="SET vpConfig = :c, configStagedAt = :t, expiresAt = :x",
            ExpressionAttributeValues={
                ":c": {"S": json.dumps(config)},
                ":t": {"S": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                ":x": {"N": str(int(time.time()) + MAX_DURATION_SECONDS + 3600)},
            },
        )
        logger.info("Staged %d config values for VP %s", len(config), vp_id)
        return True
    except Exception:  # noqa: BLE001 - reported to the UI by the caller
        logger.exception("Could not stage VP config in the registry")
        return False

def lambda_handler(event, context):
    logger.info("MicroVM launcher invoked")
    config = _extract(event if isinstance(event, dict) else {})
    logger.info("Per-meeting config: %s", json.dumps(_redact(config)))

    vp_id = config.get("VIRTUAL_PARTICIPANT_ID")
    if not vp_id:
        # Without this we cannot report status back to the UI at all.
        return {"ok": False, "reason": "no virtualParticipantId in payload"}

    # Static stack config first so per-meeting values win on any collision.
    #
    # The integration credentials sit between the two. They come from the same
    # task definition as the static config, but their values are read on every
    # launch rather than once per execution environment, so the next meeting to
    # start uses the current version of each secret.
    container = _container_definition()
    payload_config = {
        **_static_config(container),
        **_integration_secrets(container),
        **config,
    }

    # Stash the full configuration in the registry BEFORE starting the MicroVM,
    # so it is already there when the container's /run hook fires and reads it.
    if not _write_config_to_registry(vp_id, payload_config):
        return {"ok": False, "reason": "could not stage VP config in the registry"}

    # The payload itself carries only a pointer (see RUN_HOOK_PAYLOAD_MAX_BYTES).
    run_hook_payload = json.dumps({"VIRTUAL_PARTICIPANT_ID": vp_id})
    size = len(run_hook_payload.encode("utf-8"))
    if size > RUN_HOOK_PAYLOAD_MAX_BYTES:
        return {
            "ok": False,
            "reason": (
                f"runHookPayload is {size} bytes, over the "
                f"{RUN_HOOK_PAYLOAD_MAX_BYTES}-byte limit"
            ),
        }

    try:
        response = microvms.run_microvm(
            imageIdentifier=os.environ["MICROVM_IMAGE_ARN"],
            executionRoleArn=os.environ["EXECUTION_ROLE_ARN"],
            # Ingress is required for the noVNC viewer to reach this
            # VM at all: without a connector the endpoint exists but
            # forwards nothing. Access is still gated by the
            # port-scoped auth token the UI has to mint.
            ingressNetworkConnectors=[INGRESS_CONNECTOR],
            egressNetworkConnectors=[EGRESS_CONNECTOR],
            # Auto-suspend is deliberately DISABLED: a suspended VP
            # stops capturing audio, so it would silently miss meeting
            # content. The VP runs to completion and is terminated when
            # the meeting ends.
            idlePolicy={
                "autoResumeEnabled": False,
                "maxIdleDurationSeconds": MAX_DURATION_SECONDS,
                "suspendedDurationSeconds": 0,
            },
            maximumDurationInSeconds=MAX_DURATION_SECONDS,
            logging=_logging_config(),
            runHookPayload=run_hook_payload,
            clientToken=_client_token(event, vp_id),
        )
    except MicrovmError as exc:
        # Quota exhaustion arrives as a 402/429 from the API; surface whatever
        # the service said so the UI shows a real reason rather than "failed".
        logger.error("RunMicrovm failed: %s", exc)
        return {"ok": False, "reason": f"RunMicrovm failed: {exc}"}
    except Exception as exc:  # noqa: BLE001 - surface any reason to the UI
        logger.exception("RunMicrovm failed")
        return {"ok": False, "reason": f"RunMicrovm failed: {exc}"}

    microvm_id = response["microvmId"]
    endpoint = response.get("endpoint", "")
    logger.info("Started MicroVM %s endpoint=%s", microvm_id, endpoint)

    # Wait for RUNNING so a failure to start is reported now, while the
    # state machine can still mark the VP failed, rather than leaving
    # the UI waiting on a VP that never boots.
    #
    # Nothing below here may raise: RunMicrovm has already succeeded, and
    # EventBridge Scheduler invokes this function ASYNCHRONOUSLY for scheduled
    # meetings, so an unhandled exception hands the event back to Lambda's
    # default async retry (2 more attempts, minutes apart) and can put a second
    # and third bot in the same meeting. A transient GetMicrovm throttle or 5xx
    # is therefore swallowed and simply retried until the deadline.
    state = response.get("state", "PENDING")
    deadline = time.time() + 120
    while state in ("PENDING", "STARTING") and time.time() < deadline:
        time.sleep(2)
        try:
            state = microvms.get_microvm(microvm_id).get("state", state)
        except Exception:  # noqa: BLE001 - see above; keep polling
            logger.warning("GetMicrovm %s failed; retrying", microvm_id, exc_info=True)

    if state != "RUNNING":
        logger.error("MicroVM %s did not reach RUNNING (state=%s)", microvm_id, state)
        try:
            microvms.terminate_microvm(microvm_id)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            logger.warning("Could not terminate %s", microvm_id)
        return {
            "ok": False,
            "reason": f"MicroVM state={state}",
            "microvmId": microvm_id,
        }

    # Publish the endpoint so the UI's VNC viewer can reach this VM.
    # Under ECS the container self-registers with an ALB; here the
    # launcher already knows the address, so it records it instead.
    try:
        dynamodb.update_item(
            TableName=os.environ["VP_TASK_REGISTRY_TABLE_NAME"],
            Key={"vpId": {"S": vp_id}},
            UpdateExpression=(
                "SET microvmId = :m, vncEndpoint = :e, launchType = :l, "
                "createdAt = :c, expiresAt = :x"
            ),
            ExpressionAttributeValues={
                ":m": {"S": microvm_id},
                ":e": {"S": f"wss://{endpoint}" if endpoint else ""},
                ":l": {"S": "MICROVM"},
                ":c": {"S": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                ":x": {"N": str(int(time.time()) + MAX_DURATION_SECONDS + 3600)},
            },
        )
    except Exception:  # noqa: BLE001 - the VM is up; don't fail the meeting
        logger.exception("Could not write MicroVM endpoint to the registry")

    return {
        "ok": True,
        "reason": "",
        "microvmId": microvm_id,
        "endpoint": endpoint,
        "virtualParticipantId": vp_id,
    }
