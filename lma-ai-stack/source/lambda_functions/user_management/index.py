# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""AppSync Lambda resolver for user management operations.

Handles the admin-only `listUsers`, `createUser`, `setUserRole`,
`deleteUser` and `setUserAccountNames` fields, the two participant list
operations a meeting's owner may also call, `getMeetingParticipantAccounts` and
`createParticipantAccounts` (see "Participant accounts for a meeting" below for
their own checks), and `searchAccounts`, the participant list's account search
for Admins and Users (see "Finding an account for a participant list"). Cognito
is the single source of truth for accounts and roles; the names an account goes
by in meetings are kept in LMA (lma_consent.account_names in the configuration
layer). Users have one of three roles (appsync/role-matrix.json, effectiveRole):
  - Admin:       member of the "Admin" Cognito group
  - Participant: member of the "Participant" Cognito group and not of "Admin"
  - User:        in neither group

Authorization is enforced at three layers:
  1. AppSync schema `@aws_auth(cognito_groups: ["Admin"])` (primary)
  2. This handler re-verifies the caller's `cognito:groups` claim
     (defense-in-depth, in case the resolver is wired to a field without
     the directive by mistake)
  3. The UI hides the page for non-admins

Guard rails:
  - A caller cannot delete their own account or change their own role
  - Cannot delete the last remaining Admin, or move them to another role
    (lock-out protection)
  - Email must be well-formed and (optionally) in the allowed-domain list

Last sign-in: `listUsers` adds each user's last interactive sign-in time, which
the Cognito stack's PostAuthentication trigger writes to its sign-in table
(USER_SIGN_IN_TABLE, keyed by Cognito sub). A user with no item there has not
signed in since the trigger was deployed. When the table cannot be read the
times are left null and `lastSignInAvailable` is false, so the page does not
report "not recorded" for a time it could not read.

Ending access at once: after `setUserRole` and `deleteUser` the user's tokens
issued until then are refused by the LMA API's authorizer (a revocation record
in the realtime table, REALTIME_TABLE), and their open realtime WebSocket
connections are closed (REALTIME_MANAGEMENT_ENDPOINT), so a deleted user loses
access, and a user given another role reconnects with a token carrying it,
without waiting for their token to expire. See `_end_sessions`.

Last active: `listUsers` also adds each user's last activity, LastActiveAt in
the same table, which the Cognito stack's pre token generation trigger writes on
sign-in and token renewal and the MCP API key authorizer writes on API key use,
each at most once per 15 minutes. It is read and reported as the last sign-in is.
"""

import hashlib
import logging
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote

import boto3

# The configuration layer: who made each change (see _audit).
import lma_admin_audit  # pylint: disable=import-error
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

cognito = boto3.client("cognito-idp")

USER_POOL_ID = os.environ["USER_POOL_ID"]
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
PARTICIPANT_GROUP = os.environ.get("PARTICIPANT_GROUP", "Participant")
ALLOWED_SIGNUP_EMAIL_DOMAINS = os.environ.get("ALLOWED_SIGNUP_EMAIL_DOMAINS", "")

ADMIN_ROLE = "Admin"
USER_ROLE = "User"
PARTICIPANT_ROLE = "Participant"
VALID_ROLES = (ADMIN_ROLE, USER_ROLE, PARTICIPANT_ROLE)
# The table that holds each user's meeting notification preferences
# (PK "usr#<username>", SK "notification-prefs"), deleted with the user.
EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
# The Virtual Participant table, read for the owner and participant list of a
# Virtual Participant that has not created its meeting yet.
VIRTUAL_PARTICIPANT_TABLE = os.environ.get("VIRTUAL_PARTICIPANT_TABLE", "")
# The meeting consent resolver, told of each meeting in progress that counted a
# consent withdrawn before it is erased with its account.
MEETING_CONSENT_FUNCTION = os.environ.get("MEETING_CONSENT_FUNCTION", "")
# How long a withdrawn consent given in advance is kept, from its withdrawal.
MEETING_RECORD_EXPIRATION_DAYS = float(os.environ.get("MEETING_RECORD_EXPIRATION_IN_DAYS", "90"))
# The Cognito stack's table of last sign-in times (key "UserSub"); empty when the
# Cognito stack has none.
USER_SIGN_IN_TABLE = os.environ.get("USER_SIGN_IN_TABLE", "")
REALTIME_TABLE = os.environ.get("REALTIME_TABLE", "")
REALTIME_MANAGEMENT_ENDPOINT = os.environ.get("REALTIME_MANAGEMENT_ENDPOINT", "")
# BatchGetItem's limit on keys per request, and how often keys it leaves
# unprocessed (throttling) are retried.
BATCH_GET_MAX = 100
UNPROCESSED_RETRIES = 5
EMAIL_PATTERN = re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def pool_accepts_username(username: str) -> bool:
    """Whether the user pool can hold ``username``: Cognito's pattern,
    ``[\\p{L}\\p{M}\\p{S}\\p{N}\\p{P}]+``, of at most 128 characters."""
    return 0 < len(username) <= 128 and all(unicodedata.category(c)[0] in "LMSNP" for c in username)


class UnauthorizedError(Exception):
    """A refusal returned to the caller: the REST API answers it with 403 (its status
    follows the class name); the message keeps its ``Unauthorized:`` prefix."""


class ForbiddenError(Exception):
    """Raised when the caller is not authorized."""


class ValidationError(Exception):
    """Raised when input validation fails."""


def _get_caller_identity(event):
    """Extract caller's Cognito groups / username from AppSync event identity."""
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    username = claims.get("cognito:username") or identity.get("username") or claims.get("sub") or ""
    return {
        "username": username,
        "groups": groups,
        "is_admin": ADMIN_GROUP in groups,
        "role": effective_role(groups),
    }


def _audit(event, action, target, details=None):
    """Log, and keep as an audit entry, a change to an account once it is made.

    The changes are an Admin's, except createParticipantAccounts, which a
    meeting's owner may also make.

    lma_admin_audit (the configuration layer) names the caller as the
    configuration store names a revision's author, and writes the entry to the
    meetings table under ``admaudit#``, expiring with the meeting records. It
    never raises: the change is already made.
    """
    return lma_admin_audit.record(
        action,
        target,
        lma_admin_audit.actor_of(event),
        details=details,
        table=EVENT_SOURCING_TABLE,
        expiration_days=MEETING_RECORD_EXPIRATION_DAYS,
    )


def _require_role(caller, roles):
    """Defense-in-depth: enforce the operation's roles in the Lambda as well as
    in the AppSync directive on its field."""
    if caller["role"] not in roles:
        logger.warning(
            "Caller '%s' (role=%s) attempted an operation for %s",
            caller["username"],
            caller["role"],
            ", ".join(roles),
        )
        if roles == (ADMIN_ROLE,):
            raise ForbiddenError("Only Admin users can perform this operation")
        raise ForbiddenError("Your role cannot perform this operation")


def _validate_email(email):
    if not email or not EMAIL_PATTERN.match(email):
        raise ValidationError(f"Invalid email format: {email!r}")

    if ALLOWED_SIGNUP_EMAIL_DOMAINS.strip():
        allowed = [d.strip().lower() for d in ALLOWED_SIGNUP_EMAIL_DOMAINS.split(",") if d.strip()]
        if allowed:
            domain = email.split("@", 1)[1].lower()
            if domain not in allowed:
                raise ValidationError(
                    f"Email domain '{domain}' is not allowed. Allowed domains: {', '.join(allowed)}"
                )


def _validate_role(role):
    if role not in VALID_ROLES:
        raise ValidationError(f"Invalid role '{role}'. Must be one of: {', '.join(VALID_ROLES)}")


def effective_role(groups):
    """A user's role from their group names: Admin, then Participant, then User.

    The rule of appsync/role-matrix.json (effectiveRole); test_index.py holds
    this copy to its vectors. Group names compare exactly.
    """
    if ADMIN_GROUP in groups:
        return ADMIN_ROLE
    if PARTICIPANT_GROUP in groups:
        return PARTICIPANT_ROLE
    return USER_ROLE


def _group_names(username):
    """The user's Cognito group names. Raises ClientError when Cognito cannot say."""
    resp = cognito.admin_list_groups_for_user(Username=username, UserPoolId=USER_POOL_ID)
    return [g.get("GroupName") for g in resp.get("Groups", [])]


def _get_role_for_user(username):
    """A user's role for display, read from their Cognito group membership.

    A failed lookup reads as User so one throttled call degrades a listing
    rather than failing it. Decisions that depend on the role use
    _current_groups, which raises instead.
    """
    try:
        groups = _group_names(username)
    except ClientError as exc:
        logger.warning("Could not list groups for %s: %s", username, exc)
        return USER_ROLE
    return effective_role(groups)


