# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Transcribe API Mutation Processor"""

import asyncio
import hashlib
import json
import math
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from os import getenv
from statistics import fmean
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Callable,
    Coroutine,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Pattern,
    Tuple,
)

# third-party imports from Lambda layer
import boto3

# Meeting Started, Meeting Ended and Summary Ready, published to the stack's
# meeting event bus (docs/meeting-events.md). Never raises.
import meeting_event_publisher  # noqa: E402
import participant_list_requests  # noqa: E402

# custom utils/helpers imports from Lambda layer
# pylint: disable=import-error
from appsync_utils import execute_gql_query_with_retries

# Validation of ADD_CHAT_ATTACHMENT and ADD_VIDEO_KEYFRAME, AWS-free for the
# same reason as pure.py below.
from attachment_input import AttachmentEventError, build_attachment_input  # noqa: E402
from aws_lambda_powertools import Logger
from botocore.config import Config as BotoCoreConfig
from eventprocessor_utils import (
    get_meeting_ttl,
    get_owner_from_jwt,
    get_transcription_ttl,
    normalize_transcript_segments,
    transform_segment_to_add_sentiment,
)
from gql.client import AsyncClientSession as AppsyncAsyncClientSession
from gql.dsl import DSLMutation, DSLQuery, DSLSchema, dsl_gql
from graphql.language.printer import print_ast
from graphql_helpers import (
    call_fields,
    describe_exception,
    graphql_error_messages,
    optional_graphql_field,
    require_graphql_field,
    traceback_frames,
    transcript_segment_fields,
    transcript_segment_sentiment_fields,
    video_keyframe_fields,
)
from keyframe_input import KeyframeEventError, build_keyframe_input  # noqa: E402
from lma_channels import canonical_channel, is_speech_channel  # noqa: E402
from lma_config import (  # noqa: E402
    MEETING_AGENDA,
    MEETING_ASSIST,
    MEETING_PROCESSING,
    TRANSCRIPTION,
    read_setting,
    shipped_setting_defaults,
)
from metrics_utils import catalogue as metric_names
from metrics_utils.emf import METRICS

# The AWS-free computation, split out so it can be tested without importing this
# module (which needs aiohttp, powertools and the layer on the path). See pure.py.
from pure import (  # noqa: E402
    GUIDANCE_DEFAULT_MIN_SEGMENTS,
    QUEUE_FOLLOW_UP,
    QUEUE_RUN,
    START_EVENT_TYPES,
    WHITEBOARD_DEFAULT_MIN_SEGMENTS,
    WHITEBOARD_PLAYBOOK_MIN_SEGMENTS,
    ChannelType,
    RunGate,
    Sentiment,
    SentimentByPeriodEntry,
    SentimentEntry,
    SentimentPerChannel,
    SharedGateStep,
    agenda_derivation_due,
    apply_meeting_access,
    capture_context_fields,
    forget_language,
    get_sentiment_per_quarter,
    guidance_settings,
    language_to_record,
    live_run_gate,
    meeting_owner,
    min_segments_setting,
    normalize_event_keys,
    segment_analyses,
    session_number_of,
    shared_gate_step,
    transcription_pause_state,
    whiteboard_interval,
    whiteboard_settings,
)

# pylint: enable=import-error
if TYPE_CHECKING:
    from boto3 import Session as Boto3Session
    from mypy_boto3_lambda.client import LambdaClient
    from mypy_boto3_lambda.type_defs import InvocationResponseTypeDef
else:
    LambdaClient = object
    InvocationResponseTypeDef = object
    Boto3Session = object

IS_SENTIMENT_ANALYSIS_ENABLED = getenv("IS_SENTIMENT_ANALYSIS_ENABLED", "true").lower() == "true"

BOTO3_SESSION: Boto3Session = boto3.Session()
CLIENT_CONFIG = BotoCoreConfig(
    retries={"mode": "adaptive", "max_attempts": 3},
)
TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN = getenv("TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN", "")

START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN = getenv("START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN", "")
POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN = getenv(
    "POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN", ""
)

ASYNC_TRANSCRIPT_SUMMARY_ORCHESTRATOR_ARN = getenv("ASYNC_TRANSCRIPT_SUMMARY_ORCHESTRATOR_ARN", "")
SPEAKER_NAME_RESOLVER_ARN = getenv("SPEAKER_NAME_RESOLVER_ARN", "")
# Deletes a meeting's transcript once it is summarized, when the Retention
# section says to; told when each meeting ends and when its summary is stored.
TRANSCRIPT_DELETION_FUNCTION_ARN = getenv("TRANSCRIPT_DELETION_FUNCTION_ARN", "")
# The automatic agenda pass: a meeting with no agenda is read once, about
# agenda_derivation_threshold() seconds in, for an agenda somebody stated. 0
# turns it off. See agenda_deriver.
AGENDA_DERIVER_ARN = getenv("AGENDA_DERIVER_ARN", "")
# Live guidance runs, queued from the finished speech segments of a meeting whose
# GuidanceEnabled is true as live_run_gate decides, at most every intervalSeconds
# per meeting here. See live_guidance_analyzer and docs/live-guidance.md.
LIVE_GUIDANCE_ANALYZER_ARN = getenv("LIVE_GUIDANCE_ANALYZER_ARN", "")
# The assistant's whiteboard runs, queued the same way for a meeting whose
# WhiteboardsEnabled is true, and once more at each meeting's end. See
# meeting_whiteboards and docs/meeting-whiteboards.md.
MEETING_WHITEBOARDS_ARN = getenv("MEETING_WHITEBOARDS_ARN", "")
# Custom vocabulary suggestions, queued once at each meeting's end while
# Amazon Transcribe > Suggest custom vocabulary terms is on. See
# vocabulary_suggestions and docs/transcription-and-translation.md.
VOCABULARY_SUGGESTIONS_ARN = getenv("VOCABULARY_SUGGESTIONS_ARN", "")
# Where each pass's follow-up is made: a one-time EventBridge Scheduler schedule
# an interval ahead, in this group and run as this role, so what was said
# before a pause is read then (live_run_gate). Either empty, none is made.
FOLLOW_UP_SCHEDULE_GROUP = getenv("FOLLOW_UP_SCHEDULE_GROUP", "")
FOLLOW_UP_SCHEDULER_ROLE_ARN = getenv("FOLLOW_UP_SCHEDULER_ROLE_ARN", "")
#: How much later than an interval a follow-up runs (follow_up_schedule).
FOLLOW_UP_SLACK_SECONDS = 5
# Where each meeting's periodic passes are gated, so that every execution
# environment counts the same segments (shared_gate_step): the row ``gate`` in
# each pass's own partition (``gd#<CallId>``, ``wb#<CallId>``), which the
# meeting's deletion removes with the rest. It costs one write per finished
# speech segment for each pass on, and a second when a run or a follow-up is
# queued. Empty, each environment gates on its own (live_run_gate).
LIVE_PASS_GATE_TABLE_NAME = getenv("LIVE_PASS_GATE_TABLE_NAME", "")
LIVE_PASS_GATE_SK = "gate"  # nosec B105 - a DynamoDB sort-key value, not a credential
GUIDANCE_GATE_PREFIX = "gd#"
WHITEBOARD_GATE_PREFIX = "wb#"
#: How long a gate row outlives the meeting's last finished speech segment.
LIVE_PASS_GATE_TTL_SECONDS = 2 * 24 * 60 * 60
#: The runs queued while a batch is processed, invoked once its segments are
#: stored (queue_pending_live_runs): a run invoked as soon as the segment that
#: makes up the number is counted reads the table before that segment, and the
#: others processed with it, are in it, finds too few, and makes no model call.
PENDING_LIVE_RUNS: List[Tuple[Callable[[str], None], str]] = []
# Reads the text of each key frame, once, after it is stored. See
# keyframe_text_extractor.
KEYFRAME_TEXT_EXTRACTOR_ARN = getenv("KEYFRAME_TEXT_EXTRACTOR_ARN", "")
# Gives each stored chat attachment its AI title and summary, once, after it is
# stored. See chat_attachment_summarizer.
CHAT_ATTACHMENT_SUMMARIZER_ARN = getenv("CHAT_ATTACHMENT_SUMMARIZER_ARN", "")
#: The threshold used when the Meeting Agenda section cannot be read: 300
#: seconds, the setting's shipped default in setting_defaults.json.
AGENDA_DERIVATION_AFTER_SECONDS = 300.0
# Meetings this execution environment has already queued the pass for; see
# agenda_derivation_due for why this is not what makes the pass run once.
AGENDA_PASS_QUEUED: set = set()
# What this execution environment knows of each meeting's live guidance runs;
# see live_run_gate.
GUIDANCE_RUN_QUEUED: Dict[str, RunGate] = {}
# ...and of its whiteboard runs.
WHITEBOARD_RUN_QUEUED: Dict[str, RunGate] = {}
# The languages this execution environment has added to each meeting's
# DetectedLanguages; see language_to_record.
DETECTED_LANGUAGES_NOTED: Dict[str, set] = {}
IS_TRANSCRIPT_SUMMARY_ENABLED = getenv("IS_TRANSCRIPT_SUMMARY_ENABLED", "false").lower() == "true"

ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN = getenv("ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN", "")


def transcript_hook_nonpartial_only() -> bool:
    """Whether the transcript Lambda hook is sent finished segments only.

    The Meeting Processing section's value on the Configuration page, else the
    shipped default in setting_defaults.json.
    """
    return read_setting(
        MEETING_PROCESSING.name,
        "transcriptHookNonPartialOnly",
        default=True,
    )


#: The summary profile name that means "no profile": the Transcript Summary
#: prompts (lma_summary_profiles.DEFAULT_PROFILE).
NO_SUMMARY_PROFILE = "default"
_SUMMARY_PROFILE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def default_summary_profile() -> Optional[str]:
    """The summary profile a meeting that starts without one is given, or None.

    The Meeting Processing section's defaultSummaryProfile, else the shipped
    default (``default``, no profile). Anything that is not a profile name, and
    ``default`` itself, is None: the meeting is summarized as it always was.
    """
    value = read_setting(
        MEETING_PROCESSING.name, "defaultSummaryProfile", default=NO_SUMMARY_PROFILE
    )
    if (
        not isinstance(value, str)
        or value == NO_SUMMARY_PROFILE
        or not _SUMMARY_PROFILE_NAME.match(value)
    ):
        return None
    return value


def with_default_summary_profile(message: Dict[str, Any]) -> Dict[str, Any]:
    """A START event's createCall input, given the deployment's default summary profile.

    Only when the event names none: a Virtual Participant started or scheduled
    with a profile keeps its own. Every capture method's meeting is created by
    a START event here, uploads included, so this is the one place it is set.
    """
    if message.get("SummaryProfile"):
        return message
    profile = default_summary_profile()
    if profile is None:
        return message
    LOGGER.info("Meeting %s starts with the summary profile %s", message.get("CallId"), profile)
    return {**message, "SummaryProfile": profile}


def agenda_derivation_threshold() -> float:
    """Seconds into a meeting with no agenda at which it is read for one; 0 is off.

    The Meeting Agenda section's value on the Configuration page, else the
    shipped default in setting_defaults.json. Read on the section's standard
    tier, so a saved change reaches meetings about five minutes later.
    """
    return float(
        read_setting(
            MEETING_AGENDA.name,
            "autoDeriveAfterSeconds",
            default=AGENDA_DERIVATION_AFTER_SECONDS,
        )
    )


def live_guidance_settings() -> "tuple[bool, float, bool]":
    """Meeting Assistant › Live guidance: on for new meetings, the interval, available.

    The Configuration page's values, else the shipped defaults; read on the
    section's standard tier, so a saved change reaches meetings about five
    minutes later. A read that fails is the shipped values: off for new
    meetings, which is also what the store holds until an administrator
    changes it.
    """
    try:
        raw = read_setting(MEETING_ASSIST.name, "guidance", default={})
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the Live guidance settings; using the shipped ones")
        raw = {}
    return guidance_settings(raw)


def live_guidance_min_segments() -> int:
    """Meeting Assistant › Live guidance › New transcript segments a run needs."""
    try:
        raw = read_setting(MEETING_ASSIST.name, "guidance", default={})
    except Exception:  # pylint: disable=broad-except
        raw = {}
    return min_segments_setting(raw, GUIDANCE_DEFAULT_MIN_SEGMENTS)


def meeting_whiteboards_min_segments(has_playbook: bool) -> int:
    """Meeting Assistant › Whiteboards › New transcript segments a run needs.

    For a meeting running a playbook, the fewer its first runs need
    (meeting_whiteboards.segments_needed); a later run that needs more is told
    so by the function, which gives the claim back without counting it.
    """
    try:
        raw = read_setting(MEETING_ASSIST.name, "whiteboards", default={})
    except Exception:  # pylint: disable=broad-except
        raw = {}
    needed = min_segments_setting(raw, WHITEBOARD_DEFAULT_MIN_SEGMENTS)
    return min(needed, WHITEBOARD_PLAYBOOK_MIN_SEGMENTS) if has_playbook else needed


def follow_up_schedule(
    function_arn: str, call_id: str, now: datetime, delay_seconds: float
) -> Dict[str, Any]:
    """The one-time schedule that invokes a pass's function for a meeting after a pause.

    Named for the pass, the meeting and the second it runs, so two made for the
    same moment are one (a ConflictException, which is ignored). It deletes
    itself once it has run, and is not retried: the next segment makes another.
    """
    # A few seconds late rather than early: the pass's claim counts the interval
    # from when the run it queued began, which is after it was queued.
    at = now + timedelta(seconds=max(1.0, delay_seconds) + FOLLOW_UP_SLACK_SECONDS)
    if at.microsecond:
        at = at.replace(microsecond=0) + timedelta(seconds=1)
    meeting = hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:20]
    target = function_arn.rsplit(":", 1)[-1][-16:]
    return {
        "Name": f"lp-{target}-{meeting}-{int(at.timestamp())}"[:64],
        "GroupName": FOLLOW_UP_SCHEDULE_GROUP,
        "ScheduleExpression": f"at({at.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%S})",
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ActionAfterCompletion": "DELETE",
        "Target": {
            "Arn": function_arn,
            "RoleArn": FOLLOW_UP_SCHEDULER_ROLE_ARN,
            "Input": json.dumps({"CallId": call_id, "Trigger": "pause"}),
            "RetryPolicy": {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 300},
        },
    }


def lambda_target_arn(function: str) -> str:
    """The ARN EventBridge Scheduler needs for ``function``, which the stack gives
    by name (this function's environment is near Lambda's 4 KB): in this Region,
    and in the partition and account of the follow-up scheduler role."""
    if not function or function.startswith("arn:"):
        return function
    parts = FOLLOW_UP_SCHEDULER_ROLE_ARN.split(":")
    region = getenv("AWS_REGION") or getenv("AWS_DEFAULT_REGION") or ""
    if len(parts) < 5 or not (parts[1] and parts[4] and region):
        return ""
    return f"arn:{parts[1]}:lambda:{region}:{parts[4]}:function:{function}"


