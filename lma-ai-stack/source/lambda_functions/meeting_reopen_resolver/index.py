# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""reopenMeeting: allow one more capture session on an existing meeting.

A streaming client (the Desktop Capture App) that is to continue an existing
meeting calls this first, then streams to the WebSocket transcriber with the
meeting's CallId and the session number answered here. See
docs/desktop-capture-app.md#continue-an-existing-meeting and
docs/websocket-streaming-api.md.

What it does, in order:

1. Reads the meeting record. The caller must be the meeting's owner or an Admin;
   being one of the people the meeting is shared with is not enough. Only then
   is a missing meeting answered as such.
2. Refuses a meeting whose transcript has been deleted, and one that is still
   being captured (Status STARTED or TRANSCRIBING).
3. Works out the new session's number and where it starts on the transcript
   timeline, as a Virtual Participant rejoin does (lma_sessions).
4. Allows the session on the meeting record with a conditional write.

The meeting itself is not changed otherwise: it stays as it is until the
session's START event arrives, and the call event processor then makes it live
again (startCallSession), once. A session that never starts leaves the meeting,
and any transcript deletion scheduled for it, as they were.

A refusal is answered as ``{"errorType": ..., "message": ...}``, which the
resolver's response template raises as a GraphQL error of that type, so a
client can tell the refusals apart:

* ``Unauthorized`` -- the caller is not the meeting's owner, an Admin or a
  backend role; such a caller is given this one answer whether or not a
  meeting has the CallId.
* ``MeetingNotFound`` -- no meeting has this CallId (answered to an Admin or a
  backend role).
* ``TranscriptDeleted`` -- the meeting's transcript has been deleted.
* ``MeetingInProgress`` -- the meeting is still being captured, or a session
  allowed on it in the last PENDING_SESSION_SECONDS (a Virtual Participant
  rejoin that is still joining, for example) has not started yet.
* ``MeetingChanged`` -- the record changed during the call; try again.
* ``BadRequest`` -- the CallId is missing or not usable.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Mapping, Optional

import boto3
import lma_sessions

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

#: Statuses of a meeting that is still being captured, and how long an allowed
#: session is waited for (both in lma_sessions, shared with the rejoin).
LIVE_STATUSES = lma_sessions.LIVE_STATUSES
PENDING_SESSION_SECONDS = lma_sessions.PENDING_SESSION_SECONDS
PENDING_SESSION_MINUTES = PENDING_SESSION_SECONDS // 60
pending_session = lma_sessions.pending_session


def own_pending_session(meeting: Mapping[str, Any], identity: Mapping[str, Any]) -> bool:
    """Whether the pending session is one this caller allowed with reopenMeeting.

    A client whose START did not get through (refused, the connection failed,
    the app was closed) asks again; it is given the same session rather than
    being held off by its own. A Virtual Participant rejoin's pending session,
    or another user's, is never handed out.
    """
    return meeting.get("ReopenedVia") == lma_sessions.VIA_REOPEN_MEETING and meeting.get(
        "ReopenedBy"
    ) == lma_sessions.who(identity)


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


#: The longest CallId accepted; LMA's own are a meeting name and a timestamp.
MAX_CALL_ID_LENGTH = 1024

#: The one answer to a caller who is not the meeting's owner, an Admin or a
#: backend role, given too when no meeting has the CallId.
NOT_YOURS_MESSAGE = (
    "There is no meeting with this ID that you can continue. Only the meeting's owner or an "
    "Admin can continue a meeting."
)

_TABLE: Optional[Any] = None


def events_table() -> Any:
    global _TABLE  # pylint: disable=global-statement
    if _TABLE is None:
        _TABLE = boto3.resource("dynamodb").Table(os.environ["EVENT_SOURCING_TABLE"])
    return _TABLE


def refusal(error_type: str, message: str) -> Dict[str, str]:
    return {"errorType": error_type, "message": message}