def _current_groups(username):
    """A user's group names, for a decision that depends on them.

    Raises when they cannot be read: guessing would let the last-Admin guard
    pass for an Admin whose lookup was throttled.
    """
    try:
        return _group_names(username)
    except cognito.exceptions.UserNotFoundException as exc:
        raise ValidationError(f"User {username} not found") from exc


# The group each role is held through. A User is in neither role group.
ROLE_GROUPS = {ADMIN_ROLE: ADMIN_GROUP, PARTICIPANT_ROLE: PARTICIPANT_GROUP}


def _attr(user, name, default=None):
    for a in user.get("Attributes") or user.get("UserAttributes") or []:
        if a.get("Name") == name:
            return a.get("Value")
    return default


def _names_module():
    """lma_consent.account_names from the configuration layer.

    Imported when first needed, as the Meeting Consent settings are, so the
    operations that do not use the names do not depend on the layer.
    """
    try:
        # pylint: disable-next=import-outside-toplevel,import-error
        from lma_consent import account_names
    except ImportError as exc:
        raise ValidationError("Account names are not available on this deployment") from exc
    return account_names


def _clean_names(payload):
    """(display name, short names) from a request, or None when it names neither."""
    if payload.get("displayName") is None and payload.get("shortNames") is None:
        return None
    names = _names_module()
    try:
        return names.clean_names(payload.get("displayName"), payload.get("shortNames"))
    except names.InvalidNames as exc:
        raise ValidationError(str(exc)) from exc


def _save_names(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    email,
    sub,
    names,
    updated_by,
    confirmed=False,
    account_name=None,
    unchanged=False,
    phone_numbers=None,
):
    """Keep an account's names (a _clean_names answer) under its address.

    ``confirmed`` when an Admin keeps them: the names, and the user pool's
    ``name`` passed as ``account_name``, then count when attendees are matched
    to consent given in advance (lma_consent.account_names). ``phone_numbers``
    replaces the account's phone numbers (confirmed with the names); None
    keeps them as they are.
    """
    module = _names_module()
    if not EVENT_SOURCING_TABLE:
        raise ValidationError("Account names are not available on this deployment")
    try:
        return module.save_profile(
            boto3.client("dynamodb"),
            EVENT_SOURCING_TABLE,
            email=email,
            display_name=names[0],
            short_names=names[1],
            subject=sub,
            updated_by=updated_by or "LMA",
            now=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            confirmed=confirmed,
            account_name=account_name,
            unchanged=unchanged,
            phone_numbers=phone_numbers,
        )
    except (module.InvalidNames, module.NamesChanged) as exc:
        raise ValidationError(str(exc)) from exc


def _with_names(user, profile, sub):
    """The GraphQL `User` with the names kept for it, when they were kept for this account.

    ``unconfirmedNames`` are the account's names no Admin has set or
    confirmed, and ``unconfirmedPhoneNumbers`` its phone numbers no Admin has
    confirmed. The user pool's ``name`` is answered only when it is a valid
    display name.
    """
    mine = profile if profile and profile.get("Subject") == sub else {}
    user["displayName"] = mine.get("DisplayName") or None
    user["shortNames"] = list(mine.get("ShortNames") or [])
    user["phoneNumbers"] = list(mine.get("PhoneNumbers") or [])
    try:
        module = _names_module()
    except ValidationError:
        return user
    user["accountName"] = module.pool_name(user.get("accountName")) or None
    every = module.account_names(profile, {"sub": sub, "name": user["accountName"]}) or {}
    user["unconfirmedNames"] = list(every.get("unconfirmed") or [])
    user["unconfirmedPhoneNumbers"] = list(every.get("unconfirmed_phone_numbers") or [])
    return user


def _format_cognito_user(user):
    """Shape a Cognito user dict into the GraphQL `User` type."""
    username = user.get("Username")
    email = _attr(user, "email") or username
    created = user.get("UserCreateDate")
    created_iso = None
    if created is not None:
        # AppSync AWSDateTime must include a timezone designator
        created_iso = created.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {
        "username": username,
        "email": email,
        "role": _get_role_for_user(username),
        "status": user.get("UserStatus"),
        "enabled": user.get("Enabled", True),
        "createdAt": created_iso,
        "lastSignInAt": None,
        "lastActiveAt": None,
        "accountName": _attr(user, "name") or None,
        "displayName": None,
        "shortNames": [],
    }


def _last_sign_ins(subs):
    """Map each Cognito sub in ``subs`` to its recorded times.

    Each value is a dict with "lastSignInAt" and "lastActiveAt" (either may be
    None); a sub with neither recorded is left out.

    Returns None when the times cannot be read (no table configured, or
    DynamoDB refused), so a caller can tell "not recorded" from "unknown".
    """
    if not USER_SIGN_IN_TABLE:
        return None
    found = {}
    dynamodb = boto3.client("dynamodb")
    unique = sorted({sub for sub in subs if sub})
    try:
        for start in range(0, len(unique), BATCH_GET_MAX):
            chunk = unique[start : start + BATCH_GET_MAX]
            request = {
                USER_SIGN_IN_TABLE: {
                    "Keys": [{"UserSub": {"S": sub}} for sub in chunk],
                    "ProjectionExpression": "UserSub, LastSignInAt, LastActiveAt",
                }
            }
            attempt = 0
            while request:
                response = dynamodb.batch_get_item(RequestItems=request)
                for item in response.get("Responses", {}).get(USER_SIGN_IN_TABLE, []):
                    times = {
                        "lastSignInAt": (item.get("LastSignInAt") or {}).get("S") or None,
                        "lastActiveAt": (item.get("LastActiveAt") or {}).get("S") or None,
                    }
                    if times["lastSignInAt"] or times["lastActiveAt"]:
                        found[item["UserSub"]["S"]] = times
                request = response.get("UnprocessedKeys") or {}
                if request:
                    attempt += 1
                    if attempt > UNPROCESSED_RETRIES:
                        logger.warning("The sign-in table kept leaving keys unprocessed")
                        return None
                    time.sleep(min(0.05 * 2**attempt, 1.0))
    except (ClientError, BotoCoreError):
        logger.warning("Could not read the last sign-in times", exc_info=True)
        return None
    return found


def _count_admins():
    count = 0
    paginator = cognito.get_paginator("list_users_in_group")
    for page in paginator.paginate(UserPoolId=USER_POOL_ID, GroupName=ADMIN_GROUP):
        count += len(page.get("Users", []))
    return count


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


def list_users(_event, _args):
    """Return all users in the Cognito user pool with their role, last sign-in and last activity."""
    users = []
    subs = []
    paginator = cognito.get_paginator("list_users")
    for page in paginator.paginate(UserPoolId=USER_POOL_ID, Limit=60):
        for user in page.get("Users", []):
            users.append(_format_cognito_user(user))
            subs.append(_attr(user, "sub"))
    sign_ins = _last_sign_ins(subs)
    if sign_ins is not None:
        for user, sub in zip(users, subs):
            user.update(sign_ins.get(sub) or {})
    profiles = _read_names([user["email"] for user in users])
    for user, sub in zip(users, subs):
        _with_names(user, profiles.get((user["email"] or "").casefold()), sub)
    # Sort newest first
    users.sort(key=lambda u: u.get("createdAt") or "", reverse=True)
    logger.info("Listed %d users", len(users))
    return {"users": users, "lastSignInAvailable": sign_ins is not None}


def _read_names(emails):
    """The names kept for each address, by the address in lower case; {} when unreadable."""
    if not EVENT_SOURCING_TABLE or not emails:
        return {}
    try:
        module = _names_module()
        return module.read_profiles(boto3.client("dynamodb"), EVENT_SOURCING_TABLE, emails)
    except Exception:  # pylint: disable=broad-except
        # The listing and the search answer without the names rather than failing.
        logger.warning("Could not read the accounts' names", exc_info=True)
        return {}


def _meeting_to_invite_to(value):
    """((kind, id), meeting) for createUser's inviteToMeeting, or (None, None) when it is empty.

    The value is a Virtual Participant's id or a meeting's CallId, tried in that
    order. The caller is an Admin, who may name any meeting.
    """
    if value is None:
        return None, None
    if not isinstance(value, str):
        raise ValidationError("inviteToMeeting must be a meeting or Virtual Participant id")
    ref_id = value.strip()
    if not ref_id:
        return None, None
    if len(ref_id) > MAX_MEETING_REF_CHARS:
        raise ValidationError(f"inviteToMeeting must be at most {MAX_MEETING_REF_CHARS} characters")
    for kind in ("vp", "call"):
        meeting = _read_meeting_for_participants(kind, ref_id)
        if meeting is not None:
            return (kind, ref_id), meeting
    raise ValidationError(f"There is no meeting or Virtual Participant {ref_id!r}")