def queue_follow_up(function_arn: str, call_id: str, delay_seconds: float) -> None:
    """Make a pass's follow-up for a meeting, run ``delay_seconds`` from now.

    The function runs the pass with whatever has not been read (Trigger
    ``pause``), as its claim allows. A failure is logged and the segment
    processed regardless, as queue_guidance_run's is.
    """
    if not (function_arn and FOLLOW_UP_SCHEDULE_GROUP and FOLLOW_UP_SCHEDULER_ROLE_ARN):
        return
    function_arn = lambda_target_arn(function_arn)
    if not function_arn:
        LOGGER.warning(
            "No ARN for the follow-up's function; no follow-up", extra=dict(call_id=call_id)
        )
        return
    try:
        scheduler_client().create_schedule(
            **follow_up_schedule(function_arn, call_id, datetime.now(timezone.utc), delay_seconds)
        )
    except Exception as error:  # pylint: disable=broad-except
        if getattr(error, "response", {}).get("Error", {}).get("Code") == "ConflictException":
            return
        LOGGER.exception("Could not make a follow-up run; continuing", extra=dict(call_id=call_id))


@lru_cache(maxsize=1)
def scheduler_client() -> Any:
    """The EventBridge Scheduler client for the follow-ups, made on first use."""
    return BOTO3_SESSION.client("scheduler", config=CLIENT_CONFIG)


@lru_cache(maxsize=1)
def gate_client() -> Any:
    """The DynamoDB client for the meetings' shared gate rows, made on first use."""
    return BOTO3_SESSION.client("dynamodb", config=CLIENT_CONFIG)


def _gate_attributes(values: Dict[str, float]) -> Dict[str, Dict[str, str]]:
    return {name: {"N": repr(float(value))} for name, value in values.items()}


def shared_live_run_gate(  # pylint: disable=too-many-arguments
    prefix: str,
    call_id: str,
    interval: float,
    min_segments: int,
    expires: Any = None,
    interval_for: Optional[Callable[[Optional[float]], float]] = None,
) -> Tuple[Optional[str], float]:
    """Count a meeting's finished speech segment on its shared gate row.

    Returns what it queues and the interval it gated with, which a follow-up
    it queues waits for, so the follow-up arrives when the run's claim allows.

    The row expires LIVE_PASS_GATE_TTL_SECONDS after the segment, or with the
    segment (``expires``) if that is sooner, so it never outlives the transcript.
    One write counts the segment and reads the row back; when shared_gate_step
    finds a run or a follow-up due, a second, conditional write takes it, so
    one environment queues it. A lost race queues nothing. Any other failure
    is raised, for the caller to gate in this environment instead.
    """
    now = time.time()
    ttl = int(now) + LIVE_PASS_GATE_TTL_SECONDS
    try:
        ttl = min(ttl, int(float(expires))) if expires is not None else ttl
    except (TypeError, ValueError):
        pass
    key = {"PK": {"S": f"{prefix}{call_id}"}, "SK": {"S": LIVE_PASS_GATE_SK}}
    row = (
        gate_client()
        .update_item(
            TableName=LIVE_PASS_GATE_TABLE_NAME,
            Key=key,
            UpdateExpression="SET ExpiresAfter = :ttl ADD Seen :one",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":ttl": {"N": str(ttl)},
            },
            ReturnValues="ALL_NEW",
        )
        .get("Attributes", {})
    )
    plain = {name: value.get("N") for name, value in row.items() if isinstance(value, dict)}
    if interval_for is not None:
        # The interval can follow how many runs have counted, which the runs
        # write on this row (lma_live_pass, RunsCounted).
        counted = plain.get("RunsCounted")
        interval = interval_for(float(counted) if counted is not None else 0.0)
    step: Optional[SharedGateStep] = shared_gate_step(plain, now, interval, min_segments)
    if step is None:
        return None, interval
    try:
        gate_client().update_item(
            TableName=LIVE_PASS_GATE_TABLE_NAME,
            Key=key,
            UpdateExpression=step.update,
            ConditionExpression=step.condition,
            ExpressionAttributeValues=_gate_attributes(step.values),
        )
    except Exception as error:  # pylint: disable=broad-except
        code = getattr(error, "response", {}).get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return None, interval
        raise
    return step.decision, interval


def queue_live_pass(  # pylint: disable=too-many-arguments
    call_id: str,
    gates: Dict[str, RunGate],
    interval: float,
    min_segments: int,
    queue_run: Callable[[str], None],
    function_arn: str,
    gate_prefix: str = "",
    expires: Any = None,
    interval_for: Optional[Callable[[Optional[float]], float]] = None,
) -> Optional[str]:
    """Queue what the meeting's gate decides for its finished speech segment.

    The shared gate row when there is one (shared_live_run_gate); this
    environment's own gate (live_run_gate) without one, or when the row cannot
    be written, which at worst queues a run later than the shared count would.
    """
    decision = None
    shared = bool(LIVE_PASS_GATE_TABLE_NAME and gate_prefix and call_id)
    if shared:
        try:
            decision, interval = shared_live_run_gate(
                gate_prefix, call_id, interval, min_segments, expires, interval_for
            )
        except Exception as error:  # pylint: disable=broad-except
            LOGGER.warning(
                "Could not count the segment on the meeting's gate row; gating here - error: [%s]",
                describe_exception(error),
                extra=dict(call_id=call_id),
            )
            shared = False
    if not shared:
        decision = live_run_gate(call_id, time.monotonic(), interval, min_segments, gates)
    if decision == QUEUE_RUN:
        PENDING_LIVE_RUNS.append((queue_run, call_id))
    elif decision == QUEUE_FOLLOW_UP:
        queue_follow_up(function_arn, call_id, interval)
    return decision


def queue_pending_live_runs() -> int:
    """Invoke the runs queue_live_pass queued for the batch just processed; how many.

    Called once the batch's segments are stored. Each pass's run for a meeting
    is invoked once. Never raises: each queue function logs its own failure.
    """
    pending = list(dict.fromkeys(PENDING_LIVE_RUNS))
    PENDING_LIVE_RUNS.clear()
    for queue_run, call_id in pending:
        queue_run(call_id)
    return len(pending)


def queue_guidance_run(call_id: str, trigger: str = "auto") -> None:
    """Queue a live guidance run for a meeting, fire-and-forget.

    ``trigger`` is ``auto`` for a run from the transcript, or ``meeting-ended``
    for the run at the meeting's end: a final pass over what no run read, then
    the research of the fact checks and lookups still waiting.

    Asynchronous for the reason queue_agenda_derivation gives. The analyzer
    decides for itself whether a run is due -- another environment may have
    queued one, or too little has been said -- so queueing one too many costs a
    conditional write. A failure to queue is logged and the segment processed
    regardless: guidance is an enhancement.
    """
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=LIVE_GUIDANCE_ANALYZER_ARN,
            InvocationType="Event",
            Payload=json.dumps({"CallId": call_id, "Trigger": trigger}),
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue a live guidance run; continuing", extra=dict(call_id=call_id)
        )


def meeting_whiteboards_settings() -> "tuple[bool, float, bool]":
    """Meeting Assistant › Whiteboards: on for new meetings, the interval, available.

    Read as live_guidance_settings reads its section; a read that fails is the
    shipped values, off for new meetings.
    """
    try:
        raw = read_setting(MEETING_ASSIST.name, "whiteboards", default={})
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the Whiteboards settings; using the shipped ones")
        raw = {}
    return whiteboard_settings(raw)


def queue_whiteboard_run(call_id: str, trigger: str = "auto") -> None:
    """Queue a run of the whiteboards' assistant, fire-and-forget, as queue_guidance_run.

    The function decides for itself whether the run is due, from the meeting's
    switch, its lease and what was said; a failure to queue is logged and the
    event processed regardless.
    """
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=MEETING_WHITEBOARDS_ARN,
            InvocationType="Event",
            Payload=json.dumps({"CallId": call_id, "Trigger": trigger}),
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue a whiteboard run; continuing", extra=dict(call_id=call_id)
        )


def vocabulary_suggestions_on() -> bool:
    """Amazon Transcribe > Suggest custom vocabulary terms after each meeting.

    Read when a meeting ends, on the section's immediate tier. A read that fails
    is off: the suggestions are an enhancement, and the function checks the
    setting again before its model call.
    """
    try:
        return bool(read_setting(TRANSCRIPTION.name, "vocabularySuggestions", default=False))
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the vocabulary suggestions setting; not queueing a pass")
        return False


def queue_vocabulary_suggestions(call_id: str) -> None:
    """Queue the vocabulary pass for an ended meeting, fire-and-forget, as queue_whiteboard_run."""
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=VOCABULARY_SUGGESTIONS_ARN,
            InvocationType="Event",
            Payload=json.dumps({"CallId": call_id, "Trigger": "meeting-end"}),
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue the vocabulary suggestions; continuing", extra=dict(call_id=call_id)
        )


#: A Virtual Participant's "no playbook", whatever the profile's default.
NO_PLAYBOOK = "none"
_PLAYBOOK_ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


def default_playbook() -> str:
    """Meeting Assistant › Meeting playbooks › Default playbook (a skill id), or ''.

    Read as the other Meeting Assistant settings are; a read that fails is no
    default, which is also what the store holds until an administrator sets one.
    """
    try:
        raw = read_setting(MEETING_ASSIST.name, "playbooks", default={})
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the Meeting playbooks settings; no default playbook")
        return ""
    value = raw.get("defaultPlaybook") if isinstance(raw, dict) else ""
    return value if isinstance(value, str) and _PLAYBOOK_ID.fullmatch(value) else ""


def playbook_for_start(message: Dict[str, Any]) -> "tuple[str, str] | None":
    """The playbook a new meeting is to run, and why: ``(skill id, origin)`` or None.

    Takes ``PlaybookId`` off the START event (it is not a CreateCallInput field):
    a Virtual Participant's choice, a skill id or "none". Without one, the
    profile's default playbook, except for an uploaded recording, which is not
    live and so has nothing for live guidance or whiteboard runs to follow. See
    docs/meeting-playbooks.md.
    """
    chosen = message.pop("PlaybookId", None)
    if isinstance(chosen, str) and chosen.strip():
        chosen = chosen.strip()
        if chosen == NO_PLAYBOOK or not _PLAYBOOK_ID.fullmatch(chosen):
            return None
        return chosen, "virtual-participant"
    if str(message.get("CaptureSource") or "").upper() == "UPLOAD":
        return None
    fallback = default_playbook()
    return (fallback, "profile-default") if fallback else None


def queue_playbook_apply(call_id: str, skill_id: str, origin: str, owner: str) -> None:
    """Have the meeting whiteboards function apply a playbook to a new meeting, fire-and-forget.

    That function applies it through AppSync, so the meeting's open pages see it;
    a failure here is logged and the meeting runs without one.
    """
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=MEETING_WHITEBOARDS_ARN,
            InvocationType="Event",
            Payload=json.dumps(
                {
                    "PlaybookApply": {
                        "CallId": call_id,
                        "SkillId": skill_id,
                        "Origin": origin,
                        "UpdatedBy": owner or "LMA",
                    }
                }
            ),
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue the meeting's playbook; continuing", extra=dict(call_id=call_id)
        )


@lru_cache(maxsize=8)
def _compiled_wake_phrase(pattern: str) -> Optional[Pattern[str]]:
    """``pattern`` compiled, or None when it is not a regular expression."""
    try:
        return re.compile(pattern)
    except re.error as error:
        LOGGER.warning(
            "the configured wake phrase is not a regular expression (%s); using the "
            "shipped pattern until it is corrected",
            error,
        )
        return None


def wake_phrase_pattern() -> Optional[Pattern[str]]:
    """The regular expression that wakes the meeting assistant.

    The Meeting Assistant section of the Configuration page, with its shipped
    default. When the saved pattern does not compile, the shipped one is used
    until it is corrected.
    """
    configured = read_setting(MEETING_ASSIST.name, "wakePhraseRegex")
    compiled = _compiled_wake_phrase(configured) if configured else None
    if compiled is not None:
        return compiled
    return _compiled_wake_phrase(shipped_setting_defaults()[MEETING_ASSIST.name]["wakePhraseRegex"])


if (
    TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN
    or ASYNC_TRANSCRIPT_SUMMARY_ORCHESTRATOR_ARN
    or SPEAKER_NAME_RESOLVER_ARN
    or TRANSCRIPT_DELETION_FUNCTION_ARN
    or AGENDA_DERIVER_ARN
    or LIVE_GUIDANCE_ANALYZER_ARN
    or MEETING_WHITEBOARDS_ARN
    or KEYFRAME_TEXT_EXTRACTOR_ARN
    or CHAT_ATTACHMENT_SUMMARIZER_ARN
    or ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN
    or START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN
    or POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN
):
    LAMBDA_HOOK_CLIENT: LambdaClient = BOTO3_SESSION.client("lambda", config=CLIENT_CONFIG)


IS_LAMBDA_AGENT_ASSIST_ENABLED = False

LOGGER = Logger(location="%(filename)s:%(lineno)d - %(funcName)s()")
EVENT_LOOP = asyncio.get_event_loop()

CALL_EVENT_TYPE_TO_STATUS = {
    "START": "STARTED",
    "END": "ENDED",
    "ADD_S3_RECORDING_URL": "ENDED",
    "ADD_S3_VIDEO_RECORDING_URL": "ENDED",
}

CUSTOMER_PHONE_NUMBER = ""
CALL_ID = ""

CALL_DATA_STREAM_NAME = getenv("CALL_DATA_STREAM_NAME", "")

# The two messages a resolver raises when DynamoDB rejects its condition. Most
# of them share ``source/appsync/dDbPutCondition.response.vtl``, which raises the
# first; ``createCall`` writes transactionally and has its own
# ``source/appsync/createCall.response.vtl``, which raises the second.
PUT_CONDITION_FAILURE_MESSAGES = frozenset(
    {
        "item put condition failure",
        "Item already exists",
    }
)

# Stands in for a createCall result when the meeting was already created, so the
# START branch can tell a first delivery from a redelivered one and invoke the
# start-of-call hook once per meeting. Read-only rather than documented as such:
# it is module state that ends up in the batch's results.
CALL_ALREADY_CREATED: Mapping[str, Any] = MappingProxyType({"ok": True, "AlreadyExists": True})

# Stands in for a startCallSession result when the resolver refused the session:
# a redelivered START of a session that has already started, or a START naming
# a session no rejoin allowed. Read-only for the same reason as CALL_ALREADY_CREATED.
SESSION_NOT_STARTED: Mapping[str, Any] = MappingProxyType({"ok": True, "SessionNotStarted": True})

# Stands in for an addCallSummaryText result when the resolver rejected the
# write, so the ADD_SUMMARY branch can drop the event without reporting the
# summary as stored. Read-only for the same reason as CALL_ALREADY_CREATED.
SUMMARY_NOT_STORED: Mapping[str, Any] = MappingProxyType({"ok": True, "SummaryNotStored": True})

# Stands in for a meeting status or recording link write that its resolver's
# condition rejected and that was not retried (see put_condition_handling).
# Never returned to the dispatch: see execute_meeting_write.
MEETING_NOT_UPDATED: Mapping[str, Any] = MappingProxyType({"ok": False, "MeetingNotUpdated": True})

# The result of a record dropped because its meeting is not stored
# (execute_process_event_api_mutation). Read-only for the same reason as
# CALL_ALREADY_CREATED.
MEETING_NOT_STORED: Mapping[str, Any] = MappingProxyType({"ok": True, "MeetingNotStored": True})

# How long is_meeting_not_stored waits before reading the meeting: longer than
# DynamoDB's usual window for an eventually consistent read to catch up.
NOT_STORED_CONFIRMATION_DELAY_SECONDS = 1.0


