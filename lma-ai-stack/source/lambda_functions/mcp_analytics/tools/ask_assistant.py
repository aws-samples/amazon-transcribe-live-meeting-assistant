# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Tools: ask_meeting_assistant and get_meeting_assistant_answer.

A question to the meeting assistant, about one meeting, asked the way the
meeting page's assistant chat asks it: the same event strands_chat_interface
builds for sendChatMessage, on the CHAT_ASSISTANT channel and under the
caller's name, sent to the AsyncAgentAssistOrchestrator. The orchestrator runs
the meeting assistant in that meeting's context, with the tools a question from
the meeting page gets, and adds the answer to the meeting's assistant
conversation, where the meeting page shows it.

The orchestrator is invoked asynchronously, with the id the answer is to be
stored under, and the answer is read from the meeting's transcript. An answer
that takes a model call or two is returned by ask_meeting_assistant itself. One
that takes longer (a cold start, a slow tool, several tool calls) is still
being written when ask_meeting_assistant has to return, because API Gateway
ends a request after 29 seconds: it then returns the answer's id, and
get_meeting_assistant_answer returns the answer once it is stored.

Nothing in the meeting assistant itself is specific to these tools.

A question is counted against the caller's daily limit of meeting assistant,
summary and agenda requests, which the meeting page's chat shares (the
configuration layer's lma_request_limits), just before it is sent; a question
over the limit is refused with the time the count starts again. The answer's
metering records name the caller (``RequestedBy``).
"""

import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import boto3
import lma_request_limits  # configuration layer

from tools.access import Caller, calls_table, invoke_function_async, require_meeting

_counter_client = None


def counter_client():
    """The low-level DynamoDB client the daily request count is written with."""
    global _counter_client  # pylint: disable=global-statement
    if _counter_client is None:
        _counter_client = boto3.client("dynamodb")
    return _counter_client


MAX_QUESTION_CHARS = 4000
#: How long ask_meeting_assistant waits for the answer before it returns the
#: answer's id instead. Inside API Gateway's 29-second limit on a request, with
#: room for this function's own start and the request's authorization.
ANSWER_WAIT_SECONDS = 20
#: Between two reads of the answer while waiting for it.
POLL_SECONDS = 1.0
#: How long after the question its answer may still be stored: the
#: orchestrator's timeout (330 seconds), and time for the answer to reach the table.
ANSWER_DEADLINE_SECONDS = 360
#: How long the orchestrator may take to mark the answer as begun ("Checking...")
#: before the question is taken not to have reached the meeting assistant: it
#: does so as it starts, and the mark reaches the table through the call data
#: stream, which can lag by some seconds.
STARTED_WITHIN_SECONDS = 60
# How long the assistant's question is kept, as strands_chat_interface keeps it.
EXPIRES_AFTER_SECONDS = 90 * 24 * 60 * 60
#: An answer's id: when it was asked (epoch seconds) and a random part.
ANSWER_ID = re.compile(r"^mcp-(\d{10})-[0-9a-f]{32}$")
CHAT_ASSISTANT = "CHAT_ASSISTANT"

STILL_ANSWERING = (
    "The meeting assistant is still answering. Call get_meeting_assistant_answer with this "
    "meetingId and answerId in a few seconds; the answer also appears in the meeting's "
    "assistant conversation on the meeting page."
)
NO_ANSWER = (
    "The meeting assistant gave no answer. It may be turned off on this deployment, or it "
    "could not answer in time; ask again, or ask a narrower question."
)
#: What the orchestrator stores in place of an answer the meeting assistant did
#: not give (its NO_ANSWER_TEXT): reported as failed.
NO_ANSWER_TEXT = "The meeting assistant could not answer this question. Please ask again."


def _answer_row(call_id: str, answer_id: str) -> Optional[Dict[str, Any]]:
    """The answer's transcript row, a placeholder while it is being written, or None."""
    row = (
        calls_table()
        .get_item(Key={"PK": f"trs#{call_id}", "SK": f"s#{answer_id}"}, ConsistentRead=True)
        .get("Item")
    )
    if not row or row.get("Channel") != CHAT_ASSISTANT:
        return None
    return row