def create_user(event, args):
    """Create a new user in Cognito and add them to their role's group, if it has one.

    With ``inviteToMeeting``, the invitation names that meeting and links to its
    consent page, and the address is added to the meeting's participant list
    first, if it is not on it.
    """
    payload = args.get("input") or {}
    email = (payload.get("email") or "").strip()
    role = (payload.get("role") or "").strip()

    _validate_email(email)
    _validate_role(role)
    names = _clean_names(payload)
    meeting_ref, meeting = _meeting_to_invite_to(payload.get("inviteToMeeting"))

    logger.info(
        "Creating user email=%s role=%s%s", email, role, " for a meeting" if meeting_ref else ""
    )

    if meeting_ref:
        # Checked before the list is changed, so an existing account's address
        # is not added; createUser would refuse it below in any case.
        if _find_account(email) is not None:
            raise ValidationError(f"User with email {email} already exists")
        caller = _get_caller_identity(event)
        if _add_to_participant_list(meeting, email, caller["username"] or "LMA"):
            logger.info("Added the new user's address to the meeting's participant list")

    try:
        cognito.admin_create_user(
            UserPoolId=USER_POOL_ID,
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
            DesiredDeliveryMediums=["EMAIL"],
            # Read by the CustomMessage trigger: the role, and the meeting.
            ClientMetadata=_invitation_metadata(role, meeting_ref, meeting),
        )
    except cognito.exceptions.UsernameExistsException as exc:
        raise ValidationError(f"User with email {email} already exists") from exc

    group = ROLE_GROUPS.get(role)
    if group:
        try:
            cognito.admin_add_user_to_group(
                UserPoolId=USER_POOL_ID,
                Username=email,
                GroupName=group,
            )
        except ClientError:
            # Roll back the user creation if we couldn't set the group: a user
            # created for a Participant must not be left signing in as a User.
            logger.exception("Failed to add %s to %s; rolling back", email, group)
            try:
                cognito.admin_delete_user(UserPoolId=USER_POOL_ID, Username=email)
            except ClientError:
                logger.exception("Rollback delete also failed for %s", email)
            raise

    _audit(
        event,
        "user.create",
        email,
        {"role": role, "forMeeting": bool(meeting_ref), "namesSet": names is not None},
    )
    resp = cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=email)
    user = _format_cognito_user(resp)
    if names is None:
        return user
    sub = _attr(resp, "sub") or ""
    try:
        # An Admin names the account: the names count in meetings at once.
        profile = _save_names(
            email,
            sub,
            names,
            _get_caller_identity(event)["username"],
            confirmed=True,
            account_name=None if names[0] else _attr(resp, "name"),
        )
    except (ValidationError, ClientError, BotoCoreError) as exc:
        logger.warning("The new user's names could not be kept", exc_info=True)
        raise ValidationError(
            f"User {email} was created, but their names could not be saved ({exc}); "
            "edit them on the User Management page"
        ) from exc
    return _with_names(user, profile, sub)


def set_user_account_names(event, args):
    """An Admin sets the display name, short names and phone numbers of any account.

    The names are then confirmed: they count when attendees are matched to
    consent given in advance; so is the account's user pool ``name`` when no
    display name is kept, which is when it is shown as the display name.
    ``phoneNumbers`` replaces the account's phone numbers, which are confirmed
    with the names; without it they are kept as they are, each with the
    confirmation it had, and a ``confirmOnly`` sends them to confirm them. With
    ``confirmOnly`` (the User Management page's Confirm names), the names and
    ``accountName`` sent are the ones the Admin saw, and are confirmed only
    while they are still the ones kept; otherwise the Admin is asked to read
    them again. Without it, an ``accountName`` sent (Edit names sends the one
    its dialog showed) is checked the same way before the user pool name is
    confirmed.
    """
    caller = _get_caller_identity(event)
    payload = args.get("input") or {}
    username = (payload.get("username") or "").strip()
    if not username:
        raise ValidationError("username is required")
    names = _clean_names(payload) or ("", [])
    if not pool_accepts_username(username):
        # A username the user pool refuses (its length or characters) names nobody;
        # checked here so that any other Cognito parameter error stays a server error.
        raise ValidationError(f"User {username} not found")
    try:
        resp = cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=username)
    except cognito.exceptions.UserNotFoundException as exc:
        raise ValidationError(f"User {username} not found") from exc
    email = (_attr(resp, "email") or "").strip()
    if not email:
        raise ValidationError("This user has no email address, which the names are kept with")
    sub = _attr(resp, "sub") or ""
    module = _names_module()
    pooled = module.pool_name(_attr(resp, "name"))
    confirm_only = payload.get("confirmOnly") is True
    # The user pool name counts only as the display name shown, when there is no other.
    if (
        (confirm_only or "accountName" in payload)
        and not names[0]
        and module.normalize_name(pooled)
        != module.normalize_name(module.pool_name(payload.get("accountName")))
    ):
        raise ValidationError("The user's account name changed since it was read; read it again")
    profile = _save_names(
        email,
        sub,
        names,
        caller["username"],
        confirmed=True,
        # The user pool name is the display name shown only when there is no other.
        account_name=None if names[0] else pooled,
        unchanged=confirm_only,
        phone_numbers=payload.get("phoneNumbers"),
    )
    # The audit entry says whether the numbers were set, never what they are.
    _audit(
        event,
        "user.set_names",
        username,
        {"confirmOnly": confirm_only, "phoneNumbersSet": payload.get("phoneNumbers") is not None},
    )
    return _with_names(_format_cognito_user(resp), profile, sub)


_REALTIME = {}


def _realtime_publisher():
    """The realtime publisher (lma_realtime, the configuration layer), built once;
    None on a deployment without the realtime table."""
    if not (REALTIME_TABLE and REALTIME_MANAGEMENT_ENDPOINT):
        return None
    if "publisher" not in _REALTIME:
        # pylint: disable=import-outside-toplevel,import-error
        from lma_realtime.publisher import Publisher
        from lma_realtime.sender import ApiGatewayManagementSender
        from lma_realtime.store import DynamoStore

        _REALTIME["publisher"] = Publisher(
            DynamoStore(boto3.client("dynamodb"), REALTIME_TABLE),
            ApiGatewayManagementSender(REALTIME_MANAGEMENT_ENDPOINT),
        )
    return _REALTIME["publisher"]


def _count_revocation_failure():
    """One RealtimePublishFailures count when no publisher could be built. The
    record is written as lma_realtime's publisher writes it, when that module
    imports; otherwise the logged error is all there is."""
    try:
        # pylint: disable=import-outside-toplevel,import-error
        from lma_realtime.publisher import Publisher

        Publisher._metric(1)  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("Could not count a failure to end a user's sessions")


def _end_sessions(username):
    """Refuse the tokens ``username`` holds now and close their realtime connections.

    The authorizer refuses a token issued before the revocation record (the REST
    API caches its answer for a token for up to a minute); the WebSocket
    connections are closed now. A user whose role changed signs in again, or
    renews their token, and gets one with the new role. Tried twice. A failure
    does not undo the change already made in Cognito: it is logged and counted in
    the RealtimePublishFailures metric, which the stack alarms on, and the
    tokens then end at their expiry.
    """
    try:
        publisher = _realtime_publisher()
    except Exception:  # pylint: disable=broad-exception-caught
        # The change in Cognito stands; the failure is reported, not raised.
        logger.exception("Could not reach the realtime table to end a user's sessions")
        _count_revocation_failure()
        return False
    if publisher is None:
        logger.warning(
            "No realtime table is configured: a changed or deleted user's sessions end "
            "at their tokens' expiry"
        )
        return False
    for attempt in range(2):
        try:
            publisher.revoke_user(username)
            return True
        except Exception:  # pylint: disable=broad-exception-caught
            if attempt:
                logger.exception("Could not end the sessions of a changed or deleted user")
                publisher.count_failures(1)
            else:
                time.sleep(0.2)
    return False