class MeetingNotUpdatedError(Exception):
    """A meeting write that its resolver's condition rejected, raised without retrying.

    ``updateCall.request.vtl`` writes only to a meeting record that exists and
    has an older ``UpdatedAt``. The dispatch decides from a read of the meeting
    whether the record is dropped (no meeting) or reported (anything else).
    """


def put_condition_handling(retry_put_condition: bool) -> Dict[str, Any]:
    """The retry arguments for a meeting write, given whether a rejection is retried.

    Retried (the default, and what these three writes did before) when the event's
    meeting may still be being created by a START in the same batch. Otherwise a
    rejection is answered at once with :data:`MEETING_NOT_UPDATED`: retrying a
    write to a meeting record that is not there waits several seconds for a
    result that cannot change, and holds up the batch's other records meanwhile.
    :func:`execute_meeting_write` restores the retries for a meeting that is stored.
    """
    if retry_put_condition:
        return {}
    return {
        "should_ignore_exception_fn": is_put_condition_failure,
        "ignored_exception_response": MEETING_NOT_UPDATED,
    }


async def execute_meeting_write(
    query: Any,
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    retry_put_condition: bool,
    mutation: str,
) -> Any:
    """Runs a meeting status or recording link write, as :func:`put_condition_handling` says.

    The template's condition is also rejected for a meeting that is stored:
    when the row's ``UpdatedAt`` is not older than the resolver's clock, which a
    transcript segment's aggregation, written with the writer's clock, can
    leave it at. So a rejection that was not retried is followed by an
    immediate read of the meeting, and if the meeting is there the write is
    run again with its retries, as it always was; only the write is repeated,
    not the rest of the event. So is it when the read fails or answers in a
    shape it cannot be sure of. Only a meeting that reads as absent raises
    :class:`MeetingNotUpdatedError`, for ``execute_process_event_api_mutation``
    to confirm and drop.
    """
    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
        **put_condition_handling(retry_put_condition),
    )
    if not (isinstance(result, Mapping) and result.get("MeetingNotUpdated")):
        return result
    if await read_meeting_presence(message.get("CallId"), appsync_session) is False:
        raise MeetingNotUpdatedError(f"{mutation} was rejected by its resolver's condition")
    return await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )


def is_put_condition_failure(error: Any) -> bool:
    """Whether a write was rejected by its resolver's own condition.

    Passed to ``execute_gql_query_with_retries`` as its
    ``should_ignore_exception_fn``. What a rejection means is per resolver, and on
    each of the four live call sites retrying buys nothing: on the first three
    the row already holds a version of this write that should not be replaced,
    and on the fourth there is no row to write to
    (``execute_update_call_aggregation_mutation`` passes it too but has no
    callers):

    * ``createCall`` writes with ``attribute_not_exists(#PK)``, so a rejection is
      a meeting that is already created -- a redelivered START event.
    * ``addTranscriptSegment`` conditions only a *partial* segment, on
      ``attribute_not_exists(IsPartial) OR IsPartial = :true``, so a rejection is
      a partial arriving after the final segment it would have overwritten.
    * ``updateCallAggregation`` writes through ``updateCall.request.vtl``, whose
      condition is ``attribute_exists(#PK) AND #UpdatedAt < :UpdatedAt``, so a
      rejection is an aggregation already superseded by a newer one -- which the
      concurrent writes for one Kinesis batch produce routinely, because a later
      segment's aggregation can land first. Dropping the superseded write is
      intended: the one that won already covers the same segments, and the next
      non-partial segment aggregates again. The same condition is rejected when
      the meeting row is not there at all, and dropping that is harmless for a
      different reason -- ``get_call_details`` reads the meeting earlier in the
      same record and has already failed it on a null ``getCall``, so the
      aggregation write is not reached.
    * ``startCallSession`` writes only for the session a rejoin or reopenMeeting
      allowed, and only once, so a rejection is a redelivered START of a session
      that has started, or a START naming a session nobody allowed; neither may
      reopen the meeting. ``execute_start_call_session_mutation`` answers with
      :data:`SESSION_NOT_STARTED`.
    * ``addCallSummaryText`` writes through the same template, with no
      ``UpdatedAt`` of its own, so the template stamps it with the resolver's
      clock and a rejection is, in practice, a meeting deleted before its summary
      arrived. ``execute_add_call_summary_text_mutation`` answers with
      :data:`SUMMARY_NOT_STORED`, and the ADD_SUMMARY branch logs which half of
      the condition failed and drops the event.
    * ``updateCallStatus``, ``updateRecordingUrl`` and ``updateVideoRecordingUrl``
      pass it only through :func:`put_condition_handling`, for an event whose
      meeting the batch does not create. A rejection there is retried as before
      when a read finds the meeting (:func:`execute_meeting_write`); otherwise it
      raises :class:`MeetingNotUpdatedError`, and
      ``execute_process_event_api_mutation`` drops the record once a second read
      confirms the meeting is not stored.

    The messages are read off whatever the transport raised -- gql keeps them in
    an ``errors`` attribute on the exception, and a bare error mapping is
    accepted as well. Any other shape yields no messages, so an unrecognised
    failure is retried and reported rather than ignored, and nothing here raises:
    the retry wrapper calls this from inside an ``except``.
    """
    return any(
        message in PUT_CONDITION_FAILURE_MESSAGES for message in graphql_error_messages(error)
    )


##########################################################################
# Transcripts
##########################################################################


def add_transcript_segments(
    message: Dict[str, Any],
    meeting: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> List[Coroutine]:
    """Add Transcript Segment GraphQL Mutation

    The segment takes the meeting's Owner and SharedWith (``meeting`` is what
    get_call_details read), set on ``message`` itself so that the sentiment
    write of the same segment, which replaces the item, carries them too.
    """
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    tasks = []
    if message:
        if "OriginalTranscript" not in message:
            message["OriginalTranscript"] = message["Transcript"]

        apply_meeting_access(message, meeting)

        query = dsl_gql(
            DSLMutation(
                schema.Mutation.addTranscriptSegment.args(input=message).select(
                    *transcript_segment_fields(schema),
                )
            )
        )

        tasks.append(
            execute_gql_query_with_retries(
                query,
                client_session=appsync_session,
                logger=LOGGER,
                should_ignore_exception_fn=is_put_condition_failure,
            ),
        )

    return tasks


async def add_sentiment_to_transcript(
    message: Dict[str, Any],
    sentiment_analysis_args: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
):
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    transcript_segment_with_sentiment = await transform_segment_to_add_sentiment(
        message, sentiment_analysis_args
    )

    result = {}
    query = dsl_gql(
        DSLMutation(
            schema.Mutation.addTranscriptSegment.args(
                input=transcript_segment_with_sentiment
            ).select(
                *transcript_segment_fields(schema),
                *transcript_segment_sentiment_fields(schema),
            )
        )
    )

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )

    return result


def add_transcript_sentiment_analysis(
    message: Dict[str, Any],
    sentiment_analysis_args: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> List[Coroutine]:
    """Add Transcript Sentiment GraphQL Mutation"""

    tasks = []

    task = add_sentiment_to_transcript(message, sentiment_analysis_args, appsync_session)
    tasks.append(task)

    return tasks


async def add_detected_language(
    call_id: str,
    language_code: str,
    appsync_session: AppsyncAsyncClientSession,
) -> None:
    """Add a language to the meeting's DetectedLanguages (addCallDetectedLanguage).

    Made once per new language rather than per segment (language_to_record
    decides). A language the meeting already lists fails the write's condition,
    which is the outcome wanted and is not an error. Any other failure is logged
    and forgotten, so a later segment in the language tries again; it never
    fails the segment, since the list is a summary of what the segments carry.
    """
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)
    if not hasattr(schema.Mutation, "addCallDetectedLanguage"):
        # The running API predates the mutation (during a stack update).
        return
    query = dsl_gql(
        DSLMutation(
            schema.Mutation.addCallDetectedLanguage.args(
                input={"CallId": call_id, "LanguageCode": language_code}
            ).select(*call_fields(schema))
        )
    )
    try:
        await execute_gql_query_with_retries(
            query,
            client_session=appsync_session,
            logger=LOGGER,
            should_ignore_exception_fn=is_put_condition_failure,
        )
        LOGGER.info(
            "Meeting %s: detected language %s recorded or already listed", call_id, language_code
        )
    except Exception:  # pylint: disable=broad-except
        forget_language(call_id, language_code, DETECTED_LANGUAGES_NOTED)
        LOGGER.warning(
            "Meeting %s: could not add detected language %s",
            call_id,
            language_code,
            exc_info=True,
        )


async def execute_create_call_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    global CUSTOMER_PHONE_NUMBER
    global CALL_ID
    CUSTOMER_PHONE_NUMBER = message.get("CustomerPhoneNumber", "")
    CALL_ID = message.get("CallId", "")

    # The transcriber's Owner, else a verified token's user, else AgentId (the
    # Virtual Participant and upload paths, which send no token): pure.meeting_owner.
    message.update({"Owner": meeting_owner(message, get_owner_from_jwt)})
    message.update(with_default_summary_profile(message))

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.createCall.args(input=message).select(
                schema.CreateCallOutput.CallId, schema.CreateCallOutput.Owner
            )
        )
    )

    # A rejected condition here means the meeting is already created, and the
    # caller has to be able to tell that from having created it: a redelivered
    # START must not invoke the start-of-call hook a second time.
    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
        should_ignore_exception_fn=is_put_condition_failure,
        ignored_exception_response=CALL_ALREADY_CREATED,
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


# What the summary step stores when it could not produce a summary; the same
# list as summary_regenerator's UNUSABLE_SUMMARIES. Compared case-insensitively
# after stripping.
FAILED_SUMMARY_TEXTS = frozenset(
    {"", "an error occurred.", "an error occurred", "no summary available"}
)


# What the Bedrock summariser answers for a meeting with nothing to summarise
# (its EMPTY_SUMMARY_TEXT, which lma-ai-stack/test/test_summary_empty_outcome.py
# holds this copy to). Like a failed run's placeholder it is not stored as the
# summary, but the state records it as "empty", with this text as its message.
EMPTY_SUMMARY_TEXT = "Nothing to summarise: the meeting has no transcript"


def summary_is_empty_outcome(text: Any) -> bool:
    """Whether the summariser reported that the meeting had nothing to summarise."""
    return isinstance(text, str) and (
        text.strip().rstrip(".").lower() == EMPTY_SUMMARY_TEXT.lower()
    )


def summary_was_produced(text: Any) -> bool:
    """Whether a stored summary is one, rather than a placeholder for no summary."""
    return (
        isinstance(text, str)
        and text.strip().lower() not in FAILED_SUMMARY_TEXTS
        and not summary_is_empty_outcome(text)
    )


# The summary state (Call.CallSummaryState) the end-of-meeting run writes: one
# JSON object, the same shape summary_regenerator writes for a regeneration and
# ui/src/components/common/summary-state.js reads. `trigger` tells the two runs
# apart, because the meeting page words them differently and gives up waiting
# for this one sooner.
SUMMARY_TRIGGER_MEETING_END = "meeting-end"
SUMMARY_FAILED_MESSAGE = "the summary could not be generated"
SUMMARY_STATUS_EMPTY = "empty"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def summary_queued_state() -> str:
    """The state a meeting carries from the moment its summary is queued.

    Written with the ENDED status, in the same mutation, so there is no moment
    at which the meeting page sees an ended meeting with no summary and nothing
    to say why.
    """
    return json.dumps(
        {
            "source": "generated",
            "status": "running",
            "trigger": SUMMARY_TRIGGER_MEETING_END,
            "startedAt": _now_iso(),
        }
    )


def summary_outcome_state(text: Any, message: Optional[Mapping[str, Any]] = None) -> str:
    """The state written beside the end-of-meeting summary: done, empty, or failed.

    A summary written with a summary profile also records the profile
    (``profile``, and ``requestedProfile`` when the one the meeting named could
    not be used) and whether its structured action items were listed
    (``actionItems``: generated or failed). A summary from the default profile
    records none of them, as before.
    """
    state = json.loads(_summary_outcome_state(text))
    extras = message or {}
    # The orchestrator's own time for the run, when the record carries it: the
    # same on every redelivery of the record, so a redelivered summary is stored
    # with, and announced as Summary Ready at, the time it was first written.
    completed_at = extras.get("SummaryCompletedAt")
    if isinstance(completed_at, str) and completed_at:
        state["updatedAt"] = completed_at
    if summary_was_produced(text):
        if isinstance(extras.get("SummaryProfileUsed"), str):
            state["profile"] = extras["SummaryProfileUsed"]
        if isinstance(extras.get("SummaryProfileFallback"), str):
            state["requestedProfile"] = extras["SummaryProfileFallback"]
        if extras.get("ActionItemsStatus") in ("generated", "failed"):
            state["actionItems"] = extras["ActionItemsStatus"]
    return json.dumps(state)


def _summary_outcome_state(text: Any) -> str:
    if summary_is_empty_outcome(text):
        return json.dumps(
            {
                "source": "generated",
                "status": SUMMARY_STATUS_EMPTY,
                "trigger": SUMMARY_TRIGGER_MEETING_END,
                "message": EMPTY_SUMMARY_TEXT,
                "updatedAt": _now_iso(),
            }
        )
    if summary_was_produced(text):
        return json.dumps(
            {
                "source": "generated",
                "status": "idle",
                "trigger": SUMMARY_TRIGGER_MEETING_END,
                "updatedAt": _now_iso(),
            }
        )
    return json.dumps(
        {
            "source": "generated",
            "status": "failed",
            "trigger": SUMMARY_TRIGGER_MEETING_END,
            "message": SUMMARY_FAILED_MESSAGE,
            "updatedAt": _now_iso(),
        }
    )


async def read_allowed_session_offset(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Optional[float]:
    """Where the session the START event names starts on the transcript timeline.

    The rejoin that allowed the session wrote it on the meeting record
    (SessionOffsetSeconds, beside SessionNumber), and it is fixed for that
    session number: a later rejoin allows a higher number. None when the record
    names another session, has no usable offset, or cannot be read; the session
    then starts without being added to Call.Sessions, and the meeting page's
    player falls back to the record's latest session and offset.
    """
    schema = DSLSchema(appsync_session.client.schema)
    try:
        result = await execute_gql_query_with_retries(
            dsl_gql(
                DSLQuery(
                    schema.Query.getCall.args(CallId=message.get("CallId")).select(
                        schema.Call.CallId,
                        schema.Call.SessionNumber,
                        schema.Call.SessionOffsetSeconds,
                    )
                )
            ),
            client_session=appsync_session,
            logger=LOGGER,
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "START: could not read where the session starts; it is not added to Sessions",
            extra=dict(call_id=message.get("CallId")),
        )
        return None
    call = (result or {}).get("getCall") if isinstance(result, dict) else None
    if session_number_of(call) != session_number_of(message):
        return None
    try:
        offset = float((call or {}).get("SessionOffsetSeconds"))
    except (TypeError, ValueError):
        return None
    return offset if math.isfinite(offset) and offset >= 0 else None


async def execute_start_call_session_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Any:
    """Make the meeting live again for the session the START event names.

    Called for a START whose meeting already exists and which names a later
    capture session (a rejoin, docs/virtual-participant.md#rejoin). Answers
    :data:`SESSION_NOT_STARTED` when the resolver refuses it: the session has
    started already, or no rejoin allowed it.
    """
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)
    session_input: Dict[str, Any] = {
        "CallId": message.get("CallId"),
        "SessionNumber": session_number_of(message),
    }
    if input_declares(appsync_session, "StartCallSessionInput", "SessionOffsetSeconds"):
        offset = await read_allowed_session_offset(message, appsync_session)
        if offset is not None:
            session_input["SessionOffsetSeconds"] = offset
    query = dsl_gql(
        DSLMutation(
            schema.Mutation.startCallSession.args(input=session_input).select(*call_fields(schema))
        )
    )
    return await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
        should_ignore_exception_fn=is_put_condition_failure,
        ignored_exception_response=SESSION_NOT_STARTED,
    )