def _answered(row: Optional[Dict[str, Any]]) -> Optional[str]:
    if row and row.get("IsPartial") is False and row.get("Transcript"):
        return str(row["Transcript"])
    return None


def _reply(call_id: str, answer_id: str, status: str, **fields: Any) -> Dict[str, Any]:
    return {"meetingId": call_id, "answerId": answer_id, "status": status, **fields}


def execute(
    caller: Caller, meeting_id: str, question: Any, wait_seconds: float = ANSWER_WAIT_SECONDS
) -> Dict[str, Any]:
    """The meeting assistant's answer to `question`, or the id to fetch it by once it is stored."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question is required")
    question = question.strip()
    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError(f"question is longer than {MAX_QUESTION_CHARS} characters; shorten it")
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or meeting_id.strip()

    now = time.time()
    answer_id = f"mcp-{int(now)}-{uuid.uuid4().hex}"
    payload = {
        "CallId": call_id,
        "Channel": CHAT_ASSISTANT,
        "SegmentId": f"mcp-{uuid.uuid4()}",
        # The orchestrator stores the answer under this id, so it can be read back.
        "AnswerSegmentId": answer_id,
        "StartTime": now,
        "EndTime": now + 1,
        "Transcript": question,
        "ConversationHistory": [],
        "Speaker": caller.user_id,
        "IsPartial": False,
        "Status": "TRANSCRIBING",
        "CreatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ExpiresAfter": int(now) + EXPIRES_AFTER_SECONDS,
        "Owner": caller.user_id,
        # Named on the answer's metering records; nothing is streamed to them.
        "RequestedBy": caller.user_id,
    }
    table = os.environ.get("CALLS_TABLE", "")
    try:
        reservation = lma_request_limits.reserve(
            counter_client(), table, caller.user_id, caller.is_admin
        )
    except lma_request_limits.DailyLimitReached as refused:
        raise ValueError(str(refused)) from refused
    try:
        invoke_function_async(os.environ.get("ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN", ""), payload)
    except Exception:
        lma_request_limits.release(counter_client(), table, reservation)
        raise

    deadline = time.monotonic() + wait_seconds
    while True:
        answer = _answered(_answer_row(call_id, answer_id))
        if answer == NO_ANSWER_TEXT:
            return _reply(call_id, answer_id, "failed", question=question, message=NO_ANSWER)
        if answer:
            return _reply(call_id, answer_id, "answered", question=question, answer=answer)
        if time.monotonic() >= deadline:
            return _reply(call_id, answer_id, "pending", question=question, message=STILL_ANSWERING)
        time.sleep(POLL_SECONDS)


def get_answer(caller: Caller, meeting_id: str, answer_id: Any) -> Dict[str, Any]:
    """The answer ask_meeting_assistant returned the id of, once it is stored."""
    match = ANSWER_ID.match(answer_id.strip()) if isinstance(answer_id, str) else None
    if not match:
        raise ValueError("answerId is not an id ask_meeting_assistant returned")
    answer_id = answer_id.strip()
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or meeting_id.strip()
    row = _answer_row(call_id, answer_id)
    answer = _answered(row)
    if answer and answer != NO_ANSWER_TEXT:
        return _reply(call_id, answer_id, "answered", answer=answer)
    age = time.time() - int(match.group(1))
    if (
        answer == NO_ANSWER_TEXT
        or age > ANSWER_DEADLINE_SECONDS
        or (row is None and age > STARTED_WITHIN_SECONDS)
    ):
        return _reply(call_id, answer_id, "failed", message=NO_ANSWER)
    return _reply(call_id, answer_id, "pending", message=STILL_ANSWERING)
