#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

import json
import re
import time
import uuid
from datetime import datetime
from os import getenv
from typing import TYPE_CHECKING, Any, Dict, Tuple

import boto3

# third-party imports from Lambda layer
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.config import Config as BotoCoreConfig
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError
from eventprocessor_utils import get_transcription_ttl

# pylint: enable=import-error
LOGGER = Logger(location="%(filename)s:%(lineno)d - %(funcName)s()")

if TYPE_CHECKING:
    from boto3 import Session as Boto3Session
    from mypy_boto3_kinesis.client import KinesisClient
    from mypy_boto3_lambda.client import LambdaClient
else:
    Boto3Session = object
    LambdaClient = object
    KinesisClient = object

BOTO3_SESSION: Boto3Session = boto3.Session()
CLIENT_CONFIG = BotoCoreConfig(
    retries={"mode": "adaptive", "max_attempts": 3},
)

#: The meeting assistant's timeout is 300 seconds. Its invocation is waited for
#: that long, and retried only when it did not reach the assistant
#: (invoke_agent_assist): a retry after a slow answer would answer twice.
AGENT_ASSIST_CLIENT: LambdaClient = BOTO3_SESSION.client(
    "lambda",
    config=BotoCoreConfig(read_timeout=310, connect_timeout=5, retries={"total_max_attempts": 1}),
)
#: Invocations of the meeting assistant that did not reach it: throttled, or no
#: connection made. Retried, as the client's own retries would.
NOT_REACHED_CODES = {"TooManyRequestsException", "EC2ThrottledException"}
AGENT_ASSIST_ATTEMPTS = 3
KINESIS_CLIENT: KinesisClient = BOTO3_SESSION.client("kinesis")
DYNAMODB_CLIENT = BOTO3_SESSION.client("dynamodb", config=CLIENT_CONFIG)

CALL_DATA_STREAM_NAME = getenv("CALL_DATA_STREAM_NAME", "")

LAMBDA_AGENT_ASSIST_FUNCTION_ARN = getenv("LAMBDA_AGENT_ASSIST_FUNCTION_ARN", "")

IS_LAMBDA_AGENT_ASSIST_ENABLED = getenv("IS_LAMBDA_AGENT_ASSIST_ENABLED", "false").lower() == "true"

DYNAMODB_TABLE_NAME = getenv("DYNAMODB_TABLE_NAME", "")

#: The channel of the meeting page's assistant chat (strands_chat_interface).
#: Its questions arrive stamped with the wall-clock time they were asked, not a
#: time on the meeting's transcript timeline.
CHAT_ASSISTANT_CHANNEL = "CHAT_ASSISTANT"

#: The speaker the meeting assistant's answers are stored under: the name the
#: meeting page gives the assistant.
ASSISTANT_SPEAKER = "Meeting Assistant"

#: The meeting assistant's tool scope for a request spoken with the wake phrase
#: (strands_meeting_assist_function.IN_MEETING_TOOL_SCOPES).
WAKE_PHRASE_TOOL_SCOPE = "wake_phrase"

#: The tool scope of a Participant's question on the page of a meeting shared
#: with them (strands_meeting_assist_function.PARTICIPANT_PAGE_SCOPE): answered
#: under the Participant use settings, as a request made in the meeting is.
PARTICIPANT_PAGE_TOOL_SCOPE = "participant_page"

#: strands_chat_interface's RequesterRole for a Participant's question.
PARTICIPANT_ROLE = "Participant"

#: Stored in place of an answer the meeting assistant did not give, so the
#: conversation does not keep "Checking..." for good. ask_meeting_assistant
#: reports a question answered with this text as failed (its NO_ANSWER_TEXT).
NO_ANSWER_TEXT = "The meeting assistant could not answer this question. Please ask again."

#: The form of the answer id ask_meeting_assistant names (its ANSWER_ID).
ANSWER_SEGMENT_ID = re.compile(r"^mcp-\d{10}-[0-9a-f]{32}$")


def answer_segment_id(message: Dict[str, Any]) -> str:
    """The id the answer is stored under: the one the caller named, or a new one.

    The MCP tool ask_meeting_assistant names one, of its own form, for a
    question on the assistant chat's channel, so that it can read the answer
    back from the meeting's transcript once it is stored.
    """
    named = message.get("AnswerSegmentId")
    if (
        message.get("Channel") == CHAT_ASSISTANT_CHANNEL
        and isinstance(named, str)
        and ANSWER_SEGMENT_ID.match(named)
    ):
        return named
    return str(uuid.uuid4())


def is_participant_question(message: Dict[str, Any]) -> bool:
    """A Participant asked on the page of a shared meeting (strands_chat_interface)."""
    return (
        message.get("Channel") == CHAT_ASSISTANT_CHANNEL
        and message.get("RequesterRole") == PARTICIPANT_ROLE
    )