#: Why a rejoined Virtual Participant is ended when its session cannot start.
TRANSCRIPT_DELETED_END_REASON = (
    "The meeting's transcript was deleted before the rejoined session started, "
    "so the meeting was not reopened."
)


async def end_rejoined_vp_of_deleted_meeting(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> bool:
    """End the Virtual Participant whose rejoined session was refused because the
    meeting's transcript had been deleted in the meantime. Returns whether it did.

    The rejoin refuses a meeting whose transcript is deleted, but a scheduled
    deletion can still run between the rejoin and the session's START, and the
    relaunched Virtual Participant would then go on capturing a meeting that
    keeps no transcript. The Virtual Participant is named by the START event; it
    is ended only if its row is the one that rejoined this meeting as this
    session, through the same end path as the End button. Nothing here fails the
    record: segments of a meeting whose transcript is deleted are not written in
    any case (see the ADD_TRANSCRIPT_SEGMENT branch).
    """
    vp_id = message.get("VirtualParticipantId")
    call_id = message.get("CallId")
    if not vp_id or not call_id or not appsync_session.client.schema:
        return False
    schema = DSLSchema(appsync_session.client.schema)
    try:
        meeting = await execute_gql_query_with_retries(
            dsl_gql(
                DSLQuery(
                    schema.Query.getCall.args(CallId=call_id).select(
                        schema.Call.CallId, schema.Call.TranscriptDeletedAt
                    )
                )
            ),
            client_session=appsync_session,
            logger=LOGGER,
        )
        if not ((meeting or {}).get("getCall") or {}).get("TranscriptDeletedAt"):
            return False
        row = await execute_gql_query_with_retries(
            dsl_gql(
                DSLQuery(
                    schema.Query.getVirtualParticipant.args(id=vp_id).select(
                        schema.VirtualParticipant.id,
                        schema.VirtualParticipant.CallId,
                        schema.VirtualParticipant.sessionNumber,
                    )
                )
            ),
            client_session=appsync_session,
            logger=LOGGER,
        )
        vp = (row or {}).get("getVirtualParticipant") or {}
        if vp.get("CallId") != call_id or session_number_of(
            vp, "sessionNumber"
        ) != session_number_of(message):
            return False
        await execute_gql_query_with_retries(
            dsl_gql(
                DSLMutation(
                    schema.Mutation.endVirtualParticipant.args(
                        input={"id": vp_id, "endReason": TRANSCRIPT_DELETED_END_REASON}
                    ).select(schema.VirtualParticipant.id)
                )
            ),
            client_session=appsync_session,
            logger=LOGGER,
        )
        # The status line the Virtual Participant page shows.
        await execute_gql_query_with_retries(
            dsl_gql(
                DSLMutation(
                    schema.Mutation.updateVirtualParticipant.args(
                        input={"id": vp_id, "errorMessage": TRANSCRIPT_DELETED_END_REASON}
                    ).select(schema.VirtualParticipant.id)
                )
            ),
            client_session=appsync_session,
            logger=LOGGER,
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "START: could not end the rejoined Virtual Participant of a meeting whose "
            "transcript was deleted",
            extra=dict(call_id=call_id),
        )
        return False
    LOGGER.info(
        "START: ended the rejoined Virtual Participant; the meeting's transcript was deleted",
        extra=dict(call_id=call_id),
    )
    return True


def was_session_started(start_call_session_result: Any) -> bool:
    """Whether a startCallSession result is the session starting, rather than
    :data:`SESSION_NOT_STARTED`."""
    return isinstance(start_call_session_result, Mapping) and not start_call_session_result.get(
        "SessionNotStarted"
    )


def was_already_created(create_call_result: Any) -> bool:
    """Whether a createCall result came from a meeting that already existed.

    True only for :data:`CALL_ALREADY_CREATED`, which
    :func:`execute_create_call_mutation` returns in place of a result when the
    resolver rejected its condition.
    """
    return bool(isinstance(create_call_result, Mapping) and create_call_result.get("AlreadyExists"))


async def execute_update_call_status_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    retry_put_condition: bool = True,
) -> Dict:
    """Writes the meeting's Status for its END. See :func:`put_condition_handling`."""
    status = CALL_EVENT_TYPE_TO_STATUS.get(message.get("EventType"))
    if not status:
        error_message = "unrecognized status from event type in update call"
        raise TypeError(error_message)

    if status == "STARTED":
        # STARTED status is set by createCall - skip update mutation
        return {"ok": True}

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateCallStatus.args(input={**message, "Status": status}).select(
                *call_fields(schema)
            )
        )
    )
    result = await execute_meeting_write(
        query, message, appsync_session, retry_put_condition, "updateCallStatus"
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


async def get_call_status(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Optional[str]:
    """Returns the meeting's current Status, or None if it could not be read.

    Used to tell a first END event from a redelivered one. Deliberately
    fail-open: if the status cannot be read the caller carries on as if the
    meeting were still open, because doing the end-of-meeting work twice is
    better than not doing it at all.
    """
    status, _started_session = await get_call_state(message, appsync_session)
    return status


async def get_call_state(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Tuple[Optional[str], int]:
    """The meeting's current Status, as :func:`get_call_status` reads it, and the
    capture session that last started (``SessionStartedNumber``; 1 when the
    meeting was never rejoined, or could not be read).
    """
    status, started_session, _whiteboards = await get_call_end_state(message, appsync_session)
    return status, started_session


async def get_call_end_state(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Tuple[Optional[str], int, bool]:
    """:func:`get_call_state`, and whether the meeting has the whiteboards'
    assistant on (``WhiteboardsEnabled``), which the END handler reads to decide
    whether to queue the whiteboards' run at the meeting's end.

    The switch is True only when the meeting says so; a meeting that could not
    be read is taken to have it on, as the fail-open contract below treats an
    unknown status, so the run's own check of the meeting decides. An API
    schema that does not declare the field reads as off: no meeting under it
    can have the switch on.
    """
    call_id = message.get("CallId")
    if not call_id or not appsync_session.client.schema:
        return None, 1, True

    schema = DSLSchema(appsync_session.client.schema)
    query = dsl_gql(
        DSLQuery(
            schema.Query.getCall.args(CallId=call_id).select(
                schema.Call.CallId,
                schema.Call.Status,
                schema.Call.SessionStartedNumber,
                *whiteboards_field(schema),
            )
        )
    )
    try:
        result = await execute_gql_query_with_retries(
            query,
            client_session=appsync_session,
            logger=LOGGER,
        )
    except Exception as error:  # pylint: disable=broad-except
        # Frames and the reduced errors rather than a rendered traceback: nothing
        # above sees this exception, since the fail-open contract swallows it, so
        # this line is the whole record of it, and a rendered traceback would end
        # in the exception's own text.
        LOGGER.error(
            "could not read current status for call %s - error: [%s]",
            call_id,
            describe_exception(error),
            extra=dict(frames=traceback_frames(error)),
        )
        return None, 1, True

    # Optional, not required: a null getCall or a response without one leaves the
    # status unknown, and an unknown status is what the fail-open contract above
    # is for. The shape that came back is logged by the helper.
    status = optional_graphql_field(result, "getCall", "Status", logger=LOGGER)
    # Read without the helper: a meeting that was never rejoined has no session
    # number, which is not a response shape worth a warning.
    call = result.get("getCall") if isinstance(result, dict) else None
    started_session = session_number_of(call, "SessionStartedNumber")
    LOGGER.debug(
        "current call status",
        extra=dict(call_id=call_id, status=status, started_session=started_session),
    )
    # A meeting row that could not be read (no getCall) is taken to have it on.
    whiteboards = call.get("WhiteboardsEnabled") is True if isinstance(call, dict) else True
    return status, started_session, whiteboards


async def execute_get_transcript_segments_query(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    call_id = message.get("CallId")
    if not call_id:
        error_message = "callid does not exist"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    # A long meeting's segments span several pages of the table, and a page can
    # come back empty with a nextToken, so pages are read until there is none.
    # The pages are returned as one response of the query's shape. A page that
    # does not carry the list is returned as it came, for the caller to treat
    # as no answer.
    segments: List[Any] = []
    next_token: Optional[str] = None
    while True:
        query = dsl_gql(
            DSLQuery(
                schema.Query.getTranscriptSegmentsWithSentiment.args(
                    callId=call_id, nextToken=next_token
                ).select(
                    schema.TranscriptSegmentsWithSentimentList.TranscriptSegmentsWithSentiment.select(
                        schema.TranscriptSegmentWithSentiment.PK,
                        schema.TranscriptSegmentWithSentiment.SK,
                        schema.TranscriptSegmentWithSentiment.CallId,
                        schema.TranscriptSegmentWithSentiment.Channel,
                        schema.TranscriptSegmentWithSentiment.SegmentId,
                        schema.TranscriptSegmentWithSentiment.StartTime,
                        schema.TranscriptSegmentWithSentiment.EndTime,
                        schema.TranscriptSegmentWithSentiment.Sentiment,
                        schema.TranscriptSegmentWithSentiment.SentimentWeighted,
                    ),
                    schema.TranscriptSegmentsWithSentimentList.nextToken,
                )
            )
        )
        result = await execute_gql_query_with_retries(
            query,
            client_session=appsync_session,
            logger=LOGGER,
        )
        LOGGER.debug(
            "get transcript segments result", extra=dict(query=print_ast(query), result=result)
        )
        page = (result or {}).get("getTranscriptSegmentsWithSentiment")
        if not isinstance(page, dict) or not isinstance(
            page.get("TranscriptSegmentsWithSentiment"), list
        ):
            return result
        segments.extend(page["TranscriptSegmentsWithSentiment"])
        next_token = page.get("nextToken")
        if not next_token:
            break

    return {
        "getTranscriptSegmentsWithSentiment": {
            "TranscriptSegmentsWithSentiment": segments,
            "nextToken": None,
        }
    }


def latest_speech_end_seconds(segments: List[Any]) -> float:
    """The latest EndTime, in seconds, of the final speech segments listed.

    This is how long the meeting has run on the transcript's clock. A meeting's
    final segments arrive in more than one batch, and not in order, so the end
    time of the one segment a batch carries is not it: written as the duration,
    the value stored is whichever batch wrote last.
    """
    latest = 0.0
    for segment in segments:
        if not isinstance(segment, dict) or not is_speech_channel(segment.get("Channel")):
            continue
        try:
            latest = max(latest, float(segment.get("EndTime") or 0.0))
        except (TypeError, ValueError):
            continue
    return latest


async def get_aggregated_sentiment(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Optional[Sentiment]:
    """The meeting's sentiment aggregation, or None if the segments were unreadable."""
    sentiment, _latest_end = await get_sentiment_and_latest_end(
        message=message, appsync_session=appsync_session
    )
    return sentiment


async def get_sentiment_and_latest_end(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Tuple[Optional[Sentiment], float]:
    """The meeting's sentiment aggregation and the latest end of its final speech segments.

    Both come from one read of the meeting's final segments. The aggregation is
    None if the segments were unreadable, and the end time is then 0.0.
    """
    call_id = message.get("CallId")
    if not call_id:
        error_message = "callid does not exist"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    DSLSchema(appsync_session.client.schema)

    try:
        result = await execute_get_transcript_segments_query(
            message=message, appsync_session=appsync_session
        )
    except Exception as error:  # pylint: disable=broad-except
        # The segments could not be read at all -- a response carrying errors
        # arrives from gql as a raised exception rather than as a null field.
        # Letting it out would fail the record, and the transcript segment goes
        # with it: its own write is gathered after this read. The aggregation is
        # recomputed on the next final segment, so it is the cheaper thing to
        # lose. `get_call_details` reads the same meeting earlier in this record
        # and would already have failed it if AppSync were unreachable.
        LOGGER.error(
            "could not read the scored segments for call %s; aggregating nothing - error: [%s]",
            call_id,
            describe_exception(error),
            extra=dict(frames=traceback_frames(error)),
        )
        return None, 0.0

    sentiment_entry_list_by_channel: Dict[ChannelType, SentimentPerChannel] = {}

    # An empty list is a valid answer -- the meeting has no scored segments yet
    # -- and aggregates to nothing. No list at all is not an answer: the caller
    # returns None for it so that nothing is written, because an empty
    # aggregation written with a fresh UpdatedAt passes updateCall's condition
    # and would replace the stored one. Failing instead would fail the record
    # that carried the segment, which is the outcome this read exists to avoid.
    segments = optional_graphql_field(
        result,
        "getTranscriptSegmentsWithSentiment",
        "TranscriptSegmentsWithSentiment",
        logger=LOGGER,
    )
    if segments is None:
        return None, 0.0
    latest_end = latest_speech_end_seconds(segments)

    for segment in segments:
        # The list's element type is nullable, and a null entry carries nothing
        # to aggregate.
        if not isinstance(segment, dict):
            continue
        # A meeting recorded across an upgrade holds both spellings of a channel;
        # they are aggregated as one, under the current name.
        channel = canonical_channel(segment.get("Channel", None))
        if is_speech_channel(channel):
            if segment.get("SentimentWeighted", None):
                LOGGER.debug("Aggregating sentiment entry", extra=without_platform_id(segment))
                sentiment_entry: SentimentEntry = {
                    "Id": segment["SegmentId"],
                    "BeginOffsetMillis": segment["StartTime"] * 1000,
                    "EndOffsetMillis": segment["EndTime"] * 1000,
                    "Sentiment": segment["Sentiment"],
                    "Score": segment["SentimentWeighted"],
                }
                if channel in sentiment_entry_list_by_channel:
                    tmp = sentiment_entry_list_by_channel[channel].get("SentimentList", [])
                    tmp.append(sentiment_entry)
                    sentiment_list_obj = {"SentimentList": tmp}
                else:
                    sentiment_list_obj = {"SentimentList": [sentiment_entry]}

                sentiment_entry_list_by_channel[channel] = sentiment_list_obj

    aggregated_sentiment: Sentiment = {}
    overall_sentiment: Dict[ChannelType, float] = {}
    sentiment_by_period_by_channel: Dict[ChannelType, List[SentimentByPeriodEntry]] = {}

    for channel in sentiment_entry_list_by_channel.keys():
        sentiment_list = sentiment_entry_list_by_channel[channel].get("SentimentList", [])
        sentiment_scores = [i["Score"] for i in sentiment_list]
        sentiment_average = fmean(sentiment_scores) if sentiment_scores else 0

        sentiment_per_quarter = get_sentiment_per_quarter(sentiment_list) if sentiment_list else []

        overall_sentiment[channel] = sentiment_average
        sentiment_by_period_by_channel[channel] = sentiment_per_quarter

    LOGGER.debug("Overall Sentiment: ", extra=dict(DebugOverallSentiment=overall_sentiment))
    LOGGER.debug(
        "Sentiment by Period: ", extra=dict(DebugSentimentByPeriod=sentiment_by_period_by_channel)
    )

    aggregated_sentiment = {
        "OverallSentiment": overall_sentiment,
        "SentimentByPeriod": {"QUARTER": sentiment_by_period_by_channel},
    }

    return aggregated_sentiment, latest_end


async def get_aggregate_call_data(
    message: Dict[str, object],
    appsync_session: AppsyncAsyncClientSession,
    record_latest_end: Optional[float] = None,
) -> Optional[Dict]:
    """The meeting aggregation to write, or None when there is nothing to write.

    ``record_latest_end`` is the latest end time of the final speech segments
    the current Kinesis record carries. Those segments are written after this
    read, so the read may not include them. Without it, ``message`` is taken as
    the record's only segment.
    """
    call_id = message.get("CallId")
    if not call_id:
        error_message = "callid does not exist"
        raise TypeError(error_message)

    sentiment, latest_end = await get_sentiment_and_latest_end(
        message=message, appsync_session=appsync_session
    )
    if sentiment is None:
        # The scored segments could not be read. Writing the aggregation anyway
        # would replace the stored one with an empty aggregation.
        return None

    # The meeting's duration so far: the latest end of all its final speech
    # segments, which the read above returned, or of this record's own final
    # speech segments when one of them ends later still (they may not be
    # readable yet). Both are limited to the speech channels.
    if record_latest_end is None:
        record_latest_end = latest_speech_end_seconds([message])
    total_duration = max(record_latest_end, latest_end) * 1000

    updated_at = message.get("UpdatedAt", datetime.utcnow().astimezone().isoformat())
    event_type = message.get("EventType", "")
    if event_type == "END":
        call_aggregation: Dict[str, object] = {"CallId": call_id, "Sentiment": sentiment}
    else:
        call_aggregation: Dict[str, object] = {
            "CallId": call_id,
            "TotalConversationDurationMillis": total_duration,
            "Sentiment": sentiment,
            "UpdatedAt": updated_at,
        }

    return call_aggregation


async def get_call_aggregation_tasks(
    message: Dict[str, object],
    appsync_session: AppsyncAsyncClientSession,
    record_latest_end: Optional[float] = None,
) -> List[Coroutine]:
    """The updateCallAggregation task for this message, or none to send.

    ``record_latest_end`` is passed through to ``get_aggregate_call_data``.
    """
    call_aggregation = await get_aggregate_call_data(
        message=message, appsync_session=appsync_session, record_latest_end=record_latest_end
    )
    if call_aggregation is None:
        return []

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateCallAggregation.args(input=call_aggregation).select(
                *call_fields(schema)
            )
        )
    )

    tasks = []

    tasks.append(
        execute_gql_query_with_retries(
            query,
            client_session=appsync_session,
            logger=LOGGER,
            should_ignore_exception_fn=is_put_condition_failure,
        ),
    )

    return tasks


async def execute_update_call_aggregation_mutation(
    message: Dict[str, object],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    call_aggregation = await get_aggregate_call_data(
        message=message, appsync_session=appsync_session
    )
    if call_aggregation is None:
        # Same reasoning as get_call_aggregation_tasks: nothing to write beats
        # replacing the stored aggregation with an empty one.
        return {"ok": True}

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateCallAggregation.args(input=call_aggregation).select(
                *call_fields(schema)
            )
        )
    )

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
        should_ignore_exception_fn=is_put_condition_failure,
    )

    query_string = print_ast(query)
    LOGGER.debug("transcript aggregation mutation", extra=dict(query=query_string, result=result))
    return result


def input_declares(appsync_session: AppsyncAsyncClientSession, input_type: str, field: str) -> bool:
    """Whether the schema the API is running declares ``field`` on ``input_type``.

    During a stack update the API can run an older schema than this function's,
    and a field it does not declare would fail the write.
    """
    graphql_type = appsync_session.client.schema.get_type(input_type)
    return field in (getattr(graphql_type, "fields", None) or {})


async def recording_session_field(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    link_field: str,
) -> Dict[str, int]:
    """The capture session a recording link belongs to, as the input field of
    ``link_field`` ("RecordingUrl" or "VideoRecordingUrl") names it:
    ``RecordingUrlSession`` or ``VideoRecordingUrlSession``.

    The meeting page's player plays each session's recording at its place on
    the transcript timeline, so each link is stored with its session
    (Call.RecordingUrlSessions, Call.VideoRecordingUrlSessions). A writer that
    names the session in the event (the Virtual Participant) is taken at its
    word. For one that does not -- the WebSocket transcriber, whose sessions
    reopenMeeting allows, or a Virtual Participant image that predates naming
    it -- the link is taken to belong to the session the meeting is in: a
    recording is uploaded as its session ends, before a rejoin or a reopen can
    start the next. Empty when the meeting could not be read, which stores the link with
    no session rather than a guessed one.
    """
    field = f"{link_field}Session"
    if not input_declares(appsync_session, f"Update{link_field}Input", field):
        return {}
    if "SessionNumber" in message:
        return {field: session_number_of(message)}
    status, started_session = await get_call_state(message, appsync_session)
    return {} if status is None else {field: started_session}


def tell_deletion_a_recording_was_added(message: Dict[str, Any]) -> None:
    """Tell the transcript deletion function a recording link was stored on the meeting.

    A meeting whose recordings were deleted under the Retention settings has
    any recording stored afterwards deleted too: the transcriber stores a
    session's recording after its END, so it can arrive after the summary, and
    a rejoined meeting's later session adds more. The function returns at once
    for a meeting whose recordings have not been deleted. Not wrapped in a
    try, as the END's invoke is not: a failure to queue it fails the record,
    which is redelivered, rather than leaving a recording that should not be
    kept. Writing the link again on the redelivery appends it a second time,
    which every reader of the link lists allows for.
    """
    if not TRANSCRIPT_DELETION_FUNCTION_ARN:
        return
    LAMBDA_HOOK_CLIENT.invoke(
        FunctionName=TRANSCRIPT_DELETION_FUNCTION_ARN,
        InvocationType="Event",
        Payload=json.dumps({"CallId": message.get("CallId"), "Trigger": "recording-added"}),
    )


async def execute_add_s3_recording_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    retry_put_condition: bool = True,
) -> Dict:
    """Adds the meeting's recording link. See :func:`put_condition_handling`."""
    recording_url = message.get("RecordingUrl")
    if not recording_url:
        error_message = "recording url doesn't exist in add s3 recording url event"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)
    session_field = await recording_session_field(message, appsync_session, "RecordingUrl")

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateRecordingUrl.args(
                input={**message, "RecordingUrl": recording_url, **session_field}
            ).select(*call_fields(schema))
        )
    )

    result = await execute_meeting_write(
        query, message, appsync_session, retry_put_condition, "updateRecordingUrl"
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


async def execute_update_capture_context_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    """Sets the capture context fields an UPDATE_CAPTURE_CONTEXT event carries.

    Sent after START when the meeting is transcribed by another engine than the
    one START named. The write is conditional on the meeting existing, so an
    event processed before its START in the same batch fails and is redelivered.
    """
    call_id = message.get("CallId")
    fields = capture_context_fields(message)
    if not call_id or not fields:
        error_message = "update capture context event has no CallId or no field to set"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateCaptureContext.args(input={"CallId": call_id, **fields}).select(
                schema.Call.CallId,
                schema.Call.CaptureSource,
                schema.Call.TranscriptionEngine,
                schema.Call.TranscriptionLanguage,
                schema.Call.SpeakerSeparation,
            )
        )
    )

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