def set_user_role(event, args):
    """Move a user to another role by changing their role group membership.

    The new role's group is joined before the old one is left. Because Admin
    outranks Participant, a failure between the two steps leaves the user in
    either their old role or their new one, never a third; the error is
    reported, and repeating the change completes it.
    """
    caller = _get_caller_identity(event)
    payload = args.get("input") or {}
    username = (payload.get("username") or "").strip()
    role = (payload.get("role") or "").strip()

    if not username:
        raise ValidationError("username is required")
    _validate_role(role)
    if username.casefold() == (caller["username"] or "").casefold():
        raise ValidationError("You cannot change your own role. Ask another Admin.")

    groups = set(_current_groups(username))
    current = effective_role(groups)
    if current == ADMIN_ROLE and role != ADMIN_ROLE and _count_admins() <= 1:
        raise ValidationError(
            "Cannot change the role of the last remaining Admin user. "
            "Make another user an Admin first."
        )

    wanted = ROLE_GROUPS.get(role)
    logger.info("Changing the role of %s from %s to %s", username, current, role)
    if wanted and wanted not in groups:
        cognito.admin_add_user_to_group(
            UserPoolId=USER_POOL_ID, Username=username, GroupName=wanted
        )
    for group in ROLE_GROUPS.values():
        if group != wanted and group in groups:
            cognito.admin_remove_user_from_group(
                UserPoolId=USER_POOL_ID, Username=username, GroupName=group
            )
    _audit(event, "user.set_role", username, {"from": current, "to": role})
    if role != current:
        _end_sessions(username)

    resp = cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=username)
    return _format_cognito_user(resp)


def delete_user(event, args):
    """Delete a user from Cognito with guard rails.

    The consents the account gave in advance are withdrawn and kept for the
    meeting records' retention, or, with ``deleteConsentRecords``, erased:
    withdrawn first where in force (the meetings in progress that counted them
    are told), then removed, with an audit entry (lma_consent.administration).
    """
    caller = _get_caller_identity(event)
    payload = args.get("input") or {}
    username = (payload.get("username") or "").strip()
    erase_consents = payload.get("deleteConsentRecords") is True

    if not username:
        raise ValidationError("username is required")

    if username.casefold() == (caller["username"] or "").casefold():
        raise ValidationError("You cannot delete your own account")

    # Prevent deleting the last Admin (lock-out protection)
    target_role = effective_role(_current_groups(username))
    if target_role == ADMIN_ROLE and _count_admins() <= 1:
        raise ValidationError(
            "Cannot delete the last remaining Admin user. Create another Admin first."
        )

    sub, email, readable = _sub_and_email_of(username)
    if not readable:
        # Consents and names are kept under the address, for the account's sub;
        # without them nothing of the account's could be withdrawn or removed, so
        # nothing is deleted and the deletion can be repeated in full.
        logger.warning("A user to delete could not be read; nothing was deleted")
        raise ValidationError(NOT_READ_FIRST)
    logger.info("Deleting user %s (role=%s)", username, target_role)
    try:
        cognito.admin_delete_user(UserPoolId=USER_POOL_ID, Username=username)
    except cognito.exceptions.UserNotFoundException as exc:
        raise ValidationError(f"User {username} not found") from exc
    _end_sessions(username)
    # An account deleted with its consent records is named by its subject only,
    # as the erasure's own audit entry keeps no address either.
    _audit(
        event,
        "user.delete",
        sub if erase_consents else username,
        {"role": target_role, "subject": sub, "consentRecordsDeleted": erase_consents},
    )

    _delete_notification_preferences(username)
    _delete_last_sign_in(sub)
    if not erase_consents:
        _delete_account_names(email, sub)
        if not _withdraw_advance_consents(email, sub):
            raise ValidationError(f"{CONSENTS_NOT_PROCESSED}; {CONSENTS_RETRY}")
        return {"username": username, "success": True}
    # The erasure removes the account's names too, and its audit entry says so.
    erased = _erase_advance_consents(email, sub, caller["username"])
    return {"username": username, "success": True, "consentRecordsDeleted": erased}


#: What deleteUser answers when the account is deleted but its consents given in
#: advance could not be withdrawn or erased.
CONSENTS_NOT_PROCESSED = (
    "The user's account was deleted, but their consent records could not be processed"
)
CONSENTS_RETRY = "withdraw or erase them on My consents › All consents (admin)"
NOT_READ_FIRST = "The user's account could not be read, so nothing was deleted; try again"

#: The most erasures one account deletion runs, each removing up to MAX_ERASED consents.
MAX_ERASURE_ROUNDS = 5
#: No erasure round starts after this many seconds. The function has 30, and a
#: round already started (up to MAX_ERASED deletes) runs to its end.
ERASURE_SECONDS = 6.0


def _erase_advance_consents(email, sub, erased_by):
    """Erase the consents the deleted account gave in advance; how many were removed.

    The account is already deleted, so a failure is reported in words that say
    so, and the consents can still be erased on the All consents view.
    """
    if not EVENT_SOURCING_TABLE or not email or not sub:
        return 0
    deleted = 0
    try:
        # pylint: disable-next=import-outside-toplevel,import-error
        from lma_consent import administration

        now = datetime.now(timezone.utc)
        lambda_client = boto3.client("lambda")
        dynamodb = boto3.client("dynamodb")
        started = time.monotonic()
        # One erasure removes at most a bounded number; a few more rounds finish
        # an account with more, while time is left for them.
        for _round in range(MAX_ERASURE_ROUNDS):
            if _round and time.monotonic() - started >= ERASURE_SECONDS:
                break
            answer = administration.erase(
                dynamodb,
                EVENT_SOURCING_TABLE,
                email=email,
                subject=sub,
                erased_by=erased_by or "LMA",
                now=now,
                expires_after=int(now.timestamp() + MEETING_RECORD_EXPIRATION_DAYS * 86400),
                reason="account_deleted",
                pass_on=lambda consent: administration.pass_withdrawal_on(
                    lambda_client, MEETING_CONSENT_FUNCTION, consent, now
                ),
            )
            deleted += answer["Deleted"]
            if answer.get("NamesAndRequestsIncomplete"):
                logger.warning(
                    "A deleted user's names or requests to be added were not all removed"
                )
                _delete_account_names(email, sub)
            if not answer.get("MoreRemain"):
                break
    except (ImportError, ClientError, BotoCoreError) as exc:
        logger.warning("Could not erase a deleted user's consent records", exc_info=True)
        # At least what a deletion without erasure leaves: none still in force.
        # The names go with the account whether or not the erasure finished.
        _delete_account_names(email, sub)
        withdrawn = _withdraw_advance_consents(email, sub)
        done = f" ({deleted} were erased first)" if deleted else ""
        left = "those left are withdrawn" if withdrawn else "those left could not be withdrawn"
        raise ValidationError(
            f"The user was deleted, but their consent records could not all be erased{done} and "
            f"{left}; erase them on My consents › All consents (admin)"
        ) from exc
    logger.info("Erased %d consent records of a deleted user", deleted)
    if answer.get("MoreRemain"):
        # The names go with the account now; the erasure removes them only with
        # its last round. Those left are at least withdrawn, as a deletion
        # without erasure leaves them.
        _delete_account_names(email, sub)
        withdrawn = _withdraw_advance_consents(email, sub)
        left = "they are withdrawn" if withdrawn else "they could not be withdrawn"
        raise ValidationError(
            f"The user was deleted and {deleted} of their consent records were erased, but more "
            f"remain and {left}; erase them on My consents › All consents (admin)"
        )
    return deleted


def _sub_and_email_of(username):
    """The user's Cognito sub and email address, read before the user is deleted,
    and whether they were read.

    Read twice before giving up. A missing user answers ("", "", True): the
    delete itself reports it.
    """
    for attempt in range(2):
        try:
            user = cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=username)
        except cognito.exceptions.UserNotFoundException:
            return "", "", True
        except (ClientError, BotoCoreError):
            if attempt:
                logger.warning("Could not read a user before deleting them", exc_info=True)
                return "", "", False
            time.sleep(0.2)
            continue
        return _attr(user, "sub") or "", (_attr(user, "email") or "").strip(), True
    return "", "", False