def meeting_time_seconds(call_id: str) -> float:
    """How far the meeting's transcript has reached, in seconds from its start.

    The call record's TotalConversationDurationMillis, which the call event
    processor keeps at the latest end of the meeting's final speech segments:
    the current point on the transcript timeline while the meeting runs, and
    its end afterwards. 0 when the meeting has no speech yet or the record
    cannot be read, so an answer is never placed beyond the meeting.
    """
    if not DYNAMODB_TABLE_NAME or not call_id:
        return 0.0
    key = f"c#{call_id}"
    try:
        item = (
            DYNAMODB_CLIENT.get_item(
                TableName=DYNAMODB_TABLE_NAME,
                Key={"PK": {"S": key}, "SK": {"S": key}},
                ProjectionExpression="TotalConversationDurationMillis",
            ).get("Item")
            or {}
        )
        raw = item.get("TotalConversationDurationMillis", {}).get("N")
        return max(0.0, float(raw) / 1000) if raw is not None else 0.0
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the meeting's transcript extent: %s", error)
        return 0.0


def meeting_capture_source(call_id: str) -> str:
    """How the meeting was captured: the call record's CaptureSource, or "" when unknown.

    Passed with a wake-phrase request so that the meeting assistant can tell a
    request spoken on the owner's own microphone (the LOCAL channel of Stream
    Audio, the Desktop Capture App or the browser extension) from one on a
    meeting a Virtual Participant captures, where LOCAL is the voice assistant.
    """
    if not DYNAMODB_TABLE_NAME or not call_id:
        return ""
    key = f"c#{call_id}"
    try:
        item = (
            DYNAMODB_CLIENT.get_item(
                TableName=DYNAMODB_TABLE_NAME,
                Key={"PK": {"S": key}, "SK": {"S": key}},
                ProjectionExpression="CaptureSource",
            ).get("Item")
            or {}
        )
        return item.get("CaptureSource", {}).get("S", "")
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the meeting's capture source: %s", error)
        return ""


def answer_times(message: Dict[str, Any]) -> Tuple[Any, Any]:
    """The start and end of the answer segment, on the meeting's transcript timeline.

    A wake-phrase answer takes the times of the transcript segment that asked,
    which are already on that timeline. A question from the meeting page's
    chat is placed where the transcript has reached when it is answered.
    """
    if message.get("Channel") == CHAT_ASSISTANT_CHANNEL:
        at = meeting_time_seconds(message.get("CallId", ""))
        return at, at
    return message["StartTime"], message["EndTime"]


def write_agent_assist_to_kds(message: Dict[str, Any]):
    callId = message.get("CallId", None)
    message["EventType"] = "ADD_AGENT_ASSIST"

    if callId:
        try:
            KINESIS_CLIENT.put_record(
                StreamName=CALL_DATA_STREAM_NAME, PartitionKey=callId, Data=json.dumps(message)
            )
            LOGGER.debug("Write AGENT_ASSIST event to KDS: %s", json.dumps(message))
        except Exception as error:
            LOGGER.error(
                "Error writing AGENT_ASSIST event to KDS ",
                extra=error,
            )
    return


