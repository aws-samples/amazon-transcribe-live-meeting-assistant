# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Acquire, re-token and release ASR MicroVMs for the WebSocket transcriber.

Invoked synchronously by the transcriber task (one MicroVM per meeting):

    {"action": "acquire", "callId": "..."}   -> {"ok", "microvmId", "endpoint", "authToken", "expiresAt"}
    {"action": "token",   "microvmId": "..."} -> {"ok", "authToken", "expiresAt"}
    {"action": "release", "microvmId": "..."} -> {"ok"}

An acquire may also carry "session": the meeting's capture session, which a
rejoined Virtual Participant, and a streaming client continuing a meeting,
give from 2 on (see _token_seed).

The transcriber owns the session and could call the lambda-microvms API itself,
but that API is absent from the AWS SDKs (see microvm_client.py), so the calls
live here in Python where the SigV4 shim already exists, and the task role only
needs lambda:InvokeFunction on this one function.

Soft failures are returned as {"ok": false, "reason": ...} rather than raised so
the transcriber can log a real reason and fall back to Amazon Transcribe for the
meeting instead of losing the transcript.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import boto3

from microvm_client import MicrovmClient, MicrovmError

logger = logging.getLogger()
logger.setLevel(getattr(logging, os.environ.get("LOG_LEVEL", "INFO"), logging.INFO))

microvms = MicrovmClient()

ASR_PORT = 8080
# CreateMicrovmAuthToken rejects anything above 60 minutes ("ExpirationMinutes
# 180 exceeded max allowed of 60"), so this is clamped rather than trusted. A
# meeting outliving its token is fine: the token authorizes the WebSocket
# upgrade, and a reconnect mints a fresh one through the "token" action.
MAX_TOKEN_TTL_MINUTES = 60
TOKEN_TTL_MINUTES = min(
    int(os.environ.get("TOKEN_TTL_MINUTES", str(MAX_TOKEN_TTL_MINUTES))),
    MAX_TOKEN_TTL_MINUTES,
)
MAX_MEETING_SECONDS = min(int(os.environ.get("MAX_MEETING_SECONDS", "14400")), 28800)
ACQUIRE_TIMEOUT_SECONDS = int(os.environ.get("ACQUIRE_TIMEOUT_SECONDS", "240"))
ACQUIRE_ATTEMPTS = 2
RETRY_MIN_REMAINING_SECONDS = 60
POLL_INTERVAL_SECONDS = 2
# The image's MinimumMemoryInMiB, reported back on acquire. Zero (unset) leaves
# it out of the response.
try:
    MICROVM_MEMORY_MIB = int(os.environ.get("MICROVM_MEMORY_MIB", "0"))
except ValueError:
    MICROVM_MEMORY_MIB = 0

_REGION = os.environ.get("AWS_REGION", "us-east-1")
# The partition (aws, aws-us-gov, aws-cn) comes from the Region, so the ARN is
# valid wherever the function runs.
_PARTITION = boto3.session.Session().get_partition_for_region(_REGION)
_CONNECTOR = "arn:{}:lambda:{}:aws:network-connector:aws-network-connector:{}"
INGRESS_CONNECTOR = _CONNECTOR.format(_PARTITION, _REGION, "ALL_INGRESS")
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


def _client_token(call_id: str) -> str:
    return hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:32]


def _session_of(value: object) -> int:
    """The meeting's capture session an acquire is for: absent, or below 2, is the first."""
    if isinstance(value, bool):
        return 1
    try:
        return max(int(value), 1)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 1


def _token_seed(call_id: str, session: int, attempt: int) -> str:
    """What the RunMicrovm client token is derived from.

    RunMicrovm is idempotent on its token, so a repeated acquire for the same
    meeting gets the MicroVM already started for it. A rejoined Virtual
    Participant (docs/virtual-participant.md#rejoin), or a streaming client
    continuing a meeting (docs/desktop-capture-app.md#continue-an-existing-meeting),
    captures a later session of the same meeting, whose MicroVM must be a new
    one, so its sessions from 2 on seed the token with the session. The first
    session, which names none, keeps the meeting's token. A retry after a
    MicroVM ended starts from a fresh one.
    """
    seed = call_id if session <= 1 else f"{call_id}#s{session}"
    return seed if attempt == 0 else f"{seed}#{uuid.uuid4().hex}"


def _mint_token(microvm_id: str) -> dict:
    response = microvms.create_microvm_auth_token(
        microvm_identifier=microvm_id,
        expiration_in_minutes=TOKEN_TTL_MINUTES,
        allowed_ports=[{"port": ASR_PORT}],
    )
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=TOKEN_TTL_MINUTES)
    return {
        "authToken": response["authToken"]["X-aws-proxy-auth"],
        "expiresAt": expires_at.isoformat().replace("+00:00", "Z"),
    }


def _acquire(call_id: str, session: int = 1) -> dict:
    if not call_id:
        return {"ok": False, "reason": "callId is required to acquire an ASR MicroVM"}
    deadline = time.time() + ACQUIRE_TIMEOUT_SECONDS
    outcome: dict = {}
    for attempt in range(ACQUIRE_ATTEMPTS):
        outcome = _start_microvm(call_id, attempt, deadline, session)
        remaining = deadline - time.time()
        if outcome.get("ok") or not outcome.get("retryable") or remaining < RETRY_MIN_REMAINING_SECONDS:
            break
        logger.warning(
            "ASR MicroVM %s ended in state %s (%s); starting another",
            outcome.get("microvmId"),
            outcome.get("state"),
            outcome.get("stateReason") or "no reason given",
        )
    outcome.pop("retryable", None)
    return outcome