def _consents_in_force(table, partition, now):
    """Every consent under one address neither withdrawn nor expired, a page at a time.

    An expired one stopped counting at its end date and keeps the expiry
    counted from then.
    """
    arguments = {
        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :ac)",
        "FilterExpression": "attribute_not_exists(WithdrawnAt) AND ValidUntil > :now",
        "ExpressionAttributeValues": {":pk": partition, ":ac": "ac#", ":now": now},
    }
    while True:
        page = table.query(**arguments)
        yield from page.get("Items", [])
        if not page.get("LastEvaluatedKey"):
            return
        arguments["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _withdraw_advance_consents(email, sub):
    """Withdraw the consents a deleted user gave in advance; whether that was done.

    Consents are kept under the account's email address (PK pmc#<address>, see
    advance_consent_resolver); only those the deleted account gave (its sub)
    and still in force are withdrawn, with the reason account_deleted, so no
    later meeting counts them. The records stay until they expire, as
    withdrawn ones do.
    """
    if not EVENT_SOURCING_TABLE or not email or not sub:
        return True
    table = boto3.resource("dynamodb").Table(EVENT_SOURCING_TABLE)
    moment = time.time()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment))
    # Kept for the meeting records' retention from now, as a consent the
    # person withdraws themselves is.
    expires = int(moment + MEETING_RECORD_EXPIRATION_DAYS * 86400)
    try:
        for item in _consents_in_force(table, f"pmc#{email.casefold()}", now):
            if item.get("Subject") != sub:
                continue
            try:
                table.update_item(
                    Key={"PK": item["PK"], "SK": item["SK"]},
                    UpdateExpression="SET WithdrawnAt = :w, WithdrawnReason = :r, ExpiresAfter = :e",
                    ConditionExpression="attribute_not_exists(WithdrawnAt)",
                    ExpressionAttributeValues={":w": now, ":r": "account_deleted", ":e": expires},
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
    except (ClientError, BotoCoreError):
        logger.warning(
            "Could not withdraw the consents given in advance by a deleted user", exc_info=True
        )
        return False
    return True


def _delete_account_names(email, sub):
    """Delete the names kept for the deleted account. Best effort: the user is gone.

    Only names kept for that account (its sub): names another account now holds
    for the address are left.
    """
    if not EVENT_SOURCING_TABLE or not email or not sub:
        return
    try:
        module = _names_module()
        client = boto3.client("dynamodb")
        profile = module.read_profile(client, EVENT_SOURCING_TABLE, email)
        if profile and profile.get("Subject") == sub:
            module.delete_profile(client, EVENT_SOURCING_TABLE, email)
    except Exception:  # pylint: disable=broad-except
        # The account is gone; its names no longer count for anyone (their sub).
        logger.warning("Could not delete the names of a deleted user", exc_info=True)


def _delete_last_sign_in(sub):
    """Delete the user's last sign-in time. Best effort: the user is gone."""
    if not USER_SIGN_IN_TABLE or not sub:
        return
    try:
        boto3.client("dynamodb").delete_item(
            TableName=USER_SIGN_IN_TABLE, Key={"UserSub": {"S": sub}}
        )
    except (ClientError, BotoCoreError):
        logger.warning("Could not delete the last sign-in time of %s", sub, exc_info=True)


def _delete_notification_preferences(username):
    """Delete the user's categories muted on every meeting. Best effort: the user is gone."""
    if not EVENT_SOURCING_TABLE:
        return
    try:
        boto3.resource("dynamodb").Table(EVENT_SOURCING_TABLE).delete_item(
            Key={"PK": f"usr#{username}", "SK": "notification-prefs"}
        )
    except ClientError:
        logger.warning(
            "Could not delete the notification preferences of %s", username, exc_info=True
        )


# ---------------------------------------------------------------------------
# Participant accounts for a meeting
# ---------------------------------------------------------------------------
#
# getMeetingParticipantAccounts and createParticipantAccounts are callable by a
# User as well as an Admin, for one meeting at a time, named by its CallId or,
# before a Virtual Participant has created it, by the Virtual Participant's id.
# Their own checks, in order:
#   1. A User must own the meeting (its Owner); an Admin may name any. A meeting
#      that does not exist is refused to a User in the same words as one they do
#      not own.
#   2. Only addresses on that meeting's participant list are looked up or
#      created; a request naming any other address is refused whole.
#   3. Only accounts that do not exist are created, and only ever in the
#      Participant group. An existing account is never changed.
#   4. The answer about an account is "none" or, to an Admin, its role; a User
#      is told only that an account exists ("account"). Nothing else.
#   5. A User creates at most PARTICIPANT_ACCOUNTS_PER_DAY accounts a UTC day
#      (counted in the event-sourcing table under usr#<username>); every caller
#      at most PARTICIPANT_ACCOUNTS_PER_REQUEST in one request.
#   6. AllowedSignUpEmailDomain applies as it does to createUser.
#   7. A User looks up at most PARTICIPANT_LOOKUPS_PER_DAY different addresses a
#      UTC day, across both operations (each counted once, however often it is
#      read), so a list cannot be rewritten again and again to look up any
#      address in the user pool.
#   8. Each account created is recorded (_audit, participant_account.create),
#      naming the caller from the verified token, the meeting the request named
#      and the new account's address; never the name the list gives it.
# The owner is compared exactly, as the meeting preparation resolver's write
# condition and the web UI compare it.

NO_ACCOUNT = "none"
#: What a User is told of an address that has an account: that it has one, not its role.
HAS_ACCOUNT = "account"
#: An address whose account could not be looked up (the user pool kept throttling).
UNKNOWN_ACCOUNT = "unknown"
THROTTLE_CODES = ("TooManyRequestsException", "ThrottlingException")
LOOKUP_ATTEMPTS = 4
LOOKUP_BACKOFF_SECONDS = 0.2
#: Seconds one answer spends on lookups (the function has 30); an address not
#: looked up by then, or throttled past it, is answered "unknown" at once.
LOOKUP_DEADLINE_SECONDS = 15.0
#: A meeting lists at most this many people (normalize_participants in the
#: configuration layer's lma_meeting_preparation/rules.py).
MAX_PARTICIPANTS = 100
#: The longest meeting or Virtual Participant id createUser's inviteToMeeting takes.
MAX_MEETING_REF_CHARS = 256
PARTICIPANT_ACCOUNTS_PER_DAY = int(os.environ.get("PARTICIPANT_ACCOUNTS_PER_DAY", "25"))
PARTICIPANT_ACCOUNTS_PER_REQUEST = 25
#: Three full participant lists' worth of different addresses (MAX_PARTICIPANTS each).
PARTICIPANT_LOOKUPS_PER_DAY = int(os.environ.get("PARTICIPANT_LOOKUPS_PER_DAY", "300"))
LOOKUP_WORKERS = 8
# The daily counts are kept for two days, then the table's time to live removes them.
DAILY_COUNT_TTL_SECONDS = 2 * 86400


def _meeting_ref(args):
    """(kind, id) for the meeting a request names: exactly one of the two ids."""
    call_id = (args.get("CallId") or "").strip()
    vp_id = (args.get("VirtualParticipantId") or "").strip()
    if bool(call_id) == bool(vp_id):
        raise ValidationError(
            "Name the meeting with exactly one of CallId and VirtualParticipantId"
        )
    return ("call", call_id) if call_id else ("vp", vp_id)


def _plain_participants(value):
    """The stored participant list as [{"name", "email"}], whatever DynamoDB shape it has."""
    if not isinstance(value, dict) or "L" not in value:
        return []
    participants = []
    for entry in value["L"]:
        fields = (entry or {}).get("M") or {}
        email = (fields.get("email") or {}).get("S")
        if isinstance(email, str) and email.strip():
            participants.append(
                {"name": (fields.get("name") or {}).get("S") or "", "email": email.strip()}
            )
    return participants


def _read_meeting_for_participants(kind, ref_id):
    """The owner and participant list of the meeting, or None when there is none."""
    dynamodb = boto3.client("dynamodb")
    if kind == "call":
        item = _meeting_item(dynamodb, ref_id)
        if not item:
            return None
        return {
            "owner": (item.get("Owner") or {}).get("S") or "",
            "participants": _plain_participants(item.get("Participants")),
            "name": ref_id,
            "listed_on": ("call", ref_id),
        }
    if not VIRTUAL_PARTICIPANT_TABLE:
        raise ValidationError("Virtual Participant records are not available")
    item = dynamodb.get_item(
        TableName=VIRTUAL_PARTICIPANT_TABLE,
        Key={"id": {"S": ref_id}},
        ProjectionExpression="#o, participants, meetingName, CallId",
        ExpressionAttributeNames={"#o": "Owner"},
    ).get("Item")
    if not item:
        return None
    meeting = {
        "owner": (item.get("Owner") or {}).get("S") or "",
        "participants": _plain_participants(item.get("participants")),
        "name": (item.get("meetingName") or {}).get("S") or "",
        "listed_on": ("vp", ref_id),
    }
    # Once the Virtual Participant has created its meeting, the meeting's list
    # is the one its owner edits (updateCallParticipants), so it is the one
    # read, as the consent page reads it (advance_consent_resolver.meeting_of).
    linked = (item.get("CallId") or {}).get("S") or ""
    row = _meeting_item(dynamodb, linked) if linked else None
    if row and ((row.get("Owner") or {}).get("S") or "") == meeting["owner"]:
        meeting["participants"] = _plain_participants(row.get("Participants"))
        meeting["listed_on"] = ("call", linked)
    return meeting


def _meeting_item(dynamodb, call_id):
    """The meeting row's Owner and Participants, or None."""
    if not EVENT_SOURCING_TABLE:
        raise ValidationError("Meeting records are not available")
    return dynamodb.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
        ProjectionExpression="#o, Participants",
        ExpressionAttributeNames={"#o": "Owner"},
    ).get("Item")