def publish_lambda_agent_assist_transcript_segment(
    message: Dict[str, Any],
):
    """Add Lambda Agent Assist GraphQL Mutations"""
    # pylint: disable=too-many-locals

    call_id: str = message["CallId"]
    channel: str = message["Channel"]
    is_partial: bool = message["IsPartial"]
    message["SegmentId"]
    start_time, end_time = answer_times(message)
    end_time = float(end_time) + 0.001  # UI sort order
    # Use "OriginalTranscript", if defined (optionally set by transcript lambda hook fn)"
    transcript: str = message.get("OriginalTranscript", message["Transcript"])
    created_at = datetime.utcnow().astimezone().isoformat()

    # Extract Owner (user email) for UBAC
    owner = message.get("Owner", "")

    # Extract conversation history if provided (for chat messages)
    conversation_history = message.get("ConversationHistory", [])

    # Determine response channel based on input channel
    response_channel = "CHAT_ASSISTANT" if channel == "CHAT_ASSISTANT" else "AGENT_ASSISTANT"

    # Extract MessageId if provided (for chat streaming)
    message_id = message.get("MessageId")

    transcript_segment_args = dict(
        CallId=call_id,
        Channel=response_channel,
        CreatedAt=created_at,
        EndTime=end_time,
        ExpiresAfter=get_transcription_ttl(),
        IsPartial=is_partial,
        SegmentId=answer_segment_id(message),
        StartTime=start_time,
        # Without one the event processor stores the placeholder participant name.
        Speaker=ASSISTANT_SPEAKER,
        Status="TRANSCRIBING",
        Owner=owner,  # Pass Owner for userEmail extraction
        ConversationHistory=conversation_history,  # Pass conversation history
    )

    # Add MessageId if provided (for token streaming)
    if message_id:
        transcript_segment_args["MessageId"] = message_id

    lambda_agent_assist_input = dict(
        content=transcript,
        transcript_segment_args=transcript_segment_args,
    )

    participant = is_participant_question(message)
    if participant:
        lambda_agent_assist_input["participant_for_owner"] = message.get("MeetingOwner", "")
    # Kept out of the transcript, which the meeting's owner and everyone it is
    # shared with read, and streamed to the asker only: a Participant's question
    # and its answer, and the answer to a question of a conversation that has
    # had files attached (the files are read for that person only, and its
    # answers may quote them).
    private_answer = participant or (
        channel == CHAT_ASSISTANT_CHANNEL
        and conversation_used_files(message.get("AssistantAttachments"))
    )

    # write initial message to indicate that wake word was detected and request submitted.
    if not private_answer:
        checking_segment = {
            **transcript_segment_args,
            "Transcript": "Checking...",
            "IsPartial": True,
        }
        write_agent_assist_to_kds(checking_segment)

    # The person a chat question's answer is streamed to (strands_chat_interface
    # sets it). A wake phrase and an MCP question have none: nothing streams.
    requester = message.get("Requester") if channel == CHAT_ASSISTANT_CHANNEL else None
    if requester:
        lambda_agent_assist_input["requester"] = requester
        # The files the asker attached to their conversation (strands_chat_interface
        # passes them for an Admin or a User only). Given to the meeting assistant
        # and nowhere else: not in transcript_segment_args, which are written to
        # the meeting's transcript.
        attachments = message.get("AssistantAttachments")
        if isinstance(attachments, dict) and not participant:
            lambda_agent_assist_input["assistant_attachments"] = attachments
        # The asker's short-lived AWS Context credentials (strands_chat_interface
        # makes them for an Admin or a User only), for the business_context
        # tool. Like the attachments, given to the meeting assistant only.
        credentials = message.get("ContextCredentials")
        if isinstance(credentials, dict) and not participant:
            lambda_agent_assist_input["context_credentials"] = credentials

    # The signed-in user who asked (strands_chat_interface and the MCP
    # ask_meeting_assistant tool set it), named on the answer's metering
    # records. Never taken from a wake phrase, which is spoken in the meeting.
    requested_by = message.get("RequestedBy") if channel == CHAT_ASSISTANT_CHANNEL else None
    if isinstance(requested_by, str) and requested_by:
        lambda_agent_assist_input["requested_by"] = requested_by

    transcript_segment = get_lambda_agent_assist_transcript(
        **lambda_agent_assist_input,
        request_channel=channel,
    )

    if not private_answer:
        # No answer: the placeholder is closed rather than left in place.
        write_agent_assist_to_kds(
            transcript_segment or {**transcript_segment_args, "Transcript": NO_ANSWER_TEXT}
        )

    # The answer, for the handler's result
    return transcript_segment


def conversation_used_files(attachments: Any) -> bool:
    """Whether a chat question's AssistantAttachments name files, or the conversation that had them.

    strands_chat_interface passes the conversation with an empty list for a
    later question of a conversation that had files attached.
    """
    return isinstance(attachments, dict) and bool(
        attachments.get("Attachments") or attachments.get("ConversationId")
    )


