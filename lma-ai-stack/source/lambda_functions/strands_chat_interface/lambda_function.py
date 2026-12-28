#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
STRANDS Chat Interface Lambda Function
Handles sendChatMessage GraphQL mutation and invokes AsyncAgentAssistOrchestrator

A question is answered for a caller who may read the meeting it names: an
Admin, the meeting's owner, or someone its SharedWith names (compared whole
entries, as getCall compares them). A Participant must be named in SharedWith:
owning a meeting is not enough for that role, which reads shared meetings only.
A Participant's question is passed on with RequesterRole "Participant" and the
meeting's owner, so that the orchestrator answers it with the tools approved
for Participant use and does not add it to the meeting's transcript.

An Admin's or User's question may name the files they attached to their
conversation (``ConversationId`` and ``Attachments``, from
createAssistantAttachmentUpload). Only the ids and the names they were attached
under are passed on, checked for shape; the meeting assistant reads each file
through getAssistantAttachment, which finds it only among the asker's own. A
Participant attaches no files, and a question from one that names any is refused.

A question and the conversation history sent with it are held to fixed sizes
(``MAX_MESSAGE_CHARS``, ``MAX_HISTORY_ENTRIES``, ``MAX_HISTORY_ENTRY_CHARS`` and
``MAX_HISTORY_CHARS``), checked before the meeting is read; a question over any
of them is refused and nothing is passed on. The chat panel fits the history it
sends to the same sizes and does not send a question that is too long.

A question is counted against the asker's daily limit of meeting assistant,
summary and agenda requests (the configuration layer's lma_request_limits: the
Meeting Assistant section's dailyRequestsPerUser, or dailyRequestsPerAdmin for
an Admin), once every other check has passed and just before it is passed on.
A question over the limit is refused with the time the count starts again, and
a question that could not be passed on is given back. The orchestrator is told
who asked (``RequestedBy``), and the answer's metering records name them.