async def execute_update_transcription_pause_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    """Sets Call.TranscriptionPause from an UPDATE_TRANSCRIPTION_PAUSE event.

    Sent by a Virtual Participant when someone pauses or resumes transcription
    with the meeting chat commands. Published to onUpdateCall, so the meeting
    page shows or hides its pause banner as it happens; the selection carries
    the usual Call fields so the update reads like the pipeline's others.
    """
    call_id = message.get("CallId")
    state = transcription_pause_state(message, _now_iso())
    if not call_id or state is None:
        error_message = "update transcription pause event has no CallId or no Paused flag"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateTranscriptionPause.args(
                input={"CallId": call_id, "TranscriptionPause": state}
            ).select(*call_fields(schema), schema.Call.TranscriptionPause)
        )
    )

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


async def execute_add_s3_video_recording_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    retry_put_condition: bool = True,
) -> Dict:
    """Adds the meeting's video recording link. See :func:`put_condition_handling`."""
    video_recording_url = message.get("VideoRecordingUrl")
    if not video_recording_url:
        error_message = "video recording url doesn't exist in add s3 video recording url event"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)
    session_field = await recording_session_field(message, appsync_session, "VideoRecordingUrl")

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateVideoRecordingUrl.args(
                input={**message, "VideoRecordingUrl": video_recording_url, **session_field}
            ).select(*call_fields(schema))
        )
    )

    result = await execute_meeting_write(
        query, message, appsync_session, retry_put_condition, "updateVideoRecordingUrl"
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


async def execute_add_video_keyframe_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    """Store one key frame of the shared screen on the meeting (ADD_VIDEO_KEYFRAME).

    The frame takes the meeting's Owner and SharedWith, read here rather than
    trusted from the event, so it is visible to the people who can see the
    transcript; see keyframe_input.py. A meeting that is not there yet fails the
    record, which is redelivered, as a transcript segment's would be.

    An event that can never be stored -- a field missing or of the wrong kind --
    is logged and dropped rather than raised: raising reports the record for
    redelivery, and it would fail the same way every time while holding up the
    rest of its shard (see the failure policy in batch_item_failures.py).
    """
    try:
        keyframe = build_keyframe_input(
            message,
            owner=None,
            shared_with=None,
            # Key frames are not deleted with the transcript, so they keep the
            # transcript retention period in full.
            expires_after=get_transcription_ttl(limited_by_deletion=False),
        )
    except KeyframeEventError as error:
        LOGGER.error(
            "dropping an ADD_VIDEO_KEYFRAME event that cannot be stored: %s",
            error,
            extra=dict(call_id=message.get("CallId"), frame_id=message.get("FrameId")),
        )
        return {"ok": False, "Dropped": True}

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    access_query = dsl_gql(
        DSLQuery(
            schema.Query.getCall.args(CallId=keyframe["CallId"]).select(
                schema.Call.CallId,
                schema.Call.Owner,
                schema.Call.SharedWith,
            )
        )
    )
    access = await execute_gql_query_with_retries(
        access_query,
        client_session=appsync_session,
        logger=LOGGER,
    )
    call = require_graphql_field(access, "getCall", logger=LOGGER)
    for field in ("Owner", "SharedWith"):
        if call.get(field) is not None:
            keyframe[field] = call[field]

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.addVideoKeyframe.args(input=keyframe).select(
                *video_keyframe_fields(schema)
            )
        )
    )
    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )
    LOGGER.debug("video keyframe stored", extra=dict(frame_id=keyframe["FrameId"]))
    queue_keyframe_text(keyframe)
    return result


def queue_keyframe_text(keyframe: Mapping[str, Any]) -> None:
    """Have the frame's text read, asynchronously, once it is stored.

    Fire-and-forget, as the agenda pass: nothing in this batch waits on it, and
    a frame without its text is handled by every reader. The extractor skips a
    frame that already has its text, so a redelivered event costs nothing.
    """
    if not KEYFRAME_TEXT_EXTRACTOR_ARN:
        return
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=KEYFRAME_TEXT_EXTRACTOR_ARN,
            InvocationType="Event",
            Payload=json.dumps(
                {
                    "CallId": keyframe["CallId"],
                    "FrameId": keyframe["FrameId"],
                    "ImageUrl": keyframe["ImageUrl"],
                }
            ),
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue the text read of a key frame; continuing",
            extra=dict(call_id=keyframe.get("CallId"), frame_id=keyframe.get("FrameId")),
        )


async def execute_add_chat_attachment_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    """Store one chat attachment on the meeting (ADD_CHAT_ATTACHMENT).

    As a key frame: the attachment takes the meeting's Owner and SharedWith,
    read here rather than trusted from the event, so it is visible to the people
    who can see the transcript; see attachment_input.py. Unlike a key frame it
    takes the transcript's own expiry, shortened while transcripts are deleted
    after the summary, because it is deleted with the transcript. A meeting that
    is not there yet fails the record, which is redelivered.

    An event that can never be stored is logged and dropped rather than raised,
    for the reason given in execute_add_video_keyframe_mutation.
    """
    try:
        attachment = build_attachment_input(
            message,
            owner=None,
            shared_with=None,
            # Kept by a transcript deletion with the raw_content scope.
            expires_after=get_transcription_ttl(drawn_content=True),
        )
    except AttachmentEventError as error:
        LOGGER.error(
            "dropping an ADD_CHAT_ATTACHMENT event that cannot be stored: %s",
            error,
            extra=dict(call_id=message.get("CallId"), attachment_id=message.get("AttachmentId")),
        )
        return {"ok": False, "Dropped": True}

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    access_query = dsl_gql(
        DSLQuery(
            schema.Query.getCall.args(CallId=attachment["CallId"]).select(
                schema.Call.CallId,
                schema.Call.Owner,
                schema.Call.SharedWith,
            )
        )
    )
    access = await execute_gql_query_with_retries(
        access_query,
        client_session=appsync_session,
        logger=LOGGER,
    )
    call = require_graphql_field(access, "getCall", logger=LOGGER)
    for field in ("Owner", "SharedWith"):
        if call.get(field) is not None:
            attachment[field] = call[field]

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.addChatAttachment.args(input=attachment).select(
                schema.ChatAttachment.PK,
                schema.ChatAttachment.SK,
                schema.ChatAttachment.CallId,
                schema.ChatAttachment.AttachmentId,
                schema.ChatAttachment.Status,
            )
        )
    )
    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )
    LOGGER.debug("chat attachment stored", extra=dict(attachment_id=attachment["AttachmentId"]))
    if attachment.get("Summarize"):
        queue_attachment_summary(attachment)
    return result


def queue_attachment_summary(attachment: Mapping[str, Any]) -> None:
    """Have the attachment's title and summary written, asynchronously, once it is stored.

    Fire-and-forget, as the key frame text: nothing in this batch waits on it,
    and an attachment without a title is shown by its file name. The summarizer
    skips an attachment that already has one, so a redelivered event costs
    nothing.
    """
    if not CHAT_ATTACHMENT_SUMMARIZER_ARN:
        return
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=CHAT_ATTACHMENT_SUMMARIZER_ARN,
            InvocationType="Event",
            Payload=json.dumps(
                {"CallId": attachment["CallId"], "AttachmentId": attachment["AttachmentId"]}
            ),
        )
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue the summary of a chat attachment; continuing",
            extra=dict(
                call_id=attachment.get("CallId"), attachment_id=attachment.get("AttachmentId")
            ),
        )