def _start_microvm(call_id: str, attempt: int, deadline: float, session: int = 1) -> dict:
    token_seed = _token_seed(call_id, session, attempt)
    try:
        response = microvms.run_microvm(
            imageIdentifier=os.environ["MICROVM_IMAGE_ARN"],
            executionRoleArn=os.environ["EXECUTION_ROLE_ARN"],
            ingressNetworkConnectors=[INGRESS_CONNECTOR],
            egressNetworkConnectors=[EGRESS_CONNECTOR],
            # Auto-suspend would stop transcribing mid-meeting, so idling is
            # allowed for the whole meeting and never suspended.
            idlePolicy={
                "autoResumeEnabled": False,
                "maxIdleDurationSeconds": MAX_MEETING_SECONDS,
                "suspendedDurationSeconds": 0,
            },
            maximumDurationInSeconds=MAX_MEETING_SECONDS,
            logging=_logging_config(),
            clientToken=_client_token(token_seed),
        )
    except MicrovmError as exc:
        logger.error("RunMicrovm failed: %s", exc)
        return {"ok": False, "reason": f"RunMicrovm failed: {exc}"}
    except Exception as exc:  # noqa: BLE001 - the transcriber falls back on any reason
        logger.exception("RunMicrovm failed")
        return {"ok": False, "reason": f"RunMicrovm failed: {exc}"}
    microvm_id = response["microvmId"]
    endpoint = response.get("endpoint", "")
    state = response.get("state", "PENDING")
    state_reason = response.get("stateReason", "")
    logger.info(
        "Started ASR MicroVM %s state=%s endpoint=%s attempt=%d",
        microvm_id, state, endpoint, attempt + 1,
    )
    while state in ("PENDING", "STARTING") and time.time() < deadline:
        time.sleep(POLL_INTERVAL_SECONDS)
        try:
            record = microvms.get_microvm(microvm_id)
            state = record.get("state", state)
            state_reason = record.get("stateReason", state_reason)
        except MicrovmError as exc:
            logger.warning("GetMicrovm failed while waiting: %s", exc)
    if state != "RUNNING":
        _release(microvm_id)
        detail = f"state={state}" + (f", {state_reason}" if state_reason else "")
        return {
            "ok": False,
            "reason": f"ASR MicroVM did not reach RUNNING ({detail})",
            "microvmId": microvm_id,
            "state": state,
            "stateReason": state_reason,
            "retryable": state == "TERMINATED",
        }
    if not endpoint:
        try:
            endpoint = microvms.get_microvm(microvm_id).get("endpoint", "")
        except MicrovmError as exc:
            logger.warning("Could not read the MicroVM endpoint: %s", exc)

    if not endpoint:
        _release(microvm_id)
        return {"ok": False, "reason": "ASR MicroVM has no endpoint"}

    try:
        token = _mint_token(microvm_id)
    except (MicrovmError, KeyError) as exc:
        logger.error("Could not mint an auth token for %s: %s", microvm_id, exc)
        _release(microvm_id)
        return {"ok": False, "reason": f"CreateMicrovmAuthToken failed: {exc}"}

    result = {
        "ok": True,
        "reason": "",
        "microvmId": microvm_id,
        "endpoint": endpoint,
        "port": ASR_PORT,
        **token,
    }
    # The size the image was built at, so the caller can meter the MicroVM's
    # lifetime for the meeting cost estimate without knowing the bundle.
    if MICROVM_MEMORY_MIB > 0:
        result["memoryMiB"] = MICROVM_MEMORY_MIB
    return result


def _release(microvm_id: str) -> dict:
    if not microvm_id:
        return {"ok": False, "reason": "microvmId is required to release an ASR MicroVM"}
    try:
        state = microvms.terminate_microvm(microvm_id).get("state", "")
        logger.info("Terminated ASR MicroVM %s state=%s", microvm_id, state)
        return {"ok": True, "reason": "", "microvmId": microvm_id, "state": state}
    except MicrovmError as exc:
        # A MicroVM that is already gone is a successful release.
        if exc.status == 404:
            logger.info("ASR MicroVM %s is already gone", microvm_id)
            return {"ok": True, "reason": "already terminated", "microvmId": microvm_id}
        logger.error("TerminateMicrovm failed for %s: %s", microvm_id, exc)
        return {"ok": False, "reason": f"TerminateMicrovm failed: {exc}"}


def lambda_handler(event, context):
    action = (event or {}).get("action", "")
    logger.info("ASR launcher action=%s", action)

    if action == "acquire":
        return _acquire(str(event.get("callId", "")), _session_of(event.get("session")))
    if action == "release":
        return _release(str(event.get("microvmId", "")))
    if action == "token":
        microvm_id = str(event.get("microvmId", ""))
        if not microvm_id:
            return {"ok": False, "reason": "microvmId is required to mint a token"}
        try:
            return {"ok": True, "reason": "", "microvmId": microvm_id, **_mint_token(microvm_id)}
        except (MicrovmError, KeyError) as exc:
            logger.error("Could not mint an auth token for %s: %s", microvm_id, exc)
            return {"ok": False, "reason": f"CreateMicrovmAuthToken failed: {exc}"}

    return {"ok": False, "reason": f"unknown action {action!r}"}