With the AWS Context integration (``AWS_CONTEXT_USER_ROLE_ARN``; see
docs/aws-context.md), an Admin's or a User's question is also given short-lived
credentials (``ContextCredentials``) of the role users federate into, made from
the ID token the REST API verified for the question (``lmaIdToken``). Their
session carries the asker's identity, so the meeting assistant's
business_context tool is answered with what the asker may read and nothing
else. A Participant's question, and a question with no ID token, is given none.
The token itself goes no further than this function.
"""

import json
import logging
import os
import re
import uuid
from datetime import datetime

import boto3
import lma_request_limits  # configuration layer

# Configure logging
logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# Initialize AWS clients
lambda_client = boto3.client("lambda")
dynamodb = boto3.resource("dynamodb")

EVENT_SOURCING_TABLE_NAME = os.environ.get("EVENT_SOURCING_TABLE_NAME", "")

_counter_client = None


def counter_client():
    """The low-level DynamoDB client the daily request count is written with."""
    global _counter_client  # pylint: disable=global-statement
    if _counter_client is None:
        _counter_client = boto3.client("dynamodb")
    return _counter_client


ADMIN = "Admin"
PARTICIPANT = "Participant"


# BEGIN shared_with_entries -- one text in every Lambda that reads SharedWith;
# lma-ai-stack/test/test_shared_with_access.py holds the copies to it.
# The entries of a SharedWith value, read as the AppSync resolvers read them
# (the "SharedWith entries" VTL block and sharedWithEntries in the JS
# resolvers): a list, tuple or set holds one entry per string element, and a
# string -- comma-separated or "[a, b]" -- is split at every "[", "]" and ",".
# Those three characters only ever separate entries, so a list element that
# contains one is not an entry. Each entry is put in its canonical form
# (canonical_recipient) and empty ones dropped; membership is then a
# comparison of whole canonical entries.
#: The Unicode categories canonical_recipient removes from both ends of an
#: entry: separators (Zs, Zl, Zp), control (Cc) and format (Cf) characters, the
#: classes the templates' [\p{Z}\p{Cc}\p{Cf}] names.
RECIPIENT_LAYOUT_CATEGORIES = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})


def canonical_recipient(text: str) -> str:
    """``text`` without separator, control or format characters at either end."""
    import unicodedata

    start, end = 0, len(text)
    while start < end and unicodedata.category(text[start]) in RECIPIENT_LAYOUT_CATEGORIES:
        start += 1
    while end > start and unicodedata.category(text[end - 1]) in RECIPIENT_LAYOUT_CATEGORIES:
        end -= 1
    return text[start:end]


def shared_with_entries(value: object) -> list:
    """The canonical, non-empty entries of a SharedWith value."""
    if isinstance(value, str):
        parts = value.replace("[", ",").replace("]", ",").split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = [
            part
            for part in value
            if isinstance(part, str) and not any(separator in part for separator in "[],")
        ]
    else:
        return []
    entries = [canonical_recipient(part) for part in parts]
    return [entry for entry in entries if entry]


# END shared_with_entries


#: The shortest session STS allows; one answer fits well inside it.
CONTEXT_SESSION_SECONDS = 900
_UNSAFE_SESSION_CHARS = re.compile(r"[^\w+=,.@-]")
_sts_client = None


def sts_client():
    global _sts_client  # pylint: disable=global-statement
    if _sts_client is None:
        _sts_client = boto3.client("sts")
    return _sts_client


def context_credentials(id_token, identity, role):
    """Short-lived AWS Context credentials for the asker, or None.

    None without the integration, for a Participant, without an ID token, and
    when STS does not issue them (the question is still answered, without the
    business_context tool). The session is named by the asker's ``sub``, never
    their address.
    """
    role_arn = os.environ.get("AWS_CONTEXT_USER_ROLE_ARN", "")
    if not role_arn or role == PARTICIPANT or not isinstance(id_token, str) or not id_token:
        return None
    label = _UNSAFE_SESSION_CHARS.sub("-", str(identity.get("sub") or "user"))
    try:
        issued = sts_client().assume_role_with_web_identity(
            RoleArn=role_arn,
            RoleSessionName=f"lma-{label}"[:64],
            WebIdentityToken=id_token,
            DurationSeconds=CONTEXT_SESSION_SECONDS,
        )["Credentials"]
    except Exception as error:  # pylint: disable=broad-except
        logger.warning("No AWS Context credentials for this question: %s", type(error).__name__)
        return None
    expiration = issued.get("Expiration")
    return {
        "AccessKeyId": issued["AccessKeyId"],
        "SecretAccessKey": issued["SecretAccessKey"],
        "SessionToken": issued["SessionToken"],
        "Expiration": expiration.isoformat()
        if hasattr(expiration, "isoformat")
        else str(expiration),
    }


def requester_role(identity):
    """The caller's role from their groups: Admin, then Participant, else User."""
    groups = identity.get("groups") or []
    if ADMIN in groups:
        return ADMIN
    if PARTICIPANT in groups:
        return PARTICIPANT
    return "User"


def meeting_for(call_id, username, role):
    """The meeting record, when the caller may ask about it; PermissionError otherwise."""
    key = f"c#{call_id}"
    meeting = (
        dynamodb.Table(EVENT_SOURCING_TABLE_NAME)
        .get_item(
            Key={"PK": key, "SK": key},
            ProjectionExpression="#o, SharedWith",
            ExpressionAttributeNames={"#o": "Owner"},
        )
        .get("Item")
    )
    if role == ADMIN and meeting is not None:
        return meeting
    shared = bool(meeting) and username in shared_with_entries(meeting.get("SharedWith"))
    owner = bool(meeting) and bool(username) and meeting.get("Owner") == username
    if shared or (owner and role != PARTICIPANT):
        return meeting
    # The same words for a meeting that does not exist.
    raise PermissionError(f"Unauthorized: {username} may not ask about this meeting")


#: A conversation id (made by the chat panel) and an attachment id (made by the
#: chat attachments resolver), as that resolver checks them.
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
ATTACHMENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: The most files one conversation's question may name; the chat panel holds the same.
MAX_ATTACHMENTS = 5
MAX_FILE_NAME_CHARS = 200