async def meeting_holds_action_items(
    message: Mapping[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> bool:
    """Whether the meeting holds action items an earlier summary listed.

    Read only for a summary that came without a list. False when the API's
    schema has no Call.ActionItems or the meeting cannot be read: the summary is
    then stored as before, and its items, if any, stay until the next summary
    or Regenerate.
    """
    call_id = message.get("CallId")
    schema_document = appsync_session.client.schema
    if not call_id or not schema_document:
        return False
    schema = DSLSchema(schema_document)
    if "ActionItems" not in schema.Call._type.fields:
        return False
    query = dsl_gql(
        DSLQuery(
            schema.Query.getCall.args(CallId=call_id).select(
                schema.Call.CallId,
                schema.Call.ActionItems.select(schema.ActionItem.Text),
            )
        )
    )
    try:
        result = await execute_gql_query_with_retries(
            query, client_session=appsync_session, logger=LOGGER
        )
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.warning(
            "ADD_SUMMARY: could not read the meeting's action items; the summary is "
            "stored without clearing them - error: [%s]",
            describe_exception(error),
            extra=dict(call_id=call_id),
        )
        return False
    call = result.get("getCall") if isinstance(result, dict) else None
    items = call.get("ActionItems") if isinstance(call, dict) else None
    return isinstance(items, list) and len(items) > 0


async def execute_add_call_summary_text_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    """Store the end-of-meeting summary, and the outcome of the run beside it.

    A run that produced nothing usable -- the summariser's placeholder text, its
    answer for a meeting with nothing to summarise, or none -- stores no text. The input field is required, so it is sent blank,
    and updateCall.request.vtl writes no attribute for a blank value: whatever
    the meeting already holds stays, and the state says the run failed, which
    is what the meeting page shows alongside its Regenerate action; or, for a
    meeting with nothing to summarise, that the summary is empty.
    """
    calltext = message.get("CallSummaryText", None)
    call_summary_text = ""
    if summary_was_produced(calltext):
        call_summary_text = calltext
    # Action items belong to the summary they were listed with: none is stored
    # without it.
    inputs = {key: value for key, value in message.items() if key != "ActionItems"}
    if call_summary_text and isinstance(message.get("ActionItems"), list):
        inputs["ActionItems"] = message["ActionItems"]
    elif call_summary_text and await meeting_holds_action_items(message, appsync_session):
        # A summary that came with no list (a summary function that lists none,
        # such as a custom one under the LAMBDA option) clears a list an earlier
        # summary left, as Regenerate does (summary_regenerator.outcome_extras).
        # A meeting that holds none is written no list, so it stays without one.
        # The Bedrock summarizer already answers [] for a meeting that holds
        # items, so for it this read finds none; the record does not say which
        # summary function answered, so the read is made for every summary
        # without a list (one getCall per meeting end).
        inputs["ActionItems"] = []

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.addCallSummaryText.args(
                input={
                    **inputs,
                    "CallSummaryText": call_summary_text,
                    "CallSummaryState": summary_outcome_state(calltext, message),
                }
            ).select(*call_fields(schema))
        )
    )

    # A rejected condition is answered with SUMMARY_NOT_STORED rather than
    # retried: retrying cannot make a meeting row appear, and the record would
    # otherwise be failed and redelivered, holding up every record behind it on
    # the shard. The ADD_SUMMARY branch says which of the two cases it was.
    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
        should_ignore_exception_fn=is_put_condition_failure,
        ignored_exception_response=SUMMARY_NOT_STORED,
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


def was_summary_not_stored(add_call_summary_text_result: Any) -> bool:
    """Whether an addCallSummaryText result is the resolver having rejected the write.

    True only for :data:`SUMMARY_NOT_STORED`, which
    :func:`execute_add_call_summary_text_mutation` returns in place of a result
    when ``updateCall.request.vtl``'s condition was not met.
    """
    return bool(
        isinstance(add_call_summary_text_result, Mapping)
        and add_call_summary_text_result.get("SummaryNotStored")
    )


async def log_summary_not_stored(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> None:
    """Record why a summary was dropped, telling a removed meeting from a stale write.

    ``updateCall.request.vtl`` conditions the write on
    ``attribute_exists(#PK) AND #UpdatedAt < :UpdatedAt``. The summary event
    carries no ``UpdatedAt``, so the template stamps the write with the
    resolver's own clock, and the first half is the one expected to fail: the
    meeting was deleted between its end and its summary arriving, by a user or
    by an integration test that removes its own meeting when it has checked it.
    Nothing is left to attach the summary to, so that is logged at info. The
    read that tells the two apart is fail-open and logs its own error when it
    fails, so an unreadable status is reported the same way as a missing row.

    A meeting that is still stored means the second half failed: the row holds
    an ``UpdatedAt`` at or after the resolver's clock. Nothing in the pipeline
    is meant to write one, so that is logged as a warning, naming the meeting;
    its summary state stays as it was.
    """
    call_id = message.get("CallId")
    status = await get_call_status(message=message, appsync_session=appsync_session)
    if status is None:
        LOGGER.info(
            "ADD_SUMMARY: the meeting is not stored (or its status could not be read), "
            "so there is nothing to attach the summary to; dropping the event",
            extra=dict(call_id=call_id),
        )
    else:
        LOGGER.warning(
            "ADD_SUMMARY: the meeting's record was updated at or after the summary's "
            "write time, so the summary was not stored; dropping the event",
            extra=dict(call_id=call_id, status=status),
        )


async def execute_add_agent_assist_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    LOGGER.debug("Add Agent Assist Mutation message: %s", json.dumps(without_platform_id(message)))
    query = dsl_gql(
        DSLMutation(
            schema.Mutation.addTranscriptSegment.args(input=message).select(
                *transcript_segment_fields(schema),
            )
        )
    )

    LOGGER.debug("Executing QUERY: %s", query)

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


async def execute_update_agent_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    agentId = message.get("AgentId")
    if not agentId:
        error_message = "AgentId doesn't exist in UPDATE_AGENT event"
        raise TypeError(error_message)

    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")
    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLMutation(
            schema.Mutation.updateAgent.args(input={**message, "AgentId": agentId}).select(
                *call_fields(schema)
            )
        )
    )

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )

    query_string = print_ast(query)
    LOGGER.debug("query result", extra=dict(query=query_string, result=result))

    return result


##########################################################################
# Transcript Lambda Hook
# User provided function should return a copy of the input event with
# optionally modified "Transcript" field (to support custom redaction or
# other transcript manipulation.
# The original transcript can be optionally returned as "OriginalTranscript"
# to be used as input for Agent Assist bot or Lambda, otherwise "Transcript"
# field is used for Agent Assist input.
##########################################################################


def without_platform_id(segment: Any) -> Any:
    """A segment without its ``PlatformParticipantId``, for a log line or a hook.

    The meeting platform's participant id is a personal identifier stored on
    the segment only (docs/meeting-consent.md#which-speaker-gave-a-reply); it
    is not written to the processor's own log lines nor sent to a Transcript
    Lambda hook.
    """
    if isinstance(segment, dict) and "PlatformParticipantId" in segment:
        return {k: v for k, v in segment.items() if k != "PlatformParticipantId"}
    return segment


def invoke_transcript_lambda_hook(message: Dict[str, Any]):
    if not message.get("IsPartial") or not transcript_hook_nonpartial_only():
        platform_id = message.get("PlatformParticipantId")
        message = without_platform_id(message)
        LOGGER.debug("Transcript Lambda Hook Arn: %s", TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN)
        LOGGER.debug("Transcript Lambda Hook Request: %s", message)
        lambda_response = LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN,
            InvocationType="RequestResponse",
            Payload=json.dumps(message),
        )
        LOGGER.debug("Transcript Lambda Hook Response: ", extra=lambda_response)
        try:
            message = json.loads(lambda_response.get("Payload").read().decode("utf-8"))
        except Exception as error:
            LOGGER.error(
                "Transcript Lambda Hook result payload parsing exception. Lambda must return JSON object with (modified) input event fields",
                extra=error,
            )
        # A hook written for an earlier version may hand back an older channel name.
        if isinstance(message, dict) and message.get("Channel"):
            message["Channel"] = canonical_channel(message["Channel"])
        # The id the hook was not given goes back on the segment it returned.
        if platform_id and isinstance(message, dict):
            message["PlatformParticipantId"] = platform_id
    return message


def queue_agenda_derivation(call_id: str) -> None:
    """Queue the automatic agenda pass for a meeting, fire-and-forget.

    Asynchronous for the reason the end-of-meeting speaker-naming invoke is: a
    synchronous one would hold up every other record in the batch, live segments
    for other meetings included, for the length of a model call. The deriver
    decides for itself whether the pass is still wanted -- the meeting may have
    an agenda, or another environment may already have run it -- so queueing it
    a few times over costs only a conditional write each. A failure to queue is
    logged and the segment processed regardless: an agenda is an enhancement.
    """
    # Bounded: a warm environment sees meeting after meeting. Forgetting them
    # all costs at most a repeat queue each, which the deriver's claim absorbs.
    if len(AGENDA_PASS_QUEUED) >= 5000:
        AGENDA_PASS_QUEUED.clear()
    AGENDA_PASS_QUEUED.add(call_id)
    try:
        LAMBDA_HOOK_CLIENT.invoke(
            FunctionName=AGENDA_DERIVER_ARN,
            InvocationType="Event",
            Payload=json.dumps({"CallId": call_id, "Trigger": "auto"}),
        )
        LOGGER.debug("Queued the automatic agenda pass", extra=dict(call_id=call_id))
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception(
            "Could not queue the automatic agenda pass; continuing",
            extra=dict(call_id=call_id),
        )


async def get_call_details(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
) -> Dict:
    if not appsync_session.client.schema:
        raise ValueError("invalid AppSync schema")

    global CUSTOMER_PHONE_NUMBER
    global CALL_ID

    schema = DSLSchema(appsync_session.client.schema)

    query = dsl_gql(
        DSLQuery(
            schema.Query.getCall.args(CallId=message["CallId"]).select(
                *call_fields(schema),
                schema.Call.TranscriptDeletedAt,
                *guidance_field(schema),
                *whiteboards_field(schema),
                *playbook_field(schema),
            )
        )
    )

    result = await execute_gql_query_with_retries(
        query,
        client_session=appsync_session,
        logger=LOGGER,
    )

    # Required, not optional: every field returned below comes from the meeting
    # record, so a response without one leaves nothing to return. Raising fails
    # the Kinesis record, which the event source mapping redelivers and finally
    # describes to its on-failure destination -- the opposite of returning blanks
    # and reporting success.
    call = require_graphql_field(result, "getCall", logger=LOGGER)
    LOGGER.debug("Get Call result %s", json.dumps(call))

    # CallId is required because it is how the caller names the meeting. The
    # other three the schema declares nullable, so a stored meeting with any of
    # them unset is a response this has to return.
    CALL_ID = require_graphql_field(call, "CallId", logger=LOGGER)
    CUSTOMER_PHONE_NUMBER = call.get("CustomerPhoneNumber")
    call_summary = call.get("CallSummaryText", "")
    people_can_access = call.get("SharedWith", None)

    details = dict(
        CustomerPhoneNumber=CUSTOMER_PHONE_NUMBER,
        CallId=CALL_ID,
        CallDataStream=CALL_DATA_STREAM_NAME,
        CallSummaryText=call_summary,
        Owner=call.get("Owner"),
        SharedWith=people_can_access,
        DetectedLanguages=call.get("DetectedLanguages"),
    )
    # Only when set, so the post-call hook's payload is unchanged otherwise.
    if call.get("TranscriptDeletedAt"):
        details["TranscriptDeletedAt"] = call["TranscriptDeletedAt"]
    if call.get("GuidanceEnabled") is True:
        details["GuidanceEnabled"] = True
    if call.get("WhiteboardsEnabled") is True:
        details["WhiteboardsEnabled"] = True
    if isinstance(call.get("Playbook"), dict) and call["Playbook"].get("SkillId"):
        details["HasPlaybook"] = True
    return details


def guidance_field(schema: DSLSchema) -> tuple:
    """Call.GuidanceEnabled, when the schema the API is running declares it.

    Conditional for the reason graphql_helpers.call_fields gives: during a stack
    update the running schema can be older than this function.
    """
    # pylint: disable-next=protected-access
    if "GuidanceEnabled" in schema.Call._type.fields:
        return (schema.Call.GuidanceEnabled,)
    return ()


def playbook_field(schema: DSLSchema) -> tuple:
    """Call.Playbook's SkillId, when the schema the API is running declares it (see guidance_field)."""
    # pylint: disable-next=protected-access
    if "Playbook" in schema.Call._type.fields:
        return (schema.Call.Playbook.select(schema.CallPlaybook.SkillId),)
    return ()


def whiteboards_field(schema: DSLSchema) -> tuple:
    """Call.WhiteboardsEnabled, when the schema the API is running declares it (see guidance_field)."""
    # pylint: disable-next=protected-access
    if "WhiteboardsEnabled" in schema.Call._type.fields:
        return (schema.Call.WhiteboardsEnabled,)
    return ()


##########################################################################
# Fix CamelCasing from Chime
##########################################################################


##########################################################################
# merge dicts
##########################################################################


##########################################################################
# check for agent assist wake phrase
##########################################################################
##########################################################################
# Main event processing
##########################################################################


def may_drop_for_a_meeting_not_stored(
    message: Dict[str, Any],
    calls_started_in_batch: Optional[AbstractSet[str]],
) -> bool:
    """Whether a failure of this record may be dropped once its meeting proves absent.

    Only for an event that acts on an existing meeting (anything but START), and
    only when the batch is known not to create that meeting: see
    :func:`pure.call_ids_started_in`. With no batch context (``None``) the answer
    is no, and a failure is reported as it always was.
    """
    if calls_started_in_batch is None:
        return False
    try:
        event = normalize_event_keys(message)
    except (TypeError, ValueError, AttributeError, IndexError):
        return False
    call_id = event.get("CallId")
    if not isinstance(call_id, str) or not call_id:
        return False
    if event.get("EventType") in START_EVENT_TYPES:
        return False
    return call_id not in calls_started_in_batch


async def is_meeting_not_stored(
    call_id: str,
    appsync_session: AppsyncAsyncClientSession,
) -> bool:
    """True only when a read of the meeting succeeds and finds no meeting record.

    ``getCall`` is an eventually consistent DynamoDB read, which DynamoDB
    documents as usually consistent within a second, so the read waits
    :data:`NOT_STORED_CONFIRMATION_DELAY_SECONDS` first: a meeting created a
    moment ago is not taken for one that is gone. A read that fails, or answers
    in any shape other than a null ``getCall``, is not an answer, and the caller
    reports the record's failure as before.
    """
    if not appsync_session.client.schema:
        return False
    await asyncio.sleep(NOT_STORED_CONFIRMATION_DELAY_SECONDS)
    return await read_meeting_presence(call_id, appsync_session) is False


async def read_meeting_presence(
    call_id: Any,
    appsync_session: AppsyncAsyncClientSession,
) -> Optional[bool]:
    """Whether the meeting record is stored: True, False, or None when unknown.

    False only for a read that succeeded and answered with a null ``getCall``.
    A read that fails, or a response in any other shape, is None, which every
    caller treats as it would a stored meeting.
    """
    if not isinstance(call_id, str) or not call_id or not appsync_session.client.schema:
        return None
    schema = DSLSchema(appsync_session.client.schema)
    query = dsl_gql(DSLQuery(schema.Query.getCall.args(CallId=call_id).select(schema.Call.CallId)))
    try:
        result = await execute_gql_query_with_retries(
            query,
            client_session=appsync_session,
            logger=LOGGER,
        )
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.warning(
            "could not read meeting %s to tell whether it is stored - error: [%s]",
            call_id,
            describe_exception(error),
        )
        return None
    if not isinstance(result, dict) or "getCall" not in result:
        return None
    return result["getCall"] is not None


