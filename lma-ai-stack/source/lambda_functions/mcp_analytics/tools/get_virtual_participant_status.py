# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Tool: get_virtual_participant_status.

Lets the MCP agent poll the current state of a VP it launched. Returns the
high-level status, any error message, and — critically — whether the VP is
waiting on the human to solve a CAPTCHA / 2FA / SSO / consent challenge in
the VNC viewer (status == MANUAL_ACTION_REQUIRED).

The agent should poll this tool periodically after start_meeting_now if the
caller cares about reaching ACTIVE status (e.g. to confirm the meeting is
being recorded). On MANUAL_ACTION_REQUIRED, the agent should surface the
manualActionMessage to its user along with the virtualParticipantUrl so
they can open the LMA UI / VNC viewer and complete the challenge.
"""

import json
import logging
import os
from typing import Any, Dict

import boto3

from tools.url_helper import get_meeting_url, get_virtual_participant_url

logger = logging.getLogger()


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


def execute(
    virtual_participant_id: str,
    user_id: str = None,
    is_admin: bool = False,
) -> Dict[str, Any]:
    """Get the current status of a virtual participant.

    Args:
        virtual_participant_id: The id returned by start_meeting_now.
        user_id: User ID for access control.
        is_admin: Whether the caller is admin.

    Returns:
        Dict containing status, manual-action fields if applicable, vncUrl,
        meetingUrl, virtualParticipantUrl, and a human-readable summary.
    """
    if not virtual_participant_id:
        raise ValueError("virtualParticipantId is required")

    appsync_url = os.environ.get("APPSYNC_GRAPHQL_URL")
    if not appsync_url:
        raise ValueError("APPSYNC_GRAPHQL_URL environment variable not set")

    query = """
    query GetVirtualParticipant($id: ID!) {
      getVirtualParticipant(id: $id) {
        id
        meetingName
        meetingPlatform
        status
        Owner
        SharedWith
        CallId
        vncEndpoint
        vncReady
        manualActionType
        manualActionMessage
        manualActionTimeoutSeconds
        manualActionStartTime
        errorMessage
        createdAt
        updatedAt
      }
    }
    """
    variables = {"id": virtual_participant_id}

    import requests
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    session = boto3.Session()
    credentials = session.get_credentials()

    headers = {"Content-Type": "application/json"}
    body = json.dumps({"query": query, "variables": variables})
    request = AWSRequest(method="POST", url=appsync_url, data=body, headers=headers)
    SigV4Auth(credentials, "appsync", session.region_name).add_auth(request)
    response = requests.post(appsync_url, headers=dict(request.headers), data=body, timeout=(5, 30))
    response.raise_for_status()
    result = response.json()

    if "errors" in result:
        raise ValueError(f"Failed to load virtual participant: {result['errors'][0]['message']}")

    vp = (result.get("data") or {}).get("getVirtualParticipant")
    if not vp:
        raise ValueError(f"Virtual participant {virtual_participant_id} not found")

    # Per-user access control — admins see everything, owners see their own.
    if not is_admin and user_id:
        owner = vp.get("Owner") or ""
        if owner != user_id and user_id not in shared_with_entries(vp.get("SharedWith")):
            raise PermissionError("You do not have access to this virtual participant")

    status = vp.get("status") or "UNKNOWN"
    manual_action_required = status == "MANUAL_ACTION_REQUIRED"

    # Build a human-readable summary that the agent can read directly.
    if status == "ACTIVE":
        summary = "Virtual participant is in the meeting and recording is active."
    elif status == "JOINED":
        summary = "Virtual participant has joined the meeting."
    elif status == "JOINING":
        summary = "Virtual participant is joining the meeting."
    elif status == "INITIALIZING":
        summary = "Virtual participant is starting up — allocating compute."
    elif status == "WAITING_FOR_CAPACITY":
        summary = (
            "Waiting for compute capacity — the task is queued for placement. "
            "This usually clears within ~60-90 seconds."
        )
    elif status == "BOOTING":
        summary = (
            "Container started — pulling Chrome image and starting display, audio, and VNC server."
        )
    elif status == "REGISTERING_NETWORK":
        summary = "Registering live-view networking — typically 30–60 seconds."
    elif status == "HYDRATING_PROFILE":
        summary = "Restoring saved browser cookies / trusted-device markers from S3."
    elif status == "LAUNCHING_BROWSER":
        summary = "Launching the browser and platform extensions."
    elif status == "WARMING_PROFILE":
        summary = "Warming a new profile with first-launch browsing (one-time, ~15s)."
    elif status == "CONNECTING":
        summary = "Virtual participant is connecting to the meeting."
    elif status == "VNC_READY":
        summary = "Virtual participant browser is ready; about to navigate to the meeting."
    elif manual_action_required:
        action = vp.get("manualActionType") or "ATTENTION"
        message = vp.get("manualActionMessage") or "Manual action required."
        summary = (
            f"⚠ MANUAL ACTION REQUIRED ({action}): {message} "
            f"Open the LMA viewer to complete the challenge."
        )
    elif status == "FAILED":
        err = vp.get("errorMessage") or "Unknown error"
        summary = f"Virtual participant failed: {err}"
    elif status == "COMPLETED":
        summary = "Virtual participant has finished and left the meeting."
    elif status == "SCHEDULED":
        summary = "Virtual participant is scheduled to join later."
    else:
        summary = f"Virtual participant status: {status}"

    response_data: Dict[str, Any] = {
        "virtualParticipantId": vp["id"],
        "meetingName": vp.get("meetingName"),
        "meetingPlatform": vp.get("meetingPlatform"),
        "status": status,
        "summary": summary,
        "manualActionRequired": manual_action_required,
        "createdAt": vp.get("createdAt"),
        "updatedAt": vp.get("updatedAt"),
        "virtualParticipantUrl": get_virtual_participant_url(vp["id"]),
    }

    if manual_action_required:
        response_data["manualActionType"] = vp.get("manualActionType")
        response_data["manualActionMessage"] = vp.get("manualActionMessage")
        response_data["manualActionTimeoutSeconds"] = vp.get("manualActionTimeoutSeconds")
        response_data["manualActionStartTime"] = vp.get("manualActionStartTime")

    if status == "FAILED":
        response_data["errorMessage"] = vp.get("errorMessage")

    # meetingId is the LMA meeting, null until the VP has created it; callId is
    # its earlier name, kept for clients that read it.
    response_data["meetingId"] = vp.get("CallId") or None
    if vp.get("CallId"):
        response_data["callId"] = vp["CallId"]
        response_data["meetingUrl"] = get_meeting_url(vp["CallId"])

    if vp.get("vncEndpoint"):
        response_data["vncEndpoint"] = vp["vncEndpoint"]
        response_data["vncReady"] = vp.get("vncReady")

    return response_data