#: The longest question, in characters. What the chat panel adds to a question
#: itself, up to 6,000 characters of quoted page context or a chat button's
#: prompt, is well under it; typed text has no bound of its own beyond this one.
MAX_MESSAGE_CHARS = 16000
#: The most earlier messages a question may carry. The chat panel sends at most
#: 10, and the meeting assistant reads the last 10.
MAX_HISTORY_ENTRIES = 20
#: The longest earlier message, and the most characters all of them may hold.
MAX_HISTORY_ENTRY_CHARS = 16000
MAX_HISTORY_CHARS = 64000


def checked_history(message, history):
    """The conversation history, when the question and it are within the size limits.

    ValueError, naming the limit, otherwise.
    """
    if not isinstance(message, str):
        # AppSync's String! never delivers anything else; answered on its own
        # rather than as a length.
        raise ValueError("The question must be text")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ValueError(f"The question is longer than {MAX_MESSAGE_CHARS} characters")
    if history is None:
        return []
    if not isinstance(history, list) or len(history) > MAX_HISTORY_ENTRIES:
        raise ValueError(f"The conversation history holds more than {MAX_HISTORY_ENTRIES} messages")
    total = 0
    for entry in history:
        content = entry.get("content") if isinstance(entry, dict) else None
        if not isinstance(content, str) or len(content) > MAX_HISTORY_ENTRY_CHARS:
            raise ValueError(
                f"An earlier message is longer than {MAX_HISTORY_ENTRY_CHARS} characters"
            )
        total += len(content)
    if total > MAX_HISTORY_CHARS:
        raise ValueError(f"The conversation history is longer than {MAX_HISTORY_CHARS} characters")
    return history


def assistant_attachments(input_data, role):
    """The conversation and files a question names, checked for shape; None when it names none.

    A question that names its conversation and no files (a later question of a
    conversation that had files) gives the conversation with an empty list, so
    that its answer is kept for the asker as well. The chat panel names the
    conversation only once files were used in it; the server does not check
    that, which affects only the asker's own answers.

    PermissionError for a Participant who names any, ValueError for a malformed list.
    """
    refs = input_data.get("Attachments") or []
    if not refs:
        conversation_id = input_data.get("ConversationId")
        if (
            role != PARTICIPANT
            and isinstance(conversation_id, str)
            and CONVERSATION_ID.match(conversation_id)
        ):
            return {"ConversationId": conversation_id, "Attachments": []}
        return None
    if role == PARTICIPANT:
        raise PermissionError("Unauthorized: Participants cannot attach files")
    conversation_id = input_data.get("ConversationId")
    if not isinstance(conversation_id, str) or not CONVERSATION_ID.match(conversation_id):
        raise ValueError("ConversationId is required with Attachments")
    if not isinstance(refs, list) or len(refs) > MAX_ATTACHMENTS:
        raise ValueError(f"At most {MAX_ATTACHMENTS} files can be attached")
    files = []
    for ref in refs:
        attachment_id = (ref or {}).get("AttachmentId") if isinstance(ref, dict) else None
        if not isinstance(attachment_id, str) or not ATTACHMENT_ID.match(attachment_id):
            raise ValueError("An attachment id is not valid")
        if any(f["AttachmentId"] == attachment_id for f in files):
            continue
        name = ref.get("FileName")
        name = " ".join(name.split())[:MAX_FILE_NAME_CHARS] if isinstance(name, str) else ""
        files.append({"AttachmentId": attachment_id, "FileName": name})
    return {"ConversationId": conversation_id, "Attachments": files}


