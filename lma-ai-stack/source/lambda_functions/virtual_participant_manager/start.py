# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Start now: launch a Virtual Participant that createVirtualParticipant just wrote.

The Create button and the embed view create the Virtual Participant's row
(createVirtualParticipant) and then ask for it to be started
(startVirtualParticipant). This module answers the second request:

1. Checks the caller: the Virtual Participant's owner or an Admin, the rule the
   end, delete and rejoin operations hold (access.caller_may_change).
2. Checks the row is waiting for its first launch: INITIALIZING, not scheduled,
   no meeting linked yet, and no launch asked for before.
3. Records the launch request on the row with a conditional write
   (launchRequestedAt), so a row is started once however often it is asked.
4. Starts the launcher state machine with the input rejoin.launch_input builds
   from the row and the verified identity: the owner and Virtual Participant
   are the row's, the browser profile and stored Zoom account are the owner's,
   and no Cognito token is passed (the Virtual Participant's own role signs its
   AppSync and Kinesis writes, and the meeting's owner is the row's).

A scheduled Virtual Participant is not started here: the VPScheduler function
launches it from its row at the meeting time.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict

from access import NotAuthorizedError, caller_may_change
from botocore.exceptions import ClientError
from join_again import mark_launch_failed
from rejoin import start_launch, without_password

logger = logging.getLogger(__name__)

#: The status createVirtualParticipant writes for a Virtual Participant to start now.
STARTABLE_STATUS = "INITIALIZING"


class StartRefused(Exception):
    """The Virtual Participant cannot be started; the message says why."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _refusal(vp: Dict[str, Any]) -> str:
    """Why the row is not waiting for its first launch, or "" when it is."""
    if vp.get("isScheduled") or vp.get("status") == "SCHEDULED":
        return "A scheduled Virtual Participant starts at its meeting time."
    if vp.get("status") != STARTABLE_STATUS:
        return f"The Virtual Participant is {vp.get('status')}; only a new one can be started."
    if vp.get("CallId") or vp.get("launchRequestedAt"):
        return "The Virtual Participant has already been started."
    return ""


def claim_launch(table: Any, vp_id: str, now: str) -> Dict[str, Any]:
    """Record the launch request; refused when another request recorded one first."""
    try:
        response = table.update_item(
            Key={"id": vp_id},
            UpdateExpression="SET launchRequestedAt = :now, updatedAt = :now",
            ConditionExpression=(
                "attribute_exists(id) AND #status = :initializing"
                " AND attribute_not_exists(launchRequestedAt) AND attribute_not_exists(CallId)"
                " AND (attribute_not_exists(isScheduled) OR isScheduled = :false)"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":now": now,
                ":initializing": STARTABLE_STATUS,
                ":false": False,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise StartRefused("The Virtual Participant has already been started.") from error
        raise
    return response.get("Attributes") or {}


def start_virtual_participant(manager: Any, vp_id: str, identity: Dict[str, Any]) -> Dict:
    """Launch the Virtual Participant now; answers with its row."""
    vp = manager.get_virtual_participant(vp_id) if vp_id else None
    if not caller_may_change(identity, vp):
        # Told the same way whether or not the row exists.
        raise NotAuthorizedError(
            f"User {identity.get('username')} is not authorized to start "
            f"Virtual Participant {vp_id}"
        )
    if not vp:
        raise ValueError(f"Virtual Participant {vp_id} not found")
    refusal = _refusal(vp)
    if refusal:
        raise StartRefused(refusal)

    claimed = claim_launch(manager.table, vp_id, _now_iso())
    row = {**vp, **claimed}
    try:
        # The row's first launch, so its id is the launch token.
        start_launch(row, identity, vp_id)
    except Exception as error:  # noqa: BLE001 - recorded on the row, then raised
        logger.exception(f"VP {vp_id}: launch did not start")
        mark_launch_failed(manager.table, vp_id)
        raise RuntimeError("The Virtual Participant could not be launched.") from error
    logger.info(f"VP {vp_id}: launch started")
    return without_password(row)