def _meeting_for_caller(caller, args):
    """The meeting the request names, once the caller is known to own it or to be an Admin."""
    kind, ref_id = _meeting_ref(args)
    meeting = _read_meeting_for_participants(kind, ref_id)
    if caller["is_admin"]:
        if meeting is None:
            raise ValidationError("There is no such meeting")
        return meeting
    username = caller["username"] or ""
    if meeting is None or not username or meeting["owner"] != username:
        raise ForbiddenError("only the meeting's owner or an Admin may do this")
    return meeting


def _find_account(email):
    """The username of the account with this email address, or None.

    Accounts made in LMA have the address as their username, which the user pool
    compares ignoring case; an account whose username differs is found by its
    email attribute, as given and in lower case.
    """
    try:
        user = cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=email)
        return user.get("Username") or email
    except cognito.exceptions.UserNotFoundException:
        pass
    if '"' in email or "\\" in email:
        return None
    for candidate in dict.fromkeys((email, email.lower())):
        found = cognito.list_users(
            UserPoolId=USER_POOL_ID, Filter=f'email = "{candidate}"', Limit=2
        ).get("Users", [])
        if found:
            return found[0].get("Username")
    return None


def _throttled(exc):
    return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in (
        THROTTLE_CODES
    )


def _account_of(email, deadline=None):
    """ "none", the role of the account with this address, or "unknown".

    A lookup the user pool throttles is tried again after a pause, up to
    LOOKUP_ATTEMPTS times; an address still throttled is answered "unknown",
    so one busy moment does not fail the answer for the whole list. Past
    ``deadline`` (a time.monotonic() value) no lookup or pause is started.
    """
    for attempt in range(LOOKUP_ATTEMPTS):
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            username = _find_account(email)
            if username is None:
                return NO_ACCOUNT
            return effective_role(_group_names(username))
        except ClientError as exc:
            if not _throttled(exc):
                raise
            pause = LOOKUP_BACKOFF_SECONDS * 2**attempt
            if attempt + 1 < LOOKUP_ATTEMPTS and (
                deadline is None or time.monotonic() + pause < deadline
            ):
                time.sleep(pause)
            else:
                break
    logger.warning("An account lookup could not be made; answered unknown")
    return UNKNOWN_ACCOUNT


def _accounts_of(emails):
    """Each address's account answer, looked up a few at a time, within LOOKUP_DEADLINE_SECONDS."""
    deadline = time.monotonic() + LOOKUP_DEADLINE_SECONDS
    with ThreadPoolExecutor(max_workers=LOOKUP_WORKERS) as pool:
        return dict(zip(emails, pool.map(lambda email: _account_of(email, deadline), emails)))


def _address_key(email):
    """An address as the daily lookup count records it: a hash, compared ignoring case."""
    return hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()[:32]


def _reserve_lookups(caller, emails, now):
    """Count a User's lookups of addresses not already looked up today; refuse past the limit.

    Each distinct address is counted once a UTC day, however often the same list
    is read again, so ordinary use of one meeting does not use up the day. The
    day's item keeps a hash of each address counted, never the address itself.
    """
    if caller["is_admin"] or not emails:
        return
    dynamodb = boto3.client("dynamodb")
    key = _daily_count_key(caller["username"], now, "participant-lookups")
    item = (
        dynamodb.get_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=key,
            ConsistentRead=True,
            ProjectionExpression="Seen",
        ).get("Item")
        or {}
    )
    seen = set((item.get("Seen") or {}).get("SS") or [])
    fresh = sorted({_address_key(email) for email in emails} - seen)
    if not fresh:
        return
    room = PARTICIPANT_LOOKUPS_PER_DAY - len(fresh)
    refused = (
        f"You have looked up the accounts of {PARTICIPANT_LOOKUPS_PER_DAY} different addresses "
        "today, the most a day; an Admin can look up the rest, or try again tomorrow (UTC)"
    )
    if room < 0:
        raise ValidationError(refused)
    try:
        dynamodb.update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=key,
            UpdateExpression="ADD LookupCount :count, Seen :fresh SET ExpiresAfter = :ttl",
            ConditionExpression="attribute_not_exists(LookupCount) OR LookupCount <= :room",
            ExpressionAttributeValues={
                ":count": {"N": str(len(fresh))},
                ":fresh": {"SS": fresh},
                ":room": {"N": str(room)},
                ":ttl": {"N": str(int(now) + DAILY_COUNT_TTL_SECONDS)},
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise ValidationError(refused) from exc
        raise


def get_meeting_participant_accounts(event, args):
    """Each person on the meeting's list, as the list names them, with their account answer."""
    caller = _get_caller_identity(event)
    meeting = _meeting_for_caller(caller, args)
    participants = meeting["participants"]
    _reserve_lookups(caller, [p["email"] for p in participants], time.time())
    accounts = _accounts_of([p["email"] for p in participants])
    return [
        {
            "name": p["name"],
            "email": p["email"],
            "account": _answer_for(caller, accounts[p["email"]]),
        }
        for p in participants
    ]


def _answer_for(caller, account):
    """An account answer as the caller may see it: the role to an Admin, presence to a User."""
    if caller["is_admin"] or account in (NO_ACCOUNT, UNKNOWN_ACCOUNT):
        return account
    return HAS_ACCOUNT


def _domain_allowed(email):
    try:
        _validate_email(email)
    except ValidationError:
        return False
    return True


def _daily_count_key(username, now, kind="participant-accounts"):
    return {
        "PK": {"S": f"usr#{username}"},
        "SK": {"S": f"{kind}#{time.strftime('%Y-%m-%d', time.gmtime(now))}"},
    }


def _reserve_daily_slot(username, now):
    """Count one more account against the caller's day; False when the day is used up."""
    try:
        boto3.client("dynamodb").update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_daily_count_key(username, now),
            UpdateExpression="ADD CreatedCount :one SET ExpiresAfter = :ttl",
            ConditionExpression="attribute_not_exists(CreatedCount) OR CreatedCount < :limit",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":limit": {"N": str(PARTICIPANT_ACCOUNTS_PER_DAY)},
                ":ttl": {"N": str(int(now) + DAILY_COUNT_TTL_SECONDS)},
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _release_daily_slot(username, now):
    """Give back a slot reserved for an account that was not created. Best effort."""
    try:
        boto3.client("dynamodb").update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_daily_count_key(username, now),
            UpdateExpression="ADD CreatedCount :minus",
            ExpressionAttributeValues={":minus": {"N": "-1"}},
        )
    except (ClientError, BotoCoreError):
        logger.warning("Could not give back a daily participant account slot", exc_info=True)


def _remaining_today(username, now):
    try:
        item = (
            boto3.client("dynamodb")
            .get_item(
                TableName=EVENT_SOURCING_TABLE,
                Key=_daily_count_key(username, now),
                ConsistentRead=True,
            )
            .get("Item")
            or {}
        )
    except (ClientError, BotoCoreError):
        return None
    used = int((item.get("CreatedCount") or {}).get("N") or 0)
    return max(PARTICIPANT_ACCOUNTS_PER_DAY - used, 0)


def _advance_consent_enabled():
    """Whether Meeting Consent › Allow consent given in advance is on, read now.

    Read as advance_consent_resolver reads it (the configuration layer's
    Meeting Consent section, with the shipped defaults where nothing is set).
    False when the read fails (the invitation then says nothing about it); the shipped
    default when no configuration table is named.
    """
    try:
        # pylint: disable=import-outside-toplevel,import-error
        from lma_config import (  # configuration layer
            MEETING_CONSENT,
            ConfigurationStore,
            ConfigurationTableNotConfigured,
            offered_settings,
        )
        from lma_consent import rules as consent_rules  # configuration layer

        # pylint: enable=import-outside-toplevel,import-error
    except ImportError:
        logger.warning("The configuration layer is not available; the invitation omits consent")
        return False
    try:
        try:
            values = ConfigurationStore().get_section(MEETING_CONSENT.name).values
        except ConfigurationTableNotConfigured:
            values = {}
        settings = consent_rules.effective_settings(offered_settings(MEETING_CONSENT.name, values))
        return bool(settings.get("advanceConsentEnabled"))
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not read the meeting consent settings", exc_info=True)
        return False