def lambda_handler(event, context):
    """
    Lambda handler for STRANDS chat interface GraphQL resolver

    Expected event structure from AppSync:
    {
        "arguments": {
            "input": {
                "CallId": "call-id",
                "Message": "user message"
            }
        },
        "identity": {
            "username": "user@example.com",
            "groups": ["Participant"],
            "claims": {...}
        }
    }
    """
    try:
        # Extract parameters from AppSync event
        arguments = event.get("arguments", {})
        input_data = arguments.get("input", {})
        identity = event.get("identity", {}) or {}
        # Read once and not kept in the event: see context_credentials.
        id_token = event.pop("lmaIdToken", None)

        call_id = input_data.get("CallId", "")
        message = input_data.get("Message", "")
        conversation_history = input_data.get("ConversationHistory", [])
        username = identity.get("username", "") or ""

        if not message or not call_id:
            logger.error("Missing required parameters: CallId and Message")
            raise ValueError("CallId and Message are required")
        conversation_history = checked_history(message, conversation_history)

        role = requester_role(identity)
        meeting = meeting_for(call_id, username, role)
        attachments = assistant_attachments(input_data, role)

        logger.info(f"Conversation history length: {len(conversation_history)}")

        # Get AsyncAgentAssistOrchestrator ARN from environment
        orchestrator_arn = os.environ.get("ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN")
        if not orchestrator_arn:
            logger.error("ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN not configured")
            raise ValueError("AsyncAgentAssistOrchestrator not configured")

        # Generate unique message ID
        message_id = f"chat-{uuid.uuid4()}"

        # Create event payload for AsyncAgentAssistOrchestrator
        # Use CHAT_ASSISTANT channel to separate from voice wake phrases
        orchestrator_payload = {
            "CallId": call_id,
            "Channel": "CHAT_ASSISTANT",  # Use dedicated chat channel
            "SegmentId": message_id,
            "MessageId": message_id,  # Pass MessageId for token streaming
            "StartTime": datetime.now().timestamp(),
            "EndTime": datetime.now().timestamp() + 1,
            "Transcript": message,
            "ConversationHistory": conversation_history,  # Include conversation history
            "Speaker": username or "ChatUser",
            "IsPartial": False,
            "Status": "TRANSCRIBING",
            "CreatedAt": datetime.utcnow().isoformat() + "Z",
            "ExpiresAfter": int(datetime.now().timestamp()) + (90 * 24 * 60 * 60),  # 90 days
            "Owner": username,
            # The answer's tokens are published for, and delivered to, the
            # person who asked only (onAddChatToken filters on it).
            "Requester": username,
            # Named on the answer's metering records.
            "RequestedBy": username,
        }
        if role == PARTICIPANT:
            # Answered under Participant use, for the meeting's owner as a
            # request made in the meeting is, and kept out of the transcript.
            orchestrator_payload["RequesterRole"] = PARTICIPANT
            orchestrator_payload["MeetingOwner"] = meeting.get("Owner", "")
        if attachments:
            # For the meeting assistant only: the orchestrator never puts it in
            # the transcript segments it writes, and keeps the answer out of the
            # transcript.
            orchestrator_payload["AssistantAttachments"] = attachments
        credentials = context_credentials(id_token, identity, role)
        if credentials:
            # For the meeting assistant only, like AssistantAttachments.
            orchestrator_payload["ContextCredentials"] = credentials

        logger.info(
            f"STRANDS Chat Interface - Invoking AsyncAgentAssistOrchestrator: {orchestrator_arn}"
        )

        # Counted against the asker's day last, so a question refused for any
        # other reason is not; DailyLimitReached carries the refusal.
        reservation = lma_request_limits.reserve(
            counter_client(), EVENT_SOURCING_TABLE_NAME, username, role == ADMIN
        )

        # Invoke AsyncAgentAssistOrchestrator asynchronously
        # The response will be streamed via addChatToken mutations
        try:
            lambda_client.invoke(
                FunctionName=orchestrator_arn,
                InvocationType="Event",  # Asynchronous invocation - don't wait for response
                Payload=json.dumps(orchestrator_payload),
            )
        except Exception:
            lma_request_limits.release(counter_client(), EVENT_SOURCING_TABLE_NAME, reservation)
            raise

        logger.info(
            "STRANDS Chat Interface - AsyncAgentAssistOrchestrator invoked successfully (async)"
        )

        # Return immediately with MessageId so UI can subscribe to token stream
        # The actual response will come via onAddChatToken subscription
        return {
            "MessageId": message_id,
            "Status": "PROCESSING",
            "CallId": call_id,
            "Response": None,  # Response will be streamed via tokens
            # onSendChatMessage delivers the message to the person who asked only.
            "Requester": username,
        }

    except lma_request_limits.DailyLimitReached:
        # A refusal, not a fault: AppSync gives the caller its text.
        logger.info("STRANDS Chat Interface - question refused: daily request limit")
        raise
    except Exception as e:
        logger.error(f"Error in STRANDS chat interface: {str(e)}")
        # Re-raise the exception so AppSync can handle it properly
        raise e