async def execute_process_event_api_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    agent_assist_args: Dict[str, Any],
    sentiment_analysis_args: Dict[str, Any],
    calls_started_in_batch: Optional[AbstractSet[str]] = None,
) -> Dict[Literal["successes", "errors"], List]:
    """Applies one Kinesis record, dropping it if its meeting is no longer stored.

    A record that raises is reported to the event source mapping, which holds
    the shard's checkpoint at it and redelivers it, and every later record of
    the meetings sharing that shard, until it succeeds or its retries run out.
    An event for a meeting that has been deleted (by its owner, or by an
    integration test removing the meeting it checked) can never succeed, so
    holding the shard for it only delays other meetings. When such a record
    fails, the meeting is read once more; if it is not stored, the record is
    logged and dropped instead of reported.

    ``calls_started_in_batch`` is the set of meetings this batch creates
    (:func:`pure.call_ids_started_in`). An event for one of them can run before
    its meeting's START has stored the record, so its failures are reported as
    before, and its writes keep their retries; so is every failure when the set
    is not given. For any other meeting the meeting status and recording link
    writes are not retried in the function when their resolver's condition
    rejects them, because that condition is what a missing meeting record fails.
    """
    may_drop = may_drop_for_a_meeting_not_stored(message, calls_started_in_batch)
    try:
        return await _process_event_api_mutation(
            message=message,
            appsync_session=appsync_session,
            agent_assist_args=agent_assist_args,
            sentiment_analysis_args=sentiment_analysis_args,
            retry_put_condition=not may_drop,
        )
    # Every path re-raises except the one that has confirmed the meeting is gone.
    except Exception as error:  # pylint: disable=broad-exception-caught
        if not may_drop:
            raise
        event = normalize_event_keys(message)
        call_id = event["CallId"]
        if not await is_meeting_not_stored(call_id, appsync_session):
            raise
        LOGGER.info(
            "%s event for a meeting that is not stored; dropping the record rather than "
            "failing it, since redelivery cannot succeed - error: [%s]",
            event.get("EventType"),
            describe_exception(error),
            extra={"call_id": call_id},
        )
        return {"successes": [MEETING_NOT_STORED], "errors": []}


