# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Tools that act on one meeting through the code paths the meeting page uses.

* end_meeting -- endVirtualParticipant for each of the meeting's Virtual
  Participants that has not finished (virtual_participants.end_vp).
* delete_meeting and share_meeting -- the meeting controls
  Lambda behind deleteMeetings and shareMeetings, invoked directly with the MCP
  caller's identity, so its own owner-or-Admin check applies as well as the one
  here. Those two mutations accept signed-in users only, so they cannot be
  called with this function's IAM role.
* regenerate_meeting_summary -- the summary regenerator behind
  regenerateCallSummary, invoked the same way, so its own access rule applies.
* get_meeting_cost -- getCallCost, the meeting page's Cost panel.
"""

import os
from typing import Any, Dict

from tools.access import (
    Caller,
    invoke_function,
    is_live,
    list_keys,
    require_meeting,
    require_meeting_manager,
    resolver_identity,
)
from tools.appsync_client import graphql
from tools.get_virtual_participant_status import shared_with_entries
from tools.recipients import recipients
from tools.summary_profiles import DEFAULT_PROFILE, existing_profile
from tools.url_helper import get_meeting_url
from tools.virtual_participants import active_vps_of_meeting, end_vp

DELETED = "Meetings deleted successfully"
SHARED = "Meetings shared successfully"

GET_CALL_COST = """
query GetCallCost($CallId: ID!) {
  getCallCost(CallId: $CallId) {
    CallId
    Currency
    TotalCost
    UnpricedCount
    PriceProfile
    PricesAsOf
    Region
    NotIncluded
    ComputedAt
    ContextTotals {
      Context
      Cost
    }
    RequesterTotals {
      Requester
      Cost
      RecordCount
    }
    Items {
      Context
      Service
      Unit
      Quantity
      UnitPrice
      Cost
      Priced
      Note
    }
  }
}
"""


def end_meeting(caller: Caller, meeting_id: str, reason: Any = None) -> Dict[str, Any]:
    """End the meeting's Virtual Participants, which ends the meeting."""
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or str(meeting_id).strip()
    vps, complete = active_vps_of_meeting(call_id)
    if not vps:
        if not complete:
            raise ValueError(
                f"No unfinished Virtual Participant of meeting {call_id} was found, but the "
                "Virtual Participant table is larger than one lookup covers, so one may exist. "
                "Find it with list_virtual_participants and end it with end_virtual_participant."
            )
        if is_live(meeting):
            raise ValueError(
                f"Meeting {call_id} is not being captured by a Virtual Participant. It is "
                "streamed from a browser tab, the desktop capture app or the browser "
                "extension, and ends when the capture is stopped there."
            )
        raise ValueError(f"Meeting {call_id} has already ended (status {meeting.get('Status')})")
    ended = [end_vp(caller, vp, reason if isinstance(reason, str) else None) for vp in vps]
    return {
        "meetingId": call_id,
        "endedVirtualParticipants": ended,
        "message": "The Virtual Participant is leaving the meeting; the meeting ends and its "
        "summary is generated once it has left.",
        "meetingUrl": get_meeting_url(call_id),
    }


def _controls(field: str, caller: Caller, inputs: Dict[str, Any]) -> Dict[str, Any]:
    """Invoke the meeting controls Lambda as AppSync would for `field`."""
    event = {
        "identity": resolver_identity(caller),
        "arguments": {"input": inputs},
        "info": {"fieldName": field},
    }
    result = invoke_function(os.environ.get("MEETING_CONTROLS_FUNCTION", ""), event, 120)
    return result if isinstance(result, dict) else {}


def delete_meeting(caller: Caller, meeting_id: str, confirm: Any = False) -> Dict[str, Any]:
    """Delete the meeting and everything stored with it."""
    if confirm is not True:
        raise ValueError(
            "delete_meeting permanently deletes the meeting, its transcript, summary, "
            "recordings, key frames, chat attachments and consent record. Nothing is "
            "deleted until it is called again with confirm: true."
        )
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or str(meeting_id).strip()
    require_meeting_manager(meeting, caller, "delete it")
    outcome = _controls(
        "deleteMeetings", caller, {"Calls": [{"CallId": call_id, **list_keys(meeting)}]}
    )
    if outcome.get("Result") != DELETED:
        raise ValueError(outcome.get("Result") or "The meeting could not be deleted")
    return {"meetingId": call_id, "deleted": True}


