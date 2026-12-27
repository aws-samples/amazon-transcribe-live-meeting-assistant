# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Ownership checks shared by the VNC token-minting resolvers.

Both resolvers that hand out VNC credentials must agree on exactly who may view
a Virtual Participant, so the check lives in one module. Lambda packages are
built per ``CodeUri`` and cannot import across directories, so this file is
copied verbatim into each function's source directory -- the same convention
``microvm_client.py`` already follows in this tree. The copies are asserted
byte-identical by ``test_vp_access_copies_are_identical`` in
``vnc_edge_token/test_index.py``, so a change in one is a test failure until
it is applied to the other.

The VP id on its own is not a credential: it appears in URLs and logs. Access is
decided from the caller identity AppSync supplies, checked against the VP
record's own ``Owner`` / ``SharedWith`` attributes.
"""

from __future__ import annotations

#: The one refusal a caller who may not view a VP gets, whether or not it exists.
NOT_AUTHORIZED_MESSAGE = "Not authorized for this Virtual Participant"


class Refused(Exception):
    """A Virtual Participant the caller may not view: the REST API answers it with
    403 (its status follows the class name)."""


class NotFoundError(Exception):
    """A Virtual Participant that does not exist, told to an Admin: 404."""


#: What an Admin, who may view every VP, is told when the id names none.
VP_NOT_FOUND_MESSAGE = "Virtual Participant not found"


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


def caller_identity(identity: dict) -> str:
    """The caller's identity string, or "" when AppSync supplied none.

    The precedence matches virtual_participant_manager. ``identity.username``
    must stay in the chain: a live call failed because only the claims were
    consulted and that deployment populates ``identity.username`` instead.
    """
    claims = identity.get("claims", {}) or {}
    return claims.get("email") or claims.get("cognito:username") or identity.get("username") or ""


def caller_groups(identity: dict) -> list:
    """The caller's Cognito groups, normalised to a list."""
    claims = identity.get("claims", {}) or {}
    groups = identity.get("groups") or claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    return list(groups)


def authorize_vp_access(dynamodb, table_name: str, vp_id: str, identity: dict, logger) -> dict:
    """Return the VP's DynamoDB item once the caller is confirmed to have access.

    Raises when the caller has no identity, the VP does not exist, or the caller
    neither owns the VP, has had it shared with them, nor is an Admin.

    :param dynamodb: a boto3 ``dynamodb`` client (passed in so callers can stub it)
    """
    identity = identity or {}
    caller = caller_identity(identity)
    if not caller:
        logger.error(
            "No caller identity; claims=%s identity keys=%s",
            sorted(identity.get("claims", {}) or {}),
            sorted(identity),
        )
        raise Exception("Unauthenticated")

    # Admins may view any VP, matching the subscription filter's group check.
    is_admin = "Admin" in caller_groups(identity)

    vp = dynamodb.get_item(TableName=table_name, Key={"id": {"S": vp_id}}).get("Item")
    if not vp:
        if is_admin:
            raise NotFoundError(VP_NOT_FOUND_MESSAGE)
        # Any other caller gets the same answer for a VP that does not exist as
        # for one they may not view; the log says which it was.
        logger.warning("Caller %s asked for VP %s, which does not exist", caller, vp_id)
        raise Refused(NOT_AUTHORIZED_MESSAGE)

    # Field names and semantics match the canonical subscription filter in
    # lma_realtime's subscription filter: Owner (capital O) equals identity.username,
    # or identity.username is a whole entry of SharedWith, as the VTL access
    # checks compare it. A Virtual Participant row stores SharedWith as a
    # comma-separated String (and "Owner" with a capital O); a List or string
    # set is read too, through the same shared_with_entries rule.
    owner = vp.get("Owner", {}).get("S", "") or vp.get("owner", {}).get("S", "")
    shared_raw = vp.get("SharedWith") or {}
    shared = set(
        shared_with_entries(
            shared_raw.get("S")
            or shared_raw.get("SS")
            or [v.get("S") for v in shared_raw.get("L", [])]
        )
    )

    if not is_admin and caller != owner and caller not in shared:
        logger.warning(
            "Caller %s is not authorized for VP %s (owner=%s shared=%s)",
            caller,
            vp_id,
            owner,
            sorted(shared),
        )
        raise Refused(NOT_AUTHORIZED_MESSAGE)

    return vp


#: The resolvers' answer while a meeting's consent holds the live view.
LIVE_VIEW_HELD = "The live view opens once the meeting's consent allows recording and transcription"


def consent_holds_live_view(dynamodb, table_name: str, vp: dict, logger) -> bool:
    """Whether the meeting's consent record holds the live view of this VP.

    The live view shows the meeting as the Virtual Participant sees it, so it
    follows the same gate as recording and transcription: once the meeting's
    consent has been started (its record has a mode other than ``off``), the
    view opens only while the record's ``CaptureAllowed`` is true. A VP with no
    meeting yet, or a meeting whose consent has not been started, is not held,
    so an operator can still see a join that needs help. The meeting row is
    read consistently; a read that fails raises, so no token is minted then.

    :param table_name: the meetings table; "" when the function has none, and
        then nothing is held
    """
    call_id = (vp.get("CallId") or {}).get("S", "").strip()
    if not table_name or not call_id:
        return False
    key = {"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}}
    item = dynamodb.get_item(
        TableName=table_name,
        Key=key,
        ConsistentRead=True,
        ProjectionExpression="#c",
        ExpressionAttributeNames={"#c": "Consent"},
    ).get("Item")
    record = ((item or {}).get("Consent") or {}).get("M") or {}
    mode = (record.get("Mode") or {}).get("S", "")
    if not mode or mode == "off":
        return False
    held = (record.get("CaptureAllowed") or {}).get("BOOL") is not True
    if held:
        logger.info(
            "The live view of VP %s waits for the meeting's consent", vp.get("id", {}).get("S", "")
        )
    return held