async def _process_event_api_mutation(
    message: Dict[str, Any],
    appsync_session: AppsyncAsyncClientSession,
    agent_assist_args: Dict[str, Any],
    sentiment_analysis_args: Dict[str, Any],
    retry_put_condition: bool = True,
) -> Dict[Literal["successes", "errors"], List]:
    """Executes AppSync API Mutation. See :func:`execute_process_event_api_mutation`."""
    # pylint: disable=global-statement
    global IS_LAMBDA_AGENT_ASSIST_ENABLED
    # pylint: enable=global-statement

    IS_LAMBDA_AGENT_ASSIST_ENABLED = agent_assist_args.get("is_lambda_agent_assist_enabled")

    return_value: Dict[Literal["successes", "errors"], List] = {
        "successes": [],
        "errors": [],
    }

    # normalize the casing, and merge the Metadata in
    message = normalize_event_keys(message)

    event_type_map = dict(
        STARTED="START",
        START="START",
        COMPLETED="END",
        END="END",
        SEGMENTS="ADD_TRANSCRIPT_SEGMENT",
        ADD_TRANSCRIPT_SEGMENT="ADD_TRANSCRIPT_SEGMENT",
        FAILED="ERRORED",
        UPDATE_AGENT="UPDATE_AGENT",
        ADD_SUMMARY="ADD_SUMMARY",
        ADD_AGENT_ASSIST="ADD_AGENT_ASSIST",
        ADD_S3_RECORDING_URL="ADD_S3_RECORDING_URL",
        ADD_S3_VIDEO_RECORDING_URL="ADD_S3_VIDEO_RECORDING_URL",
        ADD_VIDEO_KEYFRAME="ADD_VIDEO_KEYFRAME",
        ADD_CHAT_ATTACHMENT="ADD_CHAT_ATTACHMENT",
        UPDATE_CAPTURE_CONTEXT="UPDATE_CAPTURE_CONTEXT",
        UPDATE_TRANSCRIPTION_PAUSE="UPDATE_TRANSCRIPTION_PAUSE",
    )

    msg_event_type = message.get("EventType", "")
    event_type = event_type_map.get(msg_event_type, "")

    if event_type == "":
        # This is possibly a message from Flume. Let's fix the message if it is
        if message.get("TranscriptEvent", "") != "":
            message["EventType"] = "ADD_TRANSCRIPT_SEGMENT"
            event_type = "ADD_TRANSCRIPT_SEGMENT"

    message["EventType"] = event_type
    # default expiration for meeting (note: transcript segments can have a different - earlier - expiration)
    message["ExpiresAfter"] = get_meeting_ttl()

    LOGGER.debug("Process event. eventType: %s, callId: %s", event_type, message.get("CallId", ""))

    if event_type == "START":
        # CREATE CALL
        LOGGER.debug("CREATE CALL")
        # Live guidance for the new meeting: a Virtual Participant's choice,
        # else the deployment's On for new meetings, stored as true or false.
        if not isinstance(message.get("GuidanceEnabled"), bool) and input_declares(
            appsync_session, "CreateCallInput", "GuidanceEnabled"
        ):
            default_on, _interval, available = live_guidance_settings()
            message["GuidanceEnabled"] = default_on and available
        # The whiteboards' assistant for the new meeting: a choice the event
        # carries, else the deployment's On for new meetings.
        if not isinstance(message.get("WhiteboardsEnabled"), bool) and input_declares(
            appsync_session, "CreateCallInput", "WhiteboardsEnabled"
        ):
            default_on, _interval, available = meeting_whiteboards_settings()
            message["WhiteboardsEnabled"] = default_on and available
        # The meeting playbook, applied once the meeting exists.
        playbook = playbook_for_start(message)
        response = await execute_create_call_mutation(
            message=message, appsync_session=appsync_session
        )

        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)
            # Counted on the same condition as the start-of-call hook below, and
            # for the same reason: a redelivered START must not read as a second
            # meeting. Kept out of the hook's own branch because the count is
            # wanted whether or not a deployment configures a hook.
            #
            # Inside the success branch, matching the END branch below. A
            # non-duplicate failure raises rather than being returned here, so
            # in practice this line is unreachable with an exception in hand --
            # but the branch above shows the contract allows one, and a meeting
            # that could not be created has not started.
            if not was_already_created(response):
                METRICS.count(metric_names.MEETINGS_STARTED)
                await meeting_event_publisher.meeting_started(
                    message, session_number_of(message), appsync_session, LOGGER
                )
                # Requests to be added kept on the Virtual Participant before
                # its meeting existed, now shown on the meeting.
                await participant_list_requests.publish_vp_requests(
                    message, appsync_session, LOGGER
                )
                if playbook and MEETING_WHITEBOARDS_ARN:
                    queue_playbook_apply(
                        str(message.get("CallId")),
                        *playbook,
                        str(message.get("Owner") or message.get("AgentId") or ""),
                    )

        # A later capture session of a meeting that already exists: its owner or
        # an Admin rejoined it (docs/virtual-participant.md#rejoin), which allowed
        # this session number on the meeting record. startCallSession makes the
        # meeting live again, once; a redelivered START, or a START of the first
        # session, finds the meeting already created and changes nothing. Not
        # counted as a meeting started: it is the same meeting.
        session_started = False
        if was_already_created(response) and session_number_of(message) > 1:
            session_started = was_session_started(
                await execute_start_call_session_mutation(
                    message=message, appsync_session=appsync_session
                )
            )
            LOGGER.info(
                "START event for capture session %s of a meeting that already exists: %s",
                session_number_of(message),
                "the meeting is live again" if session_started else "the session was not started",
                extra=dict(call_id=message.get("CallId")),
            )
            if not session_started:
                await end_rejoined_vp_of_deleted_meeting(
                    message=message, appsync_session=appsync_session
                )
            else:
                # A reopened meeting's later session is a Meeting Started of its
                # own, carrying the session number; it is not a second meeting.
                await meeting_event_publisher.meeting_started(
                    message, session_number_of(message), appsync_session, LOGGER
                )

        # The meeting is being captured again, so a transcript deletion
        # scheduled when it last ended is cancelled now -- not when the rejoin
        # was asked for, since a session that never starts (its launch failed,
        # or it was not admitted) leaves the meeting ended and must leave its
        # deletion in place too. startCallSession is refused once the transcript
        # is deleted, so this is never reached for a meeting whose deletion has
        # run. The session's END schedules the deletion afresh.
        #
        # Fire-and-forget, and kept out of the record's outcome: the session
        # has started, a redelivery would not start it again, and so would not
        # reach this either. A failure to queue the cancel is logged instead.
        if session_started and TRANSCRIPT_DELETION_FUNCTION_ARN:
            try:
                LAMBDA_HOOK_CLIENT.invoke(
                    FunctionName=TRANSCRIPT_DELETION_FUNCTION_ARN,
                    InvocationType="Event",
                    # The session, so a cancel handled after the session's own
                    # END has rescheduled the deletion leaves it alone.
                    Payload=json.dumps(
                        {
                            "CallId": message.get("CallId"),
                            "Trigger": "meeting-reopened",
                            "SessionNumber": session_number_of(message),
                        }
                    ),
                )
            except Exception:  # pylint: disable=broad-except
                LOGGER.exception(
                    "START: could not tell the transcript deletion function the meeting "
                    "was reopened; a deletion scheduled when it last ended still applies",
                    extra=dict(call_id=message.get("CallId")),
                )

        # At most once per meeting. Redelivery is routine on this stream -- the
        # END branch below explains why -- and a deployment's own start-of-call
        # hook would read a second invocation as a second meeting starting.
        #
        # At most, not exactly: a rejected condition is read as "somebody already
        # created this meeting", and it is also what a first delivery sees when
        # its own earlier attempt stored the meeting and then came back as a
        # transport error, or when the invoke below raised after the meeting was
        # created and the record came back. Delivering the hook exactly once
        # needs a durable record of having delivered it, which this does not
        # have; skipping it is the safer of the two mistakes, because invoking it
        # twice is visible in whatever the hook does.
        #
        # A rejoined meeting's new session invokes it once more, with the
        # session number, on the same once-only condition: the session started.
        if START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN and (
            not was_already_created(response) or session_started
        ):
            payload = dict(
                CustomerPhoneNumber=CUSTOMER_PHONE_NUMBER,
                CallId=CALL_ID,
                CallDataStream=CALL_DATA_STREAM_NAME,
            )
            if session_started:
                payload["SessionNumber"] = session_number_of(message)
            LAMBDA_HOOK_CLIENT.invoke(
                FunctionName=START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN,
                InvocationType="Event",
                Payload=json.dumps(payload),
            )
        elif START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN:
            LOGGER.info(
                "START event for a meeting that is already created; not invoking the "
                "start-of-call hook again",
                extra=dict(call_id=message.get("CallId")),
            )

    elif event_type in [
        "END",
    ]:
        LOGGER.debug("END Event: update status")
        # Read the status before anything here writes ENDED, so a redelivered END
        # is distinguishable from the first one. The event source mapping reports
        # partial batch failures, which means every record from a failing record
        # onwards is redelivered; the summary orchestrator is not idempotent, so
        # invoking it again would produce a second summary and a second
        # ADD_SUMMARY write for the same meeting.
        current_status, started_session, whiteboards_on = await get_call_end_state(
            message=message, appsync_session=appsync_session
        )
        was_already_ended = current_status == "ENDED"

        # The END of an earlier capture session, arriving after a rejoin has
        # started a later one (a redelivery, or the earlier participant still
        # shutting down), must not end the live session. The Virtual
        # Participant, the End button and the WebSocket transcriber name the
        # session in every END, the first session's included. One that names
        # none -- a transcriber session that added to an existing meeting
        # without naming a session (a reconnect that reached another task),
        # the stale meeting reaper, or a Virtual Participant of an earlier
        # release -- is taken to be the current session's.
        if "SessionNumber" in message and session_number_of(message) < started_session:
            LOGGER.info(
                "END event for capture session %s of a meeting now in session %s; ignored",
                session_number_of(message),
                started_session,
                extra=dict(call_id=message.get("CallId")),
            )
            return_value["successes"].append({"ok": True, "StaleSession": True})
            return return_value

        # Name the separated voices once at the end of the meeting.
        #
        # Only when summaries are OFF. When they are on, the summary orchestrator
        # runs the naming pass itself, synchronously, immediately before
        # summarising -- which is what gets the names into the summary. Doing it
        # from here as well would pay for a second model call for nothing.
        #
        # Fire-and-forget deliberately. A synchronous invoke here would block this
        # event loop, and with it every other record in the same Kinesis batch
        # including live segments for other meetings; it would also be retried by
        # the client's own retry policy if it outran the socket timeout, running
        # the whole pass several times over. Nothing downstream waits on the
        # names, so there is nothing to order against.
        if (
            SPEAKER_NAME_RESOLVER_ARN
            and not IS_TRANSCRIPT_SUMMARY_ENABLED
            and not was_already_ended
        ):
            try:
                LAMBDA_HOOK_CLIENT.invoke(
                    FunctionName=SPEAKER_NAME_RESOLVER_ARN,
                    InvocationType="Event",
                    Payload=json.dumps({"CallId": message.get("CallId"), "Trigger": "meeting-end"}),
                )
                LOGGER.debug("END Event: queued the speaker name resolver")
            except Exception:  # pylint: disable=broad-except
                LOGGER.exception(
                    "END Event: could not queue speaker naming; continuing to close the meeting",
                    extra=dict(call_id=message.get("CallId")),
                )

        # The transcript deletion, scheduled before the summary is asked for and
        # not wrapped in a try, for the same reason the summary invoke below is
        # not: a failure redelivers the record with the meeting still open, so
        # the retry schedules it. The function is idempotent, and returns at
        # once while the Retention section leaves transcripts alone.
        # The whiteboards' last run, so they include the meeting's last minutes.
        # Queued only for a meeting whose WhiteboardsEnabled is on, as read
        # above (or that could not be read); the function checks the meeting
        # again, and returns at once, with no model call, when it is off.
        if MEETING_WHITEBOARDS_ARN and not was_already_ended and whiteboards_on:
            queue_whiteboard_run(message.get("CallId"), "final")

        # Live guidance's run at the end: a final pass over what no run read,
        # whose cards are marked as raised after the meeting, then the fact
        # checks and lookups still waiting are researched. The analyzer returns
        # at once, with no model call, for a meeting with live guidance off, and
        # makes none when nothing is left to read or research.
        if LIVE_GUIDANCE_ANALYZER_ARN and not was_already_ended:
            queue_guidance_run(message.get("CallId"), "meeting-ended")

        # Custom vocabulary suggestions: one pass over the finished meeting, for
        # an Admin to review. Queued only while the setting is on, so a
        # deployment with it off pays for no invoke at all.
        if VOCABULARY_SUGGESTIONS_ARN and not was_already_ended and vocabulary_suggestions_on():
            queue_vocabulary_suggestions(message.get("CallId"))

        if TRANSCRIPT_DELETION_FUNCTION_ARN and not was_already_ended:
            LAMBDA_HOOK_CLIENT.invoke(
                FunctionName=TRANSCRIPT_DELETION_FUNCTION_ARN,
                InvocationType="Event",
                Payload=json.dumps({"CallId": message.get("CallId"), "Trigger": "meeting-ended"}),
            )
            LOGGER.debug("END Event: told the transcript deletion function")

        # Summary first, status second. The invoke is not wrapped in a try, so a
        # transient failure propagates and the record is redelivered — and it has
        # to find the meeting still open when it comes back, or the check above
        # would skip the summary on the retry and the meeting would end with no
        # summary at all. Ordering it ahead of the status mutation makes the worst
        # case a duplicate summary rather than a missing one.
        summary_queued = IS_TRANSCRIPT_SUMMARY_ENABLED and not was_already_ended
        if summary_queued:
            LAMBDA_HOOK_CLIENT.invoke(
                FunctionName=ASYNC_TRANSCRIPT_SUMMARY_ORCHESTRATOR_ARN,
                InvocationType="Event",
                Payload=json.dumps(message),
            )
            LOGGER.debug("END Event: Invoked Async Transcript Summary Lambda")
        elif IS_TRANSCRIPT_SUMMARY_ENABLED:
            LOGGER.info(
                "END event for a meeting that is already ENDED; not invoking the "
                "transcript summary again",
                extra=dict(call_id=message.get("CallId")),
            )

        # The status write carries the "summary in progress" state when a
        # summary has just been queued, so the meeting page can tell a summary
        # on its way from no summary at all. Only then: with summaries switched
        # off nothing is coming, and a redelivered END must not reset the state
        # of a summary that may already have landed.
        status_message = (
            {**message, "CallSummaryState": summary_queued_state()} if summary_queued else message
        )
        response = await execute_update_call_status_mutation(
            message=status_message,
            appsync_session=appsync_session,
            retry_put_condition=retry_put_condition,
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)
            # Counted once per meeting, on the write that closed it, so that a
            # redelivered END does not produce a second ending. A failed write
            # is not counted at all -- it raises rather than reaching here, the
            # batch processor attributes it to this record's sequence number,
            # and the record is redelivered with the meeting still open.
            # A rejoined meeting's later sessions end it again, but it is still
            # one meeting, counted once as it was once as started. Known gap: a
            # meeting whose first session never ended (its Virtual Participant
            # crashed without an END) and which was then rejoined is not
            # counted as ended at all; nothing records whether an earlier
            # session's END was processed.
            if not was_already_ended and started_session == 1:
                METRICS.count(metric_names.MEETINGS_ENDED)
            # Every session's end, unlike the count above: a consumer sees each
            # session of a reopened meeting start and end. Not for a redelivered
            # END, which finds the meeting already ENDED.
            if not was_already_ended:
                await meeting_event_publisher.meeting_ended(
                    message,
                    session_number_of(message) if "SessionNumber" in message else started_session,
                    appsync_session,
                    LOGGER,
                    written=response,
                )

    elif event_type == "ADD_SUMMARY":
        LOGGER.debug("ADD_SUMMARY MUTATION ")
        response = await execute_add_call_summary_text_mutation(
            message=message, appsync_session=appsync_session
        )

        if was_summary_not_stored(response):
            # Dropped, not failed: redelivery would be rejected the same way, and
            # a failed record holds up everything behind it on its shard. Nothing
            # was stored, so neither the transcript deletion nor the post-call
            # summary hook below is told about it.
            await log_summary_not_stored(message=message, appsync_session=appsync_session)
            return_value["successes"].append(response)
            return return_value

        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)
            # The summary is stored, so the transcript deletion can count its
            # delay from now. Fire-and-forget: if this is lost, the deletion
            # scheduled at the end of the meeting still runs, later. Not for a
            # failed run's placeholder text: the transcript then waits for the
            # end-of-meeting fallback, leaving time to regenerate the summary.
            if TRANSCRIPT_DELETION_FUNCTION_ARN and summary_was_produced(
                message.get("CallSummaryText")
            ):
                try:
                    LAMBDA_HOOK_CLIENT.invoke(
                        FunctionName=TRANSCRIPT_DELETION_FUNCTION_ARN,
                        InvocationType="Event",
                        Payload=json.dumps(
                            {"CallId": message.get("CallId"), "Trigger": "summary-written"}
                        ),
                    )
                except Exception:  # pylint: disable=broad-except
                    LOGGER.exception(
                        "ADD_SUMMARY: could not tell the transcript deletion function; the "
                        "deletion scheduled at the end of the meeting still applies",
                        extra=dict(call_id=message.get("CallId")),
                    )
            # A summary was stored, not a failed run's placeholder.
            if summary_was_produced(message.get("CallSummaryText")):
                await meeting_event_publisher.summary_ready(message, appsync_session, LOGGER)

        if POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN:
            payload = await get_call_details(message=message, appsync_session=appsync_session)

            LAMBDA_HOOK_CLIENT.invoke(
                FunctionName=POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN,
                InvocationType="Event",
                Payload=json.dumps(payload),
            )

    elif event_type == "ADD_AGENT_ASSIST":
        LOGGER.debug("ADD_AGENT_ASSIST MUTATION ")
        normalized_message = normalize_transcript_segments({**message})

        # The answer takes the meeting's Owner and SharedWith, as the meeting's
        # other transcript segments do, rather than the identity of whoever asked.
        meeting = await get_call_details(
            message=normalized_message[0], appsync_session=appsync_session
        )
        apply_meeting_access(normalized_message[0], meeting)

        response = await execute_add_agent_assist_mutation(
            message=normalized_message[0], appsync_session=appsync_session
        )

        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)

    elif event_type == "ADD_TRANSCRIPT_SEGMENT":
        # ADD_TRANSCRIPT_SEGMENT event supports these types of message structure.
        #   The logic for populating transcripts, sentiment values and agent assist messages depend on
        #    which one of these json structures are populated in the KDS Event message.
        #
        #  1. custom i.e. source populates invidividual transcript fields, including optional sentiment field
        #  2. TranscriptEvent - json structure from standard Transcribe API

        # normalize_transcript_segments also sets transcript segment expiration time
        normalized_messages = normalize_transcript_segments({**message})

        add_transcript_tasks = []
        add_transcript_sentiment_tasks = []
        # Every segment of a record names the same meeting, so one whose
        # transcript is deleted drops them all, and the duration update too.
        transcript_deleted = False
        # At most one per language new to the meeting; see language_to_record.
        detected_language_tasks = []

        for normalized_message in normalized_messages:
            # Invoke custom lambda hook (if any) and use returned version of message.
            if TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN:
                normalized_message = invoke_transcript_lambda_hook(normalized_message)

            payload = await get_call_details(
                message=normalized_message, appsync_session=appsync_session
            )

            # A meeting whose transcript has been deleted keeps none: a segment
            # that still arrives (an engine's late correction, or a capture
            # client still running) is dropped rather than written, since no
            # later deletion would remove it.
            if payload.get("TranscriptDeletedAt"):
                LOGGER.info(
                    "Segment for a meeting whose transcript was deleted; not written",
                    extra=dict(call_id=normalized_message.get("CallId")),
                )
                transcript_deleted = True
                continue

            # The Owner the event itself carried, before the segment takes the
            # meeting's: the agent assist request below is made as before, and
            # the orchestrator passes its Owner on as the identity of whoever
            # asked, which a wake phrase spoken in the meeting does not have.
            event_owner = normalized_message.get("Owner")

            new_language = language_to_record(
                normalized_message.get("CallId"),
                normalized_message.get("LanguageCode"),
                payload.get("DetectedLanguages"),
                DETECTED_LANGUAGES_NOTED,
            )
            if new_language:
                detected_language_tasks.append(
                    add_detected_language(
                        normalized_message["CallId"], new_language, appsync_session
                    )
                )

            LOGGER.debug("Add Transcript Segment")
            add_transcript_tasks.extend(
                add_transcript_segments(
                    message=normalized_message,
                    meeting=payload,
                    appsync_session=appsync_session,
                )
            )
            # Sentiment and the wake phrase are for what was said: a message
            # typed in the meeting chat is stored, and the transcript hook above
            # sees it, but it gets neither.
            analyses = segment_analyses(
                is_speech=is_speech_channel(normalized_message.get("Channel")),
                is_partial=normalized_message["IsPartial"],
                sentiment_enabled=IS_SENTIMENT_ANALYSIS_ENABLED,
                agent_assist_enabled=IS_LAMBDA_AGENT_ASSIST_ENABLED,
                wake_pattern=wake_phrase_pattern,
                transcript=normalized_message.get("Transcript", ""),
            )
            if analyses.sentiment:
                LOGGER.debug("Add Sentiment Analysis")
                add_transcript_sentiment_tasks.extend(
                    add_transcript_sentiment_analysis(
                        message=normalized_message,
                        sentiment_analysis_args=sentiment_analysis_args,
                        appsync_session=appsync_session,
                    )
                )
            if (
                AGENDA_DERIVER_ARN
                and not normalized_message["IsPartial"]
                # A meeting already queued here needs no read of the threshold.
                and normalized_message.get("CallId") not in AGENDA_PASS_QUEUED
                and agenda_derivation_due(
                    normalized_message.get("CallId"),
                    normalized_message.get("EndTime"),
                    agenda_derivation_threshold(),
                    AGENDA_PASS_QUEUED,
                )
            ):
                queue_agenda_derivation(normalized_message["CallId"])
            if (
                LIVE_GUIDANCE_ANALYZER_ARN
                and payload.get("GuidanceEnabled") is True
                and not normalized_message["IsPartial"]
                and is_speech_channel(normalized_message.get("Channel"))
            ):
                _default_on, interval, available = live_guidance_settings()
                if available:
                    queue_live_pass(
                        normalized_message["CallId"],
                        GUIDANCE_RUN_QUEUED,
                        interval,
                        live_guidance_min_segments(),
                        queue_guidance_run,
                        LIVE_GUIDANCE_ANALYZER_ARN,
                        GUIDANCE_GATE_PREFIX,
                        normalized_message.get("ExpiresAfter"),
                    )
            if (
                MEETING_WHITEBOARDS_ARN
                and payload.get("WhiteboardsEnabled") is True
                and not normalized_message["IsPartial"]
                and is_speech_channel(normalized_message.get("Channel"))
            ):
                _default_on, interval, available = meeting_whiteboards_settings()
                if available:
                    has_playbook = payload.get("HasPlaybook") is True
                    queue_live_pass(
                        normalized_message["CallId"],
                        WHITEBOARD_RUN_QUEUED,
                        # This environment's own gate, which knows no run count, so
                        # it keeps the short wait for the whole meeting. After the
                        # early runs the whiteboards' claim refuses what it queues
                        # within the full interval: extra invocations, no extra run.
                        whiteboard_interval(interval, has_playbook),
                        meeting_whiteboards_min_segments(payload.get("HasPlaybook") is True),
                        queue_whiteboard_run,
                        MEETING_WHITEBOARDS_ARN,
                        WHITEBOARD_GATE_PREFIX,
                        normalized_message.get("ExpiresAfter"),
                        # The shared gate row does: the short wait ends with the early runs.
                        lambda runs, base=interval, playbook=has_playbook: whiteboard_interval(
                            base, playbook, runs
                        ),
                    )
            if analyses.agent_assist:
                LAMBDA_HOOK_CLIENT.invoke(
                    FunctionName=ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN,
                    InvocationType="Event",
                    Payload=json.dumps({**normalized_message, "Owner": event_owner}),
                )

        # One aggregation per record, built for its last final segment. A record
        # can normalize into several final segments, and the last one need not
        # end latest, so the duration is given the latest end of all of them.
        update_call_aggregation_tasks = []
        final_messages = [
            m for m in normalized_messages if not m["IsPartial"] and not transcript_deleted
        ]
        if final_messages:
            update_call_aggregation_tasks = await get_call_aggregation_tasks(
                message=final_messages[-1],
                appsync_session=appsync_session,
                record_latest_end=latest_speech_end_seconds(final_messages),
            )

        task_responses = await asyncio.gather(
            *add_transcript_tasks,
            *add_transcript_sentiment_tasks,
            *update_call_aggregation_tasks,
            *detected_language_tasks,
            return_exceptions=True,
        )

        # Counted here because this is where a lost transcript line stops being
        # visible to anything else. `return_exceptions=True` turns a failed
        # mutation into an ordinary result, which is collected into
        # return_value["errors"] below and never raised -- so the batch
        # processor does not attribute the record, nothing redelivers it on its
        # own account, and AWS/Lambda Errors stays flat. (Another record in the
        # same batch raising would redeliver this one along with the rest of the
        # tail, but nothing makes that happen for this failure's sake.) These
        # two numbers are the only notice that a segment did not reach the
        # meeting page.
        #
        # gather preserves the order it was given, so the transcript-segment
        # results are exactly the leading slice. Sentiment and aggregation
        # results follow and are deliberately not counted here:
        # those failures cost an annotation, not a transcript line.
        segment_responses = task_responses[: len(add_transcript_tasks)]
        failed_segments = sum(1 for r in segment_responses if isinstance(r, Exception))
        if failed_segments:
            METRICS.count(metric_names.TRANSCRIPT_SEGMENT_WRITE_FAILED, failed_segments)
        if len(segment_responses) - failed_segments:
            METRICS.count(
                metric_names.TRANSCRIPT_SEGMENTS_WRITTEN,
                len(segment_responses) - failed_segments,
            )

        for response in task_responses:
            if isinstance(response, Exception):
                return_value["errors"].append(response)
            else:
                return_value["successes"].append(response)

    elif event_type == "ADD_S3_RECORDING_URL":
        # ADD S3 RECORDING URL
        LOGGER.debug("Add recording url")
        response = await execute_add_s3_recording_mutation(
            message=message,
            appsync_session=appsync_session,
            retry_put_condition=retry_put_condition,
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)
            tell_deletion_a_recording_was_added(message)

    elif event_type == "ADD_S3_VIDEO_RECORDING_URL":
        # ADD S3 VIDEO RECORDING URL
        LOGGER.debug("Add video recording url")
        response = await execute_add_s3_video_recording_mutation(
            message=message,
            appsync_session=appsync_session,
            retry_put_condition=retry_put_condition,
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)
            tell_deletion_a_recording_was_added(message)

    elif event_type == "UPDATE_CAPTURE_CONTEXT":
        LOGGER.debug("Update capture context")
        response = await execute_update_capture_context_mutation(
            message=message, appsync_session=appsync_session
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)

    elif event_type == "UPDATE_TRANSCRIPTION_PAUSE":
        LOGGER.debug("Update transcription pause")
        response = await execute_update_transcription_pause_mutation(
            message=message, appsync_session=appsync_session
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)

    elif event_type == "ADD_VIDEO_KEYFRAME":
        LOGGER.debug("Add video keyframe")
        response = await execute_add_video_keyframe_mutation(
            message=message, appsync_session=appsync_session
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)

    elif event_type == "ADD_CHAT_ATTACHMENT":
        LOGGER.debug("Add chat attachment")
        response = await execute_add_chat_attachment_mutation(
            message=message, appsync_session=appsync_session
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)

    elif event_type == "UPDATE_AGENT":
        # UPDATE AGENT
        LOGGER.debug("Update AgentId for call")
        response = await execute_update_agent_mutation(
            message=message, appsync_session=appsync_session
        )
        if isinstance(response, Exception):
            return_value["errors"].append(response)
        else:
            return_value["successes"].append(response)
    else:
        LOGGER.warning("unknown event type [%s]", event_type)

    return return_value