SHARE_ACTIONS = ("add", "remove")


def share_meeting(
    caller: Caller, meeting_id: Any, users: Any, action: Any = None
) -> Dict[str, Any]:
    """share_meeting: add people to, or remove them from, those the meeting is shared with."""
    action = "add" if action in (None, "") else action
    if action not in SHARE_ACTIONS:
        raise ValueError("action must be add or remove")
    return change_sharing(caller, meeting_id, users, share=action == "add")


def change_sharing(caller: Caller, meeting_id: Any, users: Any, share: bool) -> Dict[str, Any]:
    """Add users to, or remove them from, the people the meeting is shared with."""
    addresses = recipients(users, "users")
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or str(meeting_id).strip()
    require_meeting_manager(meeting, caller, "change who it is shared with")
    # The write replaces the whole list (shareMeetings takes every recipient), on
    # condition that the list is still the one read here (ExpectedSharedWith): a
    # change made meanwhile, on the meeting page or by Meeting Sharing, is kept and
    # this one refused with a message to read the list again.
    current = shared_with_entries(meeting.get("SharedWith"))
    if share:
        wanted = current + [address for address in addresses if address not in current]
    else:
        wanted = [entry for entry in current if entry not in addresses]
    outcome = _controls(
        "shareMeetings",
        caller,
        {
            "Calls": [{"CallId": call_id, **list_keys(meeting), "ExpectedSharedWith": current}],
            "MeetingRecipients": ",".join(wanted),
        },
    )
    if outcome.get("Result") != SHARED:
        raise ValueError(outcome.get("Result") or "The meeting's sharing could not be changed")
    return {"meetingId": call_id, "sharedWith": wanted}


def regenerate_summary(
    caller: Caller, meeting_id: str, summary_profile: Any = None
) -> Dict[str, Any]:
    """Start a new summary of the meeting; it replaces the stored one when it finishes.

    ``summary_profile`` writes this summary with that profile; the meeting's own
    SummaryProfile is not changed. Checked against the configuration here, as the
    regenerator only checks a name's form.
    """
    profile = None
    if summary_profile is not None:
        profile = existing_profile(summary_profile) or DEFAULT_PROFILE
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or str(meeting_id).strip()
    inputs: Dict[str, Any] = {"CallId": call_id}
    if profile:
        inputs["SummaryProfile"] = profile
    event = {"arguments": {"input": inputs}, "identity": resolver_identity(caller)}
    outcome = invoke_function(os.environ.get("SUMMARY_REGENERATOR_FUNCTION", ""), event, 60)
    if not isinstance(outcome, dict) or not outcome.get("Success"):
        message = outcome.get("Message") if isinstance(outcome, dict) else None
        raise ValueError(f"The summary was not regenerated: {message or 'unknown reason'}")
    return {
        "meetingId": call_id,
        "started": True,
        "summaryProfile": profile or meeting.get("SummaryProfile") or DEFAULT_PROFILE,
        "message": "A new summary is being generated. It replaces the current one when it is "
        "done, usually within a few minutes; read it with get_meeting_summary.",
    }


def meeting_cost(caller: Caller, meeting_id: str) -> Dict[str, Any]:
    """The meeting's itemised cost estimate."""
    meeting = require_meeting(meeting_id, caller)
    call_id = meeting.get("CallId") or str(meeting_id).strip()
    cost = graphql(GET_CALL_COST, {"CallId": call_id}).get("getCallCost") or {}
    # As getCallCost answers a signed-in caller: every person's cost to an Admin
    # and the meeting's owner, and to anyone it is shared with their own only.
    if not caller.is_admin and meeting.get("Owner") != caller.user_id:
        cost["RequesterTotals"] = [
            t for t in cost.get("RequesterTotals") or [] if t.get("Requester") == caller.user_id
        ]
    return {"meetingId": call_id, **cost, "note": "An estimate computed from metering records."}