def _invitation_metadata(role, meeting_ref=None, meeting=None):
    """The client metadata the invitation is sent with.

    Read by the user pool's CustomMessage trigger
    (lma-cognito-stack/source/custom_message): the account's role, whether
    consent given in advance is on (which decides what the invitation says about
    the My consents page), and for an account invited to a meeting, the meeting
    and the query of its consent page, from which the trigger builds the link
    with the web UI's address. Cognito passes client metadata to the trigger
    only; it is not stored.
    """
    metadata = {"lmaRole": role}
    if _advance_consent_enabled():
        metadata["lmaAdvanceConsent"] = "on"
    if meeting_ref:
        kind, ref_id = meeting_ref
        metadata.update(
            {
                "lmaInvitation": "meeting_participant",
                "meetingName": ((meeting or {}).get("name") or "")[:200],
                "consentQuery": f"{'meeting' if kind == 'call' else 'vp'}={quote(ref_id, safe='')}",
            }
        )
    return metadata


def _add_to_participant_list(meeting, email, added_by):
    """Put ``email`` at the end of the meeting's participant list, if it is not on it.

    The list written is the meeting's once the meeting record exists, otherwise
    the Virtual Participant's (``meeting["listed_on"]``), as updateCallParticipants
    writes it. An append, so a change made meanwhile by someone else is kept; on
    condition that the list still has room. Returns True when the address was added.
    """
    listed = {p["email"].casefold() for p in meeting["participants"]}
    if email.casefold() in listed:
        return False
    if len(meeting["participants"]) >= MAX_PARTICIPANTS:
        raise ValidationError(
            f"The meeting's participant list already has {MAX_PARTICIPANTS} people"
        )
    kind, ref_id = meeting["listed_on"]
    entry = {"L": [{"M": {"name": {"S": ""}, "email": {"S": email}}}]}
    names = {"#p": "Participants" if kind == "call" else "participants"}
    values = {":entry": entry, ":empty": {"L": []}, ":max": {"N": str(MAX_PARTICIPANTS)}}
    sets = "#p = list_append(if_not_exists(#p, :empty), :entry)"
    if kind == "call":
        key = {"PK": {"S": f"c#{ref_id}"}, "SK": {"S": f"c#{ref_id}"}}
        table = EVENT_SOURCING_TABLE
        names.update({"#by": "ParticipantsUpdatedBy", "#at": "ParticipantsUpdatedAt", "#pk": "PK"})
        values.update(
            {
                ":by": {"S": added_by},
                ":at": {
                    "S": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
                },
            }
        )
        sets += ", #by = :by, #at = :at"
        exists = "attribute_exists(#pk)"
    else:
        key = {"id": {"S": ref_id}}
        table = VIRTUAL_PARTICIPANT_TABLE
        names["#id"] = "id"
        exists = "attribute_exists(#id)"
    try:
        boto3.client("dynamodb").update_item(
            TableName=table,
            Key=key,
            UpdateExpression=f"SET {sets}",
            ConditionExpression=f"{exists} AND (attribute_not_exists(#p) OR size(#p) < :max)",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise ValidationError(
                "The meeting's participant list is full or the meeting no longer exists"
            ) from exc
        raise
    return True


def _create_participant_account(email, client_metadata=None):
    """Create the account in the Participant group; "created" or "exists".

    The account is created with its invitation suppressed, added to the
    Participant group, and only then sent its invitation (a resend of the
    message the suppressed create would have sent). Until the invitation is
    sent nobody holds its temporary password, and an account in that state
    cannot reset one, so no account outside the Participant group is ever
    usable. A failure after the create removes the account again.
    """
    try:
        cognito.admin_create_user(
            UserPoolId=USER_POOL_ID,
            Username=email,
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
            MessageAction="SUPPRESS",
        )
    except cognito.exceptions.UsernameExistsException:
        return "exists"
    try:
        cognito.admin_add_user_to_group(
            UserPoolId=USER_POOL_ID, Username=email, GroupName=PARTICIPANT_GROUP
        )
        cognito.admin_create_user(
            UserPoolId=USER_POOL_ID,
            Username=email,
            MessageAction="RESEND",
            DesiredDeliveryMediums=["EMAIL"],
            # The invitation names the meeting and links to its consent page.
            **({"ClientMetadata": client_metadata} if client_metadata else {}),
        )
    except ClientError:
        logger.exception("Could not finish a new participant account; removing it")
        try:
            cognito.admin_delete_user(UserPoolId=USER_POOL_ID, Username=email)
        except ClientError:
            logger.exception("Removing the new participant account also failed")
        raise
    return "created"


def _name_new_participant(email, name, created_by, confirmed=False):
    """Give a new Participant account the name its list entry gives it. Best effort.

    The account then goes by that name in every meeting that lists its address,
    not only this one. A name that is not a valid display name is not kept. It
    is confirmed (``confirmed``) only when an Admin creates the account; the
    list entry's name counts in that meeting either way. Returns True when the
    name was kept.
    """
    if not name or not EVENT_SOURCING_TABLE:
        return False
    try:
        names = _clean_names({"displayName": name})
        sub = _attr(cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=email), "sub") or ""
        if names and sub:
            _save_names(email, sub, names, created_by, confirmed=confirmed)
            return True
    except Exception:  # pylint: disable=broad-except
        # The account was created and invited; only its name is missing.
        logger.warning("Could not keep a new participant account's name", exc_info=True)
    return False


def create_participant_accounts(event, args):
    """Participant accounts for the listed people without one (see the rules above)."""
    caller = _get_caller_identity(event)
    payload = args.get("input") or {}
    meeting = _meeting_for_caller(caller, payload)
    meeting_kind, meeting_id = _meeting_ref(payload)
    invitation = _invitation_metadata(PARTICIPANT_ROLE, (meeting_kind, meeting_id), meeting)
    listed = {p["email"].casefold(): p["email"] for p in meeting["participants"]}
    listed_names = {p["email"].casefold(): p["name"] for p in meeting["participants"]}

    requested = payload.get("emails")
    if requested is None:
        wanted = list(listed.values())
    else:
        if not isinstance(requested, list):
            raise ValidationError("emails must be a list of addresses")
        not_listed = [
            e for e in requested if not isinstance(e, str) or e.strip().casefold() not in listed
        ]
        if not_listed:
            raise ValidationError(
                "Accounts can be created only for people on the meeting's participant list"
            )
        wanted = list(dict.fromkeys(listed[e.strip().casefold()] for e in requested))

    now = time.time()
    _reserve_lookups(caller, wanted, now)
    accounts = _accounts_of(wanted)
    limited = not caller["is_admin"]
    results = []
    attempts = 0
    for email in wanted:
        if accounts[email] == UNKNOWN_ACCOUNT:
            results.append(
                {
                    "email": email,
                    "outcome": "failed",
                    "message": "Whether this person has an account could not be checked; try again",
                }
            )
            continue
        if accounts[email] != NO_ACCOUNT:
            results.append({"email": email, "outcome": "exists", "message": None})
            continue
        if not _domain_allowed(email):
            results.append(
                {
                    "email": email,
                    "outcome": "domain_not_allowed",
                    "message": "This deployment creates accounts only for its allowed email domains",
                }
            )
            continue
        if attempts >= PARTICIPANT_ACCOUNTS_PER_REQUEST:
            results.append(
                {
                    "email": email,
                    "outcome": "limit_reached",
                    "message": f"At most {PARTICIPANT_ACCOUNTS_PER_REQUEST} accounts are created "
                    "at a time; run it again for the rest",
                }
            )
            continue
        if limited and not _reserve_daily_slot(caller["username"], now):
            results.append(
                {
                    "email": email,
                    "outcome": "limit_reached",
                    "message": f"You can create at most {PARTICIPANT_ACCOUNTS_PER_DAY} participant "
                    "accounts a day",
                }
            )
            continue
        attempts += 1
        try:
            outcome = _create_participant_account(email, invitation)
        except ClientError as exc:
            logger.warning("Could not create a participant account: %s", exc)
            outcome = "failed"
        if outcome == "created":
            named = _name_new_participant(
                email,
                listed_names.get(email.casefold()),
                caller["username"],
                confirmed=caller["is_admin"],
            )
            # One entry per account, as createUser records one; the name itself
            # is not recorded, and a meeting id holding a URL is a digest.
            _audit(
                event,
                "participant_account.create",
                email,
                {
                    "role": PARTICIPANT_ROLE,
                    "callerRole": caller["role"],
                    "meetingKind": meeting_kind,
                    "meeting": lma_admin_audit.reference(meeting_id),
                    "namesSet": named,
                },
            )
        if outcome != "created" and limited:
            _release_daily_slot(caller["username"], now)
        results.append(
            {
                "email": email,
                "outcome": outcome,
                "message": "The account could not be created" if outcome == "failed" else None,
            }
        )

    created = sum(1 for r in results if r["outcome"] == "created")
    logger.info(
        "%s created %d participant accounts (%d asked for)",
        caller["username"],
        created,
        len(wanted),
    )
    return {
        "results": results,
        "created": created,
        "remainingToday": _remaining_today(caller["username"], now) if limited else None,
    }