def caller_identity(event: Mapping[str, Any]) -> Dict[str, Any]:
    """The caller: a signed-in user, or a backend role; an empty identity for
    anything else.

    A Cognito user is the meeting's owner or an Admin, or owns nothing here. A
    caller signing with an IAM role (the lma CLI and SDK, ``lma meetings
    reopen``) is a backend role, which may reopen any meeting, as it may end
    or rejoin any Virtual Participant (lma_sessions.is_backend_role). Any other
    IAM caller, an IAM user for example, owns nothing.
    """
    identity = event.get("identity") or {}
    if lma_sessions.is_backend_role(identity):
        return {"userArn": identity.get("userArn")}
    if not identity.get("username") or not (identity.get("claims") or identity.get("sub")):
        return {}
    return dict(identity)


def reopen_meeting(identity: Mapping[str, Any], call_id: Any) -> Dict[str, Any]:
    """Allow the next capture session on the meeting; answers with its number and offset."""
    if not isinstance(call_id, str) or not call_id.strip():
        return refusal("BadRequest", "A meeting ID is required.")
    call_id = call_id.strip()
    if len(call_id) > MAX_CALL_ID_LENGTH:
        return refusal("BadRequest", "That is not a meeting ID.")

    table = events_table()
    meeting = lma_sessions.read_meeting(table, call_id)
    # Ownership is checked first, and a caller who could not continue the
    # meeting is given the same answer whether or not it exists.
    if not lma_sessions.caller_owns_meeting(identity, meeting):
        LOGGER.info(
            "reopenMeeting: refused to a caller who is not the owner or an Admin (found: %s)",
            bool(meeting),
        )
        return refusal("Unauthorized", NOT_YOURS_MESSAGE)
    if not meeting:
        LOGGER.info("reopenMeeting: no meeting with the CallId given")
        return refusal(
            "MeetingNotFound",
            "There is no meeting with this ID. Copy the meeting ID from the meeting's page in LMA.",
        )
    if meeting.get("TranscriptDeletedAt"):
        return refusal(
            "TranscriptDeleted",
            "This meeting's transcript has been deleted, so the meeting cannot be continued.",
        )
    if meeting.get("Status") in LIVE_STATUSES:
        return refusal(
            "MeetingInProgress",
            "This meeting is still being captured. Continue it once it shows as Done in LMA.",
        )
    if pending_session(meeting):
        if own_pending_session(meeting, identity):
            LOGGER.info("reopenMeeting: answered the caller's own pending capture session again")
            return {
                "CallId": call_id,
                "SessionNumber": lma_sessions.session_number(meeting.get("SessionNumber")),
                "SessionOffsetSeconds": _number(meeting.get("SessionOffsetSeconds")),
                "ReopenedAt": str(meeting.get("ReopenedAt")),
            }
        return refusal(
            "MeetingInProgress",
            "This meeting was reopened a few minutes ago, by a Virtual Participant rejoin or by "
            "another user, and that capture has not started yet. Try again once it has ended, "
            f"or in {PENDING_SESSION_MINUTES} minutes.",
        )

    session = lma_sessions.next_session_number(
        meeting.get("SessionNumber"), meeting.get("SessionStartedNumber")
    )
    offset = lma_sessions.next_session_offset(
        lma_sessions.transcript_end_times(table, call_id), meeting
    )
    reopened_at = lma_sessions.now_iso()
    try:
        lma_sessions.allow_session(
            table,
            call_id,
            session,
            offset,
            lma_sessions.who(identity),
            via=lma_sessions.VIA_REOPEN_MEETING,
            now=reopened_at,
        )
    except lma_sessions.SessionNotAllowed:
        return refusal(
            "MeetingChanged",
            "The meeting changed while it was being reopened. Try again.",
        )
    LOGGER.info(
        "reopenMeeting: allowed capture session %s, at %ss on the meeting's timeline",
        session,
        offset,
    )
    return {
        "CallId": call_id,
        "SessionNumber": session,
        "SessionOffsetSeconds": offset,
        "ReopenedAt": reopened_at,
    }


def handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    """AppSync Lambda resolver entry point (reopenMeeting.request.vtl payload)."""
    field = (event.get("info") or {}).get("fieldName")
    if field != "reopenMeeting":
        return refusal("BadRequest", f"unsupported field {field}")
    data = (event.get("arguments") or {}).get("input") or {}
    return reopen_meeting(caller_identity(event), data.get("CallId"))
