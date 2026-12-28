# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The checks made when a subscription is opened.

1. The field admits the caller's role (``subscription_map.json``, from the
   schema's directives).
2. Its arguments are valid, and the ones the field needs are given.
3. The caller may read the meeting it names:

   * family A (``subscription.js``): a meeting that exists must be readable by
     getCall's rule; one not created yet may be subscribed to, since every
     message is filtered anyway;
   * family B (``meetingAccess.js``): an Admin, or the meeting exists and the
     caller is its owner or a SharedWith entry (a Participant an entry only);
   * family C (``participantTranscriptSubscription.js``): a Participant (not an
     Admin) whose name holds no ``[``, ``]`` or ``,``, and a SharedWith entry of
     the meeting, which must exist;
   * family D: the role only; each message is filtered.

The meeting is read with a consistent read (``read_meeting``).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from lma_access import can_read_meeting, is_admin, shared_with_entries
from lma_api import errors, specs
from lma_api.validation import MAX_ID_BYTES, validate_arguments

from .filters import SEPARATORS

TYPE = "Subscription"

#: The longest string argument (UTF-8 bytes) a subscription takes; the bound
#: applies to string arguments, the only kind subscriptions have. Meeting ids
#: are far shorter. The binding limit is DynamoDB's 1,024-byte sort key: the
#: meeting row (``c#<CallId>``) and the subscription's back-reference
#: (``s#<field>#<subscription id>#m#<CallId>``) put the CallId in one, and the
#: bound leaves room for the longest field name and a 64-character id.
MAX_ARGUMENT_BYTES = MAX_ID_BYTES


def plan(field: str) -> dict:
    found = specs.subscription_map()["subscriptions"].get(field)
    if found is None:
        raise errors.unauthorized(field, None, "api-group-floor")
    return found


def check(
    field: str,
    identity: Mapping[str, Any],
    role: str | None,
    arguments: Mapping[str, Any] | None,
    read_meeting: Callable[[str], dict | None],
) -> dict:
    """The subscription's arguments, checked; raises ``ApiError``."""
    entry = plan(field)
    if role not in entry["roles"]:
        raise errors.unauthorized(field, TYPE, "api-group-floor")
    args = validate_arguments(field, dict(arguments or {}))
    # validate_arguments already holds ID arguments (CallId) to MAX_ID_BYTES;
    # this covers the other string arguments (Channel).
    for name, value in args.items():
        if isinstance(value, str) and len(value.encode("utf-8")) > MAX_ARGUMENT_BYTES:
            raise errors.ApiError(
                f"Subscription argument {name} is longer than {MAX_ARGUMENT_BYTES} bytes",
                "ValidationError",
                status=400,
            )
    missing = [name for name in entry.get("required", []) if not args.get(name)]
    if missing:
        raise errors.ApiError(
            f"Subscription {field} needs {', '.join(missing)}", "ValidationError", status=400
        )
    family = entry["family"]
    call_id = args.get("CallId")
    username = identity.get("username")
    if family == "A":
        if call_id:
            meeting = read_meeting(call_id)
            if meeting is not None and not can_read_meeting(identity, meeting):
                raise errors.unauthorized(field, TYPE, "meeting-access")
    elif family == "B":
        # Only signed-in roles reach this point (the role floor above refuses an
        # IAM caller), so meetingAccess.js's backend-role branch has no
        # counterpart here.
        if not is_admin(identity):
            meeting = read_meeting(call_id) if call_id else None
            if (
                not can_read_meeting(identity, meeting, participant_as_entry_only=True)
                or meeting is None
            ):
                raise errors.unauthorized(field, TYPE, "meeting-access")
    elif family == "C":
        groups = identity.get("groups") if isinstance(identity.get("groups"), list) else []
        if (
            not isinstance(username, str)
            or not username
            or any(s in username for s in SEPARATORS)
            or "Participant" not in groups
            or "Admin" in groups
        ):
            raise errors.unauthorized(field, TYPE, "meeting-access")
        meeting = read_meeting(call_id)
        if meeting is None or username not in shared_with_entries(meeting.get("SharedWith")):
            raise errors.unauthorized(field, TYPE, "meeting-access")
    return args


def still_allowed(
    entry: Mapping[str, Any], subscription: Mapping[str, Any], meeting: Mapping[str, Any] | None
) -> bool:
    """Whether an open meeting subscription is still allowed after the meeting's
    sharing changed (``meeting`` the row as it is now, None when deleted)."""
    if meeting is None:
        return False
    role = subscription.get("Role")
    if role == "Admin" and entry["family"] != "C":
        return True
    username = subscription.get("Username")
    entries = shared_with_entries(meeting.get("SharedWith"))
    if username in entries:
        return True
    # As when subscribing: family C admits SharedWith entries only, and family B
    # a Participant as an entry only; otherwise (family A, and family B for an
    # Admin or a User) the owner is admitted too.
    if entry["family"] == "C" or (entry["family"] == "B" and role == "Participant"):
        return False
    return meeting.get("Owner") == username