def get_lambda_agent_assist_transcript(
    transcript_segment_args: Dict[str, Any],
    content: str,
    request_channel: str = "",
    participant_for_owner: Any = None,
    requester: str = "",
    assistant_attachments: Any = None,
    requested_by: str = "",
    context_credentials: Any = None,
):
    """Sends Lambda Agent Assist Requests.

    ``participant_for_owner`` is set, to the meeting's owner, for a
    Participant's question: it is sent with the Participant page tool scope,
    and the tools that act for a user act for the owner, as for a request made
    in the meeting.

    ``requester`` is the signed-in user who asked a chat question: the meeting
    assistant streams the answer's tokens to them only.

    ``assistant_attachments`` is the conversation and the files that person
    attached to it, which the meeting assistant reads for them alone.

    ``requested_by`` is the signed-in user who asked, from the meeting page or
    the MCP server: the meeting assistant names them on the answer's metering
    records. Nothing is streamed to them on its account.

    ``context_credentials`` are the asker's short-lived AWS Context
    credentials, passed with a chat question's request only.
    """
    call_id = transcript_segment_args["CallId"]

    # Extract Owner (user email) from transcript_segment_args if available
    owner = transcript_segment_args.get("Owner", "")

    payload = {
        "text": content,
        "call_id": call_id,
        "conversation_history": transcript_segment_args.get(
            "ConversationHistory", []
        ),  # Pass conversation history
        "transcript_segment_args": transcript_segment_args,
        "dynamodb_table_name": DYNAMODB_TABLE_NAME,
        "dynamodb_pk": f"c#{call_id}",
        "userEmail": owner,  # Add userEmail for tools that require UBAC
    }
    if requester:
        payload["requester"] = requester
        if assistant_attachments:
            payload["assistant_attachments"] = assistant_attachments
        if context_credentials:
            payload["context_credentials"] = context_credentials
    if requested_by:
        payload["requested_by"] = requested_by
    # A wake phrase is spoken in the meeting by whoever is in it, so it is an
    # in-meeting request: the meeting assistant answers it as the Meeting
    # Assistant section's In-meeting requests setting allows. A question from
    # the meeting page's chat is the signed-in user's, and carries no scope.
    if participant_for_owner is not None:
        payload["toolScope"] = PARTICIPANT_PAGE_TOOL_SCOPE
        payload["userEmail"] = participant_for_owner
    elif transcript_segment_args.get("Channel") != CHAT_ASSISTANT_CHANNEL:
        payload["toolScope"] = WAKE_PHRASE_TOOL_SCOPE
        # The channel it was spoken on and how the meeting is captured, from
        # which the meeting assistant tells the owner's own microphone apart
        # (the Meeting Assistant section's inMeetingRequesters, Owner only).
        payload["requestChannel"] = request_channel
        payload["requestCaptureSource"] = meeting_capture_source(call_id)

    LOGGER.debug("Agent Assist Lambda Request: %s", content)

    # Every caller invokes this function asynchronously, and Lambda retries an
    # asynchronous invocation that fails: an invocation that failed here would
    # ask the meeting assistant again. One that cannot be answered gives none.
    try:
        lambda_response = invoke_agent_assist(payload)
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.error("The meeting assistant gave no answer for %s: %s", call_id, error)
        return {}

    LOGGER.info("Agent Assist Lambda Response: ", extra=lambda_response)

    transcript_segment = {}
    transcript = process_lambda_response(lambda_response)
    if transcript:
        transcript_segment = {**transcript_segment_args, "Transcript": transcript}

    return transcript_segment


def _not_reached(error: Exception) -> bool:
    """Whether an invocation failed before the meeting assistant could run."""
    if isinstance(error, (EndpointConnectionError, ConnectTimeoutError)):
        return True
    code = (
        getattr(error, "response", {}).get("Error", {}).get("Code")
        if isinstance(error, ClientError)
        else None
    )
    return code in NOT_REACHED_CODES


def invoke_agent_assist(payload: Dict[str, Any], sleep: Any = time.sleep) -> Any:
    """Invoke the meeting assistant, retrying only an invocation that did not reach it.

    A read timeout is not retried: the assistant may be answering still, and a
    retry would answer twice.
    """
    for attempt in range(1, AGENT_ASSIST_ATTEMPTS + 1):
        try:
            return AGENT_ASSIST_CLIENT.invoke(
                FunctionName=LAMBDA_AGENT_ASSIST_FUNCTION_ARN,
                InvocationType="RequestResponse",
                Payload=json.dumps(payload),
            )
        except Exception as error:  # pylint: disable=broad-except
            if attempt == AGENT_ASSIST_ATTEMPTS or not _not_reached(error):
                raise
            LOGGER.warning("The meeting assistant was not reached (%s); trying again", error)
            sleep(2 ** (attempt - 1))
    raise AssertionError("unreachable")  # pragma: no cover


def process_lambda_response(lambda_response):
    message = ""
    try:
        payload = json.loads(lambda_response.get("Payload").read().decode("utf-8"))
        # Lambda result payload should include field 'message'
        message = payload["message"]
    except Exception as error:
        LOGGER.error(
            "Agent assist Lambda result payload parsing exception. Lambda must return object with key 'message'",
            extra=error,
        )
    return message


@LOGGER.inject_lambda_context
def handler(event, context: LambdaContext):
    # pylint: disable=unused-argument
    """Lambda handler"""
    # Short-lived AWS Context credentials are never logged.
    credentials = event.pop("ContextCredentials", None) if isinstance(event, dict) else None
    # The event carries the transcript segment that asked, so DEBUG only.
    LOGGER.debug("Agent assist lambda event", extra={"event": event})

    data = json.loads(json.dumps(event))
    if credentials is not None:
        data["ContextCredentials"] = credentials

    if IS_LAMBDA_AGENT_ASSIST_ENABLED:
        LOGGER.info("Invoking Lambda agent assist")
        transcript_segment = publish_lambda_agent_assist_transcript_segment(data)
        # The answer, for a caller that waits for it
        if transcript_segment and transcript_segment.get("Transcript"):
            return {"message": transcript_segment.get("Transcript")}
    else:
        LOGGER.warning("Agent assist is not enabled but orchestrator invoked")
    return {}