# ---------------------------------------------------------------------------
# Finding an account for a participant list
# ---------------------------------------------------------------------------
#
# searchAccounts answers the accounts whose display name, short name or email
# address starts with the text typed, for the participant list editor's
# picker. Its own checks:
#   1. Admin and User only (the directive and the dispatcher); never Participant.
#   2. At least MIN_SEARCH_LENGTH characters, compared ignoring case and
#      spacing; at most MAX_SEARCH_RESULTS accounts, with no way to ask for more.
#   3. Each account is answered with its display name and address, nothing else,
#      and only an enabled account whose address is verified.
#   4. A User searches at most ACCOUNT_SEARCHES_PER_DAY times a UTC day (counted
#      under usr#<username>), as their account lookups are limited.

ACCOUNT_SEARCHES_PER_DAY = int(os.environ.get("ACCOUNT_SEARCHES_PER_DAY", "200"))


def _reserve_search(caller, now):
    """Count one search against a User's day; refuse past the limit. Admins are not counted."""
    if caller["is_admin"]:
        return
    try:
        boto3.client("dynamodb").update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_daily_count_key(caller["username"], now, "account-searches"),
            UpdateExpression="ADD SearchCount :one SET ExpiresAfter = :ttl",
            ConditionExpression="attribute_not_exists(SearchCount) OR SearchCount < :limit",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":limit": {"N": str(ACCOUNT_SEARCHES_PER_DAY)},
                ":ttl": {"N": str(int(now) + DAILY_COUNT_TTL_SECONDS)},
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise ValidationError(
                f"You have searched for accounts {ACCOUNT_SEARCHES_PER_DAY} times today, the most "
                "a day; type the address instead, or try again tomorrow (UTC)"
            ) from exc
        raise


def _account_for_address(email):
    """The user pool's record of the account holding this address, or None."""
    username = _find_account(email)
    if username is None:
        return None
    try:
        return cognito.admin_get_user(UserPoolId=USER_POOL_ID, Username=username)
    except cognito.exceptions.UserNotFoundException:
        return None


def _filter_value(value):
    """A value for a user pool ListUsers filter, with \\ and " escaped."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _pool_matches(text, typed, limit):
    """Accounts the user pool finds by email or name prefix, as its records."""
    words = " ".join(typed.split())
    filters = [("email", text), ("name", words), ("name", words.title()), ("name", text)]
    found = []
    for attribute, value in dict.fromkeys(filters):
        found += cognito.list_users(
            UserPoolId=USER_POOL_ID,
            Filter=f'{attribute} ^= "{_filter_value(value)}"',
            Limit=limit,
        ).get("Users", [])
    return found


def search_accounts(event, args):
    """At most MAX_SEARCH_RESULTS accounts whose names or address start with the text."""
    caller = _get_caller_identity(event)
    module = _names_module()
    typed = args.get("text")
    try:
        text = module.search_text(typed)
    except module.InvalidNames as exc:
        raise ValidationError(str(exc)) from exc
    if not EVENT_SOURCING_TABLE:
        raise ValidationError("Account search is not available on this deployment")
    limit = module.MAX_SEARCH_RESULTS
    now = time.time()
    _reserve_search(caller, now)
    try:
        return _search(module, text, typed, limit)
    except (ClientError, BotoCoreError) as exc:
        # A search that could not be answered does not use up one of the day's,
        # and is answered with fixed text; the error is logged.
        logger.warning("An account search could not be completed", exc_info=True)
        _release_search(caller, now)
        raise ValidationError("The account search could not be completed. Try again.") from exc


def _release_search(caller, now):
    """Give back a search counted for one that failed. Best effort."""
    if caller["is_admin"]:
        return
    try:
        boto3.client("dynamodb").update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_daily_count_key(caller["username"], now, "account-searches"),
            UpdateExpression="ADD SearchCount :minus",
            ExpressionAttributeValues={":minus": {"N": "-1"}},
        )
    except (ClientError, BotoCoreError):
        logger.warning("Could not give back a daily account search", exc_info=True)


def _search(module, text, typed, limit):
    """The accounts a search finds (search_accounts' answer)."""
    client = boto3.client("dynamodb")
    records = {}
    for user in _pool_matches(text, typed, limit):
        email = (_attr(user, "email") or "").strip().casefold()
        if email:
            records.setdefault(email, user)
    for entry in module.search_index(client, EVENT_SOURCING_TABLE, text, limit):
        if entry["email"] not in records:
            record = _account_for_address(entry["email"])
            if record is not None:
                records[entry["email"]] = record
    profiles = _read_names(list(records))
    results = []
    for email, record in records.items():
        verified = str(_attr(record, "email_verified")).lower() == "true"
        if record.get("Enabled") is False or not verified:
            continue
        account = {"sub": _attr(record, "sub"), "name": _attr(record, "name")}
        names = module.account_names(profiles.get(email), account)
        counted = (module.confirmed_account_names(profiles.get(email), account) or {}).get(
            "display_name"
        )
        candidates = [email, module.pool_name(_attr(record, "name"))]
        candidates += [names["display_name"]] + names["short_names"] if names else []
        if any(module.normalize_name(c).startswith(text) for c in candidates):
            shown = (names or {}).get("display_name") or None
            results.append(
                {
                    "name": shown,
                    "email": email,
                    # Whether the name shown counts in a match: the list editor
                    # adds a name to the list only when it does.
                    "nameConfirmed": bool(shown)
                    and module.normalize_name(counted) == module.normalize_name(shown),
                }
            )
    results.sort(key=lambda r: ((r["name"] or r["email"]).casefold(), r["email"]))
    logger.info("Account search answered %d accounts", min(len(results), limit))
    return results[:limit]


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


# Each operation and the roles that may call it, as its field's directive in
# schema.graphql and the user-management capability of appsync/role-matrix.json
# name them. An operation for a narrower purpose and a wider role list (such as a
# meeting owner adding Participants for their own meeting) is a new entry with
# its own checks, never a widening of these.
OPERATIONS = {
    "listUsers": (list_users, (ADMIN_ROLE,)),
    "createUser": (create_user, (ADMIN_ROLE,)),
    "setUserRole": (set_user_role, (ADMIN_ROLE,)),
    "deleteUser": (delete_user, (ADMIN_ROLE,)),
    "setUserAccountNames": (set_user_account_names, (ADMIN_ROLE,)),
    "searchAccounts": (search_accounts, (ADMIN_ROLE, USER_ROLE)),
    "getMeetingParticipantAccounts": (get_meeting_participant_accounts, (ADMIN_ROLE, USER_ROLE)),
    "createParticipantAccounts": (create_participant_accounts, (ADMIN_ROLE, USER_ROLE)),
}


def handler(event, _context):
    """AppSync direct-Lambda resolver entry point."""
    logger.info("User management event: %s", {k: event.get(k) for k in ("info",)})

    field = (event.get("info") or {}).get("fieldName", "")
    entry = OPERATIONS.get(field)
    if entry is None:
        raise ValueError(f"Unknown operation: {field}")
    op, roles = entry

    caller = _get_caller_identity(event)
    try:
        _require_role(caller, roles)
    except ForbiddenError as exc:
        # The client sees an "Unauthorized: ..." message, answered with 403.
        raise UnauthorizedError(f"Unauthorized: {exc}") from exc

    # A ValidationError reaches the caller as itself, answered with 400.
    try:
        return op(event, event.get("arguments") or {})
    except ForbiddenError as exc:
        # An operation's own check (a meeting the caller does not own).
        raise UnauthorizedError(f"Unauthorized: {exc}") from exc
