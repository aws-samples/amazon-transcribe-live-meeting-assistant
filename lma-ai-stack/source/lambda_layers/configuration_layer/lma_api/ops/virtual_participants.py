# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Virtual Participant table's resolvers.

Ports, template by template, of the resolvers on VirtualParticipantTable:
updateVirtualParticipant, acknowledgeVPFailure, listVirtualParticipants,
getVirtualParticipant and shareVirtualParticipant (unit resolvers), and the
createVirtualParticipant, unshareVirtualParticipant and
updateScheduledVirtualParticipant pipelines, whose first functions call the
meeting preparation resolver Lambda (validateMeetingPreparation,
checkVirtualParticipantVideoRecording).

The templates are VTL, so the helpers below give Velocity's readings where a
Python reading would differ: a reference is true unless it is null or false
(``_truthy``), ``==`` treats two nulls as equal and compares values of
different types by their text (``_eq``), a string's ``length()`` counts UTF-16
code units (``_jlen``), and a null reference inside a string renders as its own
text (``interpolate``).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from lma_access import canonical_recipient, shared_with_entries

from ..appsync import AppSyncError, Context, EarlyReturn, interpolate, util
from . import Pipeline, Step, Unit

VP_TABLE = ("dynamodb", "VirtualParticipantTable")
PREPARATION_LAMBDA = ("lambda", "MeetingPreparationResolverFunction")
CONDITIONAL_CHECK_FAILED = "DynamoDB:ConditionalCheckFailedException"

# ── Velocity readings ───────────────────────────────────────────────────────


def _truthy(value: Any) -> bool:
    """Velocity's #if: true unless null or false."""
    return value is not None and value is not False


def _java_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _eq(left: Any, right: Any) -> bool:
    """Velocity's ``==``."""
    if left is None or right is None:
        return left is None and right is None
    if _is_number(left) and _is_number(right):
        return left == right
    if type(left) is type(right):
        return left == right
    return _java_text(left) == _java_text(right)


def _jlen(text: str) -> int:
    """Java's String.length(): UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _blank(value: Any) -> bool:
    """``$util.isNullOrBlank``: null or a blank string. (For a value that is not a
    string AppSync answers null, which ``!`` reads as not blank.)"""
    return util.is_null_or_blank(value)


def _input(ctx: Context) -> dict:
    found = ctx.args.get("input")
    return found if isinstance(found, dict) else {}


def _identity(ctx: Context) -> dict:
    return ctx.identity if isinstance(ctx.identity, dict) else {}


def _is_assumed_role(identity: dict) -> bool:
    arn = identity.get("userArn")
    return _truthy(arn) and isinstance(arn, str) and ":assumed-role/" in arn


def _groups_have_admin(identity: dict) -> bool:
    """``$ctx.identity.groups.contains("Admin")`` (null when there are no groups)."""
    groups = identity.get("groups")
    return isinstance(groups, list) and "Admin" in groups


_LAYOUT = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})


def _email_char(char: str) -> bool:
    return char not in "@[]," and unicodedata.category(char) not in _LAYOUT


def _is_email(text: str) -> bool:
    """``[^@\\[\\],\\p{Z}\\p{Cc}\\p{Cf}]+@X+\\.X+`` matched against the whole text."""
    local, at, domain = text.partition("@")
    if not at or not local or not domain:
        return False
    if not all(_email_char(c) for c in local) or not all(_email_char(c) for c in domain):
        return False
    return any(domain[i] == "." for i in range(1, len(domain) - 1))


def _canonical(value: Any) -> str:
    return canonical_recipient(util.default_if_null(value, ""))


def _epoch_millis_to_iso8601(millis: int) -> str:
    """``$util.time.epochMilliSecondsToISO8601``: no fraction for whole seconds."""
    millis = int(millis)
    moment = datetime.fromtimestamp(millis // 1000, tz=timezone.utc)
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if millis % 1000:
        text += f".{millis % 1000:03d}"
    return text + "Z"


def _join(values: list, separator: str = ",") -> str:
    return separator.join(values)


# ── shared blocks ───────────────────────────────────────────────────────────


def _owner_condition(ctx: Context, conditions: list, names: dict, values: dict) -> bool:
    """The "Virtual Participant owner condition" block. Returns vpCallerRestricted."""
    identity = _identity(ctx)
    restricted = True
    if _is_assumed_role(identity):
        restricted = False
    elif _truthy(identity.get("groups")) and _groups_have_admin(identity):
        restricted = False
    if restricted:
        names["#conditionOwner"] = "Owner"
        values[":conditionCaller"] = util.to_dynamodb(
            util.default_if_null(identity.get("username"), "")
        )
        conditions.append("#conditionOwner = :conditionCaller")
    ctx.stash["vpCallerRestricted"] = restricted
    return restricted


def _condition(conditions: list, names: dict, values: dict) -> dict:
    block: dict = {"expression": " AND ".join(conditions), "expressionNames": names}
    if values:
        block["expressionValues"] = values
    return block


def _user(ctx: Context) -> str:
    return interpolate(_identity(ctx).get("username"), "$ctx.identity.username")


def _input_id(ctx: Context) -> str:
    return interpolate(_input(ctx).get("id"), "$ctx.args.input.id")


def _raise_data_source_error(ctx: Context) -> None:
    util.error(ctx.error.get("message"), ctx.error.get("type"))


def _meeting_recipients(value: Any) -> str:
    """meetingSharedWith checked and joined, as createVirtualParticipant and
    updateScheduledVirtualParticipant store it."""
    recipients: list = []
    for recipient in util.default_if_null(value, []):
        text = _canonical(recipient)
        if text:
            if not _is_email(text):
                util.error(f"meetingSharedWith: {text} is not an email address", "BadRequest")
            if text not in recipients:
                recipients.append(text)
    if len(recipients) > 50:
        util.error("meetingSharedWith names more than 50 email addresses", "BadRequest")
    return _join(recipients)


PLAYBOOK = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
CONSENT_MODES = ("off", "notify", "opt_in")
CONSENT_RULES = ("each_participant", "owner_attests")


def _check_playbook(playbook: str) -> None:
    if not util.matches(PLAYBOOK.pattern, playbook) or _jlen(playbook) > 80:
        util.error("playbook must be a skill id, or none", "BadRequest")


# ── updateVirtualParticipant ────────────────────────────────────────────────

TERMINAL_STATUSES = ("COMPLETED", "FAILED", "ENDED", "CANCELLED")
VIDEO_OFF_REASONS = ("configuration", "deployment")


def update_vp_request(ctx: Context) -> dict:
    data = _input(ctx)
    identity = _identity(ctx)
    updated_at = util.now_iso8601()
    names: dict = {}
    values: dict = {}
    sets: dict = {}
    removes: list = []

    def set_field(name: str, key: str | None = None) -> None:
        key = key or name
        sets[f"#{name}"] = f":{name}"
        names[f"#{name}"] = name
        values[f":{name}"] = util.to_dynamodb(data.get(key))

    def remove_field(name: str) -> None:
        names[f"#{name}"] = name
        removes.append(f"#{name}")

    if not _blank(data.get("status")):
        set_field("status")
    sets["#updatedAt"] = ":updatedAt"
    names["#updatedAt"] = "updatedAt"
    values[":updatedAt"] = util.to_dynamodb(updated_at)

    viewer_writer = _is_assumed_role(identity)
    if not viewer_writer and not _blank(data.get("CallId")):
        util.error(
            "A Virtual Participant's CallId is set by the Virtual Participant", "Unauthorized"
        )
    if not _blank(data.get("CallId")):
        set_field("CallId")
    if not viewer_writer and (
        not _blank(data.get("vncEndpoint"))
        or data.get("vncPort") is not None
        or data.get("vncReady") is not None
    ):
        util.error(
            "vncEndpoint, vncPort and vncReady are set by the Virtual Participant", "Unauthorized"
        )
    if not _blank(data.get("vncEndpoint")):
        set_field("vncEndpoint")
    if data.get("vncPort") is not None:
        set_field("vncPort")
    if data.get("vncReady") is not None:
        set_field("vncReady")

    clear_manual = _eq(util.default_if_null(data.get("clearManualAction"), False), True)
    if clear_manual:
        for name in (
            "manualActionType",
            "manualActionMessage",
            "manualActionTimeoutSeconds",
            "manualActionStartTime",
            "statusBeforeManualAction",
        ):
            remove_field(name)
    else:
        if not _blank(data.get("statusBeforeManualAction")):
            set_field("statusBeforeManualAction")
        if not _blank(data.get("manualActionType")):
            set_field("manualActionType")
        if not _blank(data.get("manualActionMessage")):
            set_field("manualActionMessage")
        if data.get("manualActionTimeoutSeconds") is not None:
            set_field("manualActionTimeoutSeconds")
        if not _blank(data.get("manualActionStartTime")):
            set_field("manualActionStartTime")

    if _eq(util.default_if_null(data.get("clearErrorMessage"), False), True):
        remove_field("errorMessage")
    elif not _blank(data.get("errorMessage")):
        set_field("errorMessage")
    if not _blank(data.get("endTrigger")):
        set_field("endTrigger")
    if not _blank(data.get("joinMethod")):
        set_field("joinMethod")
    if _eq(util.default_if_null(data.get("clearVideoRecordingOffReason"), False), True):
        remove_field("videoRecordingOffReason")
    elif not _blank(data.get("videoRecordingOffReason")):
        if data.get("videoRecordingOffReason") not in VIDEO_OFF_REASONS:
            util.error("videoRecordingOffReason must be configuration or deployment", "BadRequest")
        set_field("videoRecordingOffReason")

    expression = "SET" + ",".join(f" {k} = {v}" for k, v in sets.items())
    if removes:
        expression += " REMOVE" + ",".join(f" {name}" for name in removes)

    conditions: list = []
    condition_names: dict = {}
    condition_values: dict = {}
    if clear_manual:
        condition_names["#conditionStatus"] = "status"
        condition_values[":promptingStatus"] = util.to_dynamodb("MANUAL_ACTION_REQUIRED")
        if not _blank(data.get("status")):
            conditions.append("#conditionStatus = :promptingStatus")
        else:
            conditions.append(
                "(attribute_not_exists(#conditionStatus) OR #conditionStatus <> :promptingStatus)"
            )
    if not _blank(data.get("status")) and data.get("status") not in TERMINAL_STATUSES:
        condition_names["#conditionEndReason"] = "endReason"
        conditions.append("attribute_not_exists(#conditionEndReason)")
    _owner_condition(ctx, conditions, condition_names, condition_values)

    request: dict = {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"id": util.to_dynamodb(data.get("id"))},
        "update": {"expression": expression, "expressionNames": names, "expressionValues": values},
    }
    if conditions:
        request["condition"] = _condition(conditions, condition_names, condition_values)
    return request


def update_vp_response(ctx: Context) -> Any:
    if ctx.error:
        _raise_data_source_error(ctx)
    result = ctx.result
    if _truthy(result) and isinstance(result, dict):
        entries = shared_with_entries(util.default_if_null(result.get("SharedWith"), ""))
        if entries:
            result["SharedWith"] = "[" + ", ".join(entries) + "]"
        result.pop("meetingPassword", None)
    return result


# ── acknowledgeVPFailure ────────────────────────────────────────────────────


def acknowledge_request(ctx: Context) -> dict:
    conditions = ["attribute_exists(#conditionId)"]
    names = {"#conditionId": "id"}
    values: dict = {}
    _owner_condition(ctx, conditions, names, values)
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"id": util.to_dynamodb(ctx.args.get("virtualParticipantId"))},
        "update": {
            "expression": "SET #uack = :uack, #updatedAt = :updatedAt",
            "expressionNames": {"#uack": "userAcknowledgedFailure", "#updatedAt": "updatedAt"},
            "expressionValues": {
                ":uack": util.to_dynamodb(True),
                ":updatedAt": util.to_dynamodb(util.now_iso8601()),
            },
        },
        "condition": _condition(conditions, names, values),
    }


def acknowledge_response(ctx: Context) -> Any:
    if ctx.error:
        if _eq(ctx.error.get("type"), CONDITIONAL_CHECK_FAILED):
            vp = interpolate(ctx.args.get("virtualParticipantId"), "$ctx.args.virtualParticipantId")
            if _truthy(ctx.stash.get("vpCallerRestricted")):
                util.error(
                    f"User {_user(ctx)} is not authorized to change Virtual Participant {vp}",
                    "AuthorizationError",
                )
            util.error(f"Virtual Participant {vp} was not found", "NotFound")
        _raise_data_source_error(ctx)
    return True


# ── listVirtualParticipants / getVirtualParticipant ─────────────────────────


def list_vp_request(ctx: Context) -> dict:
    return {"version": "2018-05-29", "operation": "Scan"}


def list_vp_response(ctx: Context) -> Any:
    if ctx.error:
        _raise_data_source_error(ctx)
    result = ctx.result if isinstance(ctx.result, dict) else {}
    items = result.get("items")
    for item in util.default_if_null(items, []):
        if isinstance(item, dict):
            item.pop("meetingPassword", None)
    identity = _identity(ctx)
    if not _groups_have_admin(identity):
        username = identity.get("username")
        mine = []
        for item in items or []:
            entries = shared_with_entries(util.default_if_null(item.get("SharedWith"), ""))
            if _eq(item.get("Owner"), username) or username in entries:
                mine.append(item)
        return mine
    return items


def get_vp_request(ctx: Context) -> dict:
    return {
        "version": "2018-05-29",
        "operation": "GetItem",
        "key": {"id": util.to_dynamodb(ctx.args.get("id"))},
        "consistentRead": True,
    }


def get_vp_response(ctx: Context) -> Any:
    if ctx.error:
        _raise_data_source_error(ctx)
    result = ctx.result
    row = result if isinstance(result, dict) else {}
    entries = shared_with_entries(util.default_if_null(row.get("SharedWith"), ""))
    if _truthy(result) and isinstance(result, dict):
        result["hasMeetingPassword"] = not _blank(result.get("meetingPassword"))
        result.pop("meetingPassword", None)
        if result.get("useStoredZoomAccount") is None and not _blank(result.get("userZoomSub")):
            result["useStoredZoomAccount"] = True
    identity = _identity(ctx)
    username = identity.get("username")
    if _truthy(identity.get("userArn")):
        return result
    if (
        _truthy(username)
        and not _groups_have_admin(identity)
        and not _eq(row.get("Owner"), username)
        and username not in entries
    ):
        util.error(f"User {_user(ctx)} is not authorized", "AuthorizationError")
    return result


# ── shareVirtualParticipant ─────────────────────────────────────────────────


def share_vp_request(ctx: Context) -> dict:
    data = _input(ctx)
    conditions = ["attribute_exists(#conditionId)"]
    names = {"#conditionId": "id"}
    values: dict = {}
    _owner_condition(ctx, conditions, names, values)
    written: list = []
    for recipient in util.default_if_null(data.get("SharedWith"), []):
        text = _canonical(recipient)
        if "[" in text or "]" in text or "," in text:
            util.error("A SharedWith entry cannot contain '[', ']' or ','", "BadRequest")
        if text and not _is_email(text):
            util.error("A SharedWith entry must be an email address", "BadRequest")
        if text and text not in written:
            written.append(text)
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"id": util.to_dynamodb(data.get("id"))},
        "update": {
            "expression": "SET #SharedWith = :val",
            "expressionNames": {"#SharedWith": "SharedWith"},
            "expressionValues": {":val": util.to_dynamodb(_join(written))},
        },
        "condition": _condition(conditions, names, values),
    }


def share_vp_response(ctx: Context) -> Any:
    if ctx.error:
        if _eq(ctx.error.get("type"), CONDITIONAL_CHECK_FAILED):
            if _truthy(ctx.stash.get("vpCallerRestricted")):
                util.error(
                    f"User {_user(ctx)} is not authorized to change Virtual Participant "
                    f"{_input_id(ctx)}",
                    "AuthorizationError",
                )
            util.error(f"Virtual Participant {_input_id(ctx)} was not found", "NotFound")
        _raise_data_source_error(ctx)
    row = ctx.result if isinstance(ctx.result, dict) else {}
    return {"id": row.get("id"), "Owner": row.get("Owner"), "SharedWith": row.get("SharedWith")}


# ── the pipelines' Lambda functions ─────────────────────────────────────────

PREPARATION_INPUTS = (
    "labels",
    "audience",
    "meetingContext",
    "checklist",
    "summaryProfile",
    "participants",
)


def validate_preparation_request(ctx: Context) -> dict:
    data = _input(ctx)
    present = [name for name in PREPARATION_INPUTS if name in data]
    if not present:
        raise EarlyReturn({"present": []})
    return {
        "version": "2018-05-29",
        "operation": "Invoke",
        "payload": {
            "info": {"fieldName": "validateMeetingPreparation"},
            "arguments": {
                "present": present,
                "input": {name: data.get(name) for name in PREPARATION_INPUTS},
            },
        },
    }


def validate_preparation_response(ctx: Context) -> Any:
    if ctx.error:
        util.error(ctx.error.get("message"), "BadRequest")
    ctx.stash["preparation"] = ctx.result
    return ctx.result


def check_video_recording_request(ctx: Context) -> dict:
    if _eq(util.default_if_null(_input(ctx).get("enableVideoRecording"), True), False):
        raise EarlyReturn({})
    return {
        "version": "2018-05-29",
        "operation": "Invoke",
        "payload": {"info": {"fieldName": "virtualParticipantVideoRecording"}, "arguments": {}},
    }


def check_video_recording_response(ctx: Context) -> dict:
    if not ctx.error and ctx.result is not None:
        ctx.stash["recordVpMeetingVideo"] = ctx.result
    return {}


# ── createVirtualParticipant ────────────────────────────────────────────────


def _retention_seconds(ctx: Context) -> int:
    days = ctx.env.get("MeetingRecordExpirationInDays", "90")
    number = float(days) if "." in str(days) else int(days)
    return int(number * 86400)


def create_vp_request(ctx: Context) -> dict:
    data = _input(ctx)
    identity = _identity(ctx)
    vp_id = util.auto_id()
    now = util.now_iso8601()
    is_iam = _truthy(identity.get("userArn"))

    owner = identity.get("username")
    if is_iam and not _blank(data.get("owner")):
        owner = data.get("owner")

    row: dict = {
        "id": vp_id,
        "meetingName": data.get("meetingName"),
        "meetingPlatform": data.get("meetingPlatform"),
        "meetingId": data.get("meetingId"),
        "status": data.get("status"),
    }
    if is_iam and _eq(data.get("status"), "INITIALIZING") and _blank(data.get("meetingTime")):
        row["launchRequestedAt"] = now
    row.update(
        {"owner": owner, "Owner": owner, "SharedWith": "", "createdAt": now, "updatedAt": now}
    )

    if not _blank(data.get("meetingPassword")):
        row["meetingPassword"] = data.get("meetingPassword")
    meeting_time = data.get("meetingTime")
    if _truthy(meeting_time):
        row["meetingTime"] = meeting_time
        row["scheduledFor"] = _epoch_millis_to_iso8601(meeting_time * 1000)
    if not _blank(data.get("isScheduled")):
        row["isScheduled"] = data.get("isScheduled")

    if is_iam:
        row_user_sub = data.get("userSub")
        row_zoom_sub = data.get("userZoomSub")
    else:
        row_user_sub = identity.get("sub")
        row_zoom_sub = identity.get("sub")
    if not _blank(data.get("userSub")) and not _blank(row_user_sub):
        row["userSub"] = row_user_sub
    if not _blank(data.get("userZoomSub")) and not _blank(row_zoom_sub):
        row["userZoomSub"] = row_zoom_sub

    if data.get("enableVideoRecording") is not None:
        row["enableVideoRecording"] = data.get("enableVideoRecording")
    if _eq(ctx.stash.get("recordVpMeetingVideo"), False) and not _eq(
        util.default_if_null(data.get("enableVideoRecording"), True), False
    ):
        row["videoRecordingOffReason"] = "configuration"
    if data.get("guidanceEnabled") is not None:
        row["guidanceEnabled"] = data.get("guidanceEnabled")
    if not _blank(data.get("playbook")):
        _check_playbook(data["playbook"])
        row["playbook"] = data["playbook"]
    if not _blank(data.get("agenda")):
        if _jlen(data["agenda"]) > 10000:
            util.error("The agenda is longer than 10000 characters", "BadRequest")
        row["agenda"] = data["agenda"]
        row["agendaSource"] = "mcp" if is_iam else "scheduled"

    preparation = util.default_if_null(ctx.stash.get("preparation"), {})
    for name in util.default_if_null(preparation.get("present"), []):
        if preparation.get(name) is not None:
            row[name] = preparation.get(name)
        else:
            row.pop(name, None)

    if data.get("meetingSharedWith") is not None:
        value = _meeting_recipients(data.get("meetingSharedWith"))
        if value:
            row["meetingSharedWith"] = value

    if not _blank(data.get("consentMode")):
        if data["consentMode"] not in CONSENT_MODES:
            util.error("consentMode must be off, notify or opt_in", "BadRequest")
        row["consentMode"] = data["consentMode"]
    if not _blank(data.get("consentRule")):
        if data["consentRule"] not in CONSENT_RULES:
            util.error("consentRule must be each_participant or owner_attests", "BadRequest")
        if not _eq(data.get("consentMode"), "opt_in"):
            util.error("consentRule is only used with consentMode opt_in", "BadRequest")
        row["consentRule"] = data["consentRule"]
    if not _blank(data.get("scheduledTimeZone")):
        if _jlen(data["scheduledTimeZone"]) > 64:
            util.error("scheduledTimeZone is longer than 64 characters", "BadRequest")
        row["scheduledTimeZone"] = data["scheduledTimeZone"]
    if data.get("useStoredZoomAccount") is not None:
        row["useStoredZoomAccount"] = data.get("useStoredZoomAccount")

    expires_from = util.now_epoch_seconds()
    if _truthy(meeting_time) and meeting_time > expires_from:
        expires_from = meeting_time
    row["ExpiresAfter"] = expires_from + _retention_seconds(ctx)

    return {
        "version": "2018-05-29",
        "operation": "PutItem",
        "key": {"id": util.to_dynamodb(vp_id)},
        "attributeValues": util.to_map_values(row),
    }


def create_vp_response(ctx: Context) -> Any:
    if ctx.error:
        _raise_data_source_error(ctx)
    if _truthy(ctx.result) and isinstance(ctx.result, dict):
        ctx.result.pop("meetingPassword", None)
    return ctx.result


# ── unshareVirtualParticipant ───────────────────────────────────────────────


def read_by_input_id_request(ctx: Context) -> dict:
    return {
        "version": "2018-05-29",
        "operation": "GetItem",
        "key": {"id": util.to_dynamodb(_input(ctx).get("id"))},
        "consistentRead": True,
    }


def read_sharing_response(ctx: Context) -> dict:
    if ctx.error:
        _raise_data_source_error(ctx)
    if _truthy(ctx.result):
        row = ctx.result if isinstance(ctx.result, dict) else {}
        ctx.stash["vpFound"] = True
        ctx.stash["vpOwnerAsRead"] = util.default_if_null(row.get("Owner"), "")
        if row.get("SharedWith") is not None:
            ctx.stash["sharedWithAsRead"] = row.get("SharedWith")
    else:
        ctx.stash["vpFound"] = False
    return {}


def unshare_vp_request(ctx: Context) -> dict:
    data = _input(ctx)
    conditions = ["attribute_exists(#conditionId)"]
    names = {"#conditionId": "id"}
    values: dict = {}
    _owner_condition(ctx, conditions, names, values)
    as_read = ctx.stash.get("sharedWithAsRead")
    entries = shared_with_entries(util.default_if_null(as_read, ""))
    removed = [
        text for text in map(_canonical, util.default_if_null(data.get("SharedWith"), [])) if text
    ]
    kept: list = []
    for entry in entries:
        if entry not in removed and entry not in kept:
            kept.append(entry)
    names["#conditionSharedWith"] = "SharedWith"
    if as_read is None:
        conditions.append("attribute_not_exists(#conditionSharedWith)")
    else:
        values[":conditionSharedWithAsRead"] = util.to_dynamodb(as_read)
        if isinstance(as_read, list) and as_read:
            values[":conditionSharedWithAsReadSet"] = util.to_string_set(as_read)
            conditions.append(
                "(#conditionSharedWith = :conditionSharedWithAsRead OR "
                "#conditionSharedWith = :conditionSharedWithAsReadSet)"
            )
        else:
            conditions.append("#conditionSharedWith = :conditionSharedWithAsRead")
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"id": util.to_dynamodb(data.get("id"))},
        "update": {
            "expression": "SET #SharedWith = :val",
            "expressionNames": {"#SharedWith": "SharedWith"},
            "expressionValues": {":val": util.to_dynamodb(_join(kept))},
        },
        "condition": _condition(conditions, names, values),
    }


def unshare_vp_response(ctx: Context) -> Any:
    if ctx.error:
        if _eq(ctx.error.get("type"), CONDITIONAL_CHECK_FAILED):
            if _truthy(ctx.stash.get("vpCallerRestricted")) and not _eq(
                ctx.stash.get("vpOwnerAsRead"), _identity(ctx).get("username")
            ):
                util.error(
                    f"User {_user(ctx)} is not authorized to change Virtual Participant "
                    f"{_input_id(ctx)}",
                    "AuthorizationError",
                )
            if not _truthy(ctx.stash.get("vpFound")):
                util.error(f"Virtual Participant {_input_id(ctx)} was not found", "NotFound")
            util.error(
                f"The sharing of Virtual Participant {_input_id(ctx)} changed while it was "
                "being updated; try again",
                "ConflictError",
            )
        _raise_data_source_error(ctx)
    data = _input(ctx)
    return {"id": data.get("id"), "SharedWith": data.get("SharedWith")}


# ── updateScheduledVirtualParticipant ───────────────────────────────────────

EDIT_CUTOFF_SECONDS = 300
PLATFORMS = ("ZOOM", "CHIME", "TEAMS", "WEBEX", "GOOGLE_MEET")


def read_scheduled_response(ctx: Context) -> dict:
    if ctx.error:
        _raise_data_source_error(ctx)
    if _truthy(ctx.result):
        ctx.stash["vpFound"] = True
        ctx.stash["vpAsRead"] = ctx.result
    else:
        ctx.stash["vpFound"] = False
    return {}


def _lt(left: Any, right: Any) -> bool:
    """Velocity's ``<`` on numbers (a comparison it cannot make is false)."""
    return _is_number(left) and _is_number(right) and left < right


def update_scheduled_request(ctx: Context) -> dict:
    data = _input(ctx)
    identity = _identity(ctx)
    now = util.now_epoch_seconds()
    cutoff = now + EDIT_CUTOFF_SECONDS
    row = util.default_if_null(ctx.stash.get("vpAsRead"), {})

    conditions = ["attribute_exists(#conditionId)"]
    names = {"#conditionId": "id"}
    values: dict = {}
    restricted = _owner_condition(ctx, conditions, names, values)

    vp = _input_id(ctx)
    if restricted and not _eq(
        util.default_if_null(row.get("Owner"), ""),
        util.default_if_null(identity.get("username"), ""),
    ):
        util.error(
            f"User {_user(ctx)} is not authorized to change Virtual Participant {vp}",
            "AuthorizationError",
        )
    if not _truthy(ctx.stash.get("vpFound")):
        util.error(f"Virtual Participant {vp} was not found", "NotFound")
    if not _eq(row.get("status"), "SCHEDULED") or not _eq(row.get("isScheduled"), True):
        util.error(
            f"Virtual Participant {vp} is not waiting for a scheduled launch, so its launch "
            "settings can no longer be changed",
            "ConflictError",
        )
    if row.get("meetingTime") is None or _lt(row.get("meetingTime"), cutoff):
        util.error(
            f"Virtual Participant {vp} starts in less than 5 minutes, so its launch settings "
            "can no longer be changed",
            "ConflictError",
        )

    names["#conditionStatus"] = "status"
    values[":conditionScheduled"] = util.to_dynamodb("SCHEDULED")
    conditions.append("#conditionStatus = :conditionScheduled")
    names["#conditionIsScheduled"] = "isScheduled"
    values[":conditionTrue"] = util.to_dynamodb(True)
    conditions.append("#conditionIsScheduled = :conditionTrue")
    names["#conditionMeetingTime"] = "meetingTime"
    values[":conditionMeetingTimeAsRead"] = util.to_dynamodb(row.get("meetingTime"))
    conditions.append("#conditionMeetingTime = :conditionMeetingTimeAsRead")
    condition = _condition(conditions, names, values)

    set_values: dict = {}
    remove_names: list = []
    for field in ("meetingName", "meetingId"):
        if field in data:
            if _blank(data.get(field)):
                util.error(f"{field} cannot be empty", "BadRequest")
            set_values[field] = data.get(field)
    if not _blank(data.get("meetingPlatform")):
        if data["meetingPlatform"] not in PLATFORMS:
            util.error(
                "meetingPlatform must be ZOOM, CHIME, TEAMS, WEBEX or GOOGLE_MEET", "BadRequest"
            )
        set_values["meetingPlatform"] = data["meetingPlatform"]
    if _eq(util.default_if_null(data.get("clearMeetingPassword"), False), True):
        remove_names.append("meetingPassword")
    elif not _blank(data.get("meetingPassword")):
        set_values["meetingPassword"] = data["meetingPassword"]
    if data.get("meetingTime") is not None:
        if _lt(data["meetingTime"], cutoff):
            util.error("The meeting time must be at least 5 minutes from now", "BadRequest")
        set_values["meetingTime"] = data["meetingTime"]
        set_values["scheduledFor"] = _epoch_millis_to_iso8601(data["meetingTime"] * 1000)
    if not _blank(data.get("scheduledTimeZone")):
        if _jlen(data["scheduledTimeZone"]) > 64:
            util.error("scheduledTimeZone is longer than 64 characters", "BadRequest")
        set_values["scheduledTimeZone"] = data["scheduledTimeZone"]
    if "agenda" in data:
        if _blank(data.get("agenda")):
            remove_names += ["agenda", "agendaSource"]
        else:
            if _jlen(data["agenda"]) > 10000:
                util.error("The agenda is longer than 10000 characters", "BadRequest")
            set_values["agenda"] = data["agenda"]
            set_values["agendaSource"] = "mcp" if _truthy(identity.get("userArn")) else "scheduled"

    preparation = util.default_if_null(ctx.stash.get("preparation"), {})
    for name in util.default_if_null(preparation.get("present"), []):
        if preparation.get(name) is None:
            remove_names.append(name)
        else:
            set_values[name] = preparation.get(name)

    if "meetingSharedWith" in data:
        value = _meeting_recipients(data.get("meetingSharedWith"))
        if value:
            set_values["meetingSharedWith"] = value
        else:
            remove_names.append("meetingSharedWith")
    if "guidanceEnabled" in data:
        if data.get("guidanceEnabled") is None:
            remove_names.append("guidanceEnabled")
        else:
            set_values["guidanceEnabled"] = data["guidanceEnabled"]
    if "playbook" in data:
        if _blank(data.get("playbook")):
            remove_names.append("playbook")
        else:
            _check_playbook(data["playbook"])
            set_values["playbook"] = data["playbook"]
    if "consentMode" in data:
        if _blank(data.get("consentMode")):
            if not _blank(data.get("consentRule")):
                util.error("consentRule is only used with consentMode opt_in", "BadRequest")
            remove_names += ["consentMode", "consentRule"]
        else:
            if data["consentMode"] not in CONSENT_MODES:
                util.error("consentMode must be off, notify or opt_in", "BadRequest")
            set_values["consentMode"] = data["consentMode"]
            if _blank(data.get("consentRule")):
                remove_names.append("consentRule")
            else:
                if data["consentRule"] not in CONSENT_RULES:
                    util.error(
                        "consentRule must be each_participant or owner_attests", "BadRequest"
                    )
                if not _eq(data.get("consentMode"), "opt_in"):
                    util.error("consentRule is only used with consentMode opt_in", "BadRequest")
                set_values["consentRule"] = data["consentRule"]
    elif not _blank(data.get("consentRule")):
        util.error("consentRule is only sent together with consentMode", "BadRequest")

    if data.get("enableVideoRecording") is not None:
        set_values["enableVideoRecording"] = data["enableVideoRecording"]
    if data.get("useStoredZoomAccount") is not None:
        set_values["useStoredZoomAccount"] = data["useStoredZoomAccount"]
        if _eq(data["useStoredZoomAccount"], True):
            if _blank(row.get("userSub")):
                util.error(
                    "This Virtual Participant was scheduled without a user identity, so it "
                    "cannot join with a stored Zoom account",
                    "BadRequest",
                )
            set_values["userZoomSub"] = row.get("userSub")
        else:
            remove_names.append("userZoomSub")
    set_values["updatedAt"] = util.now_iso8601()

    exp_names: dict = {}
    exp_values: dict = {}
    set_parts: list = []
    for key, value in set_values.items():
        exp_names[f"#{key}"] = key
        exp_values[f":{key}"] = util.to_dynamodb(value)
        set_parts.append(f"#{key} = :{key}")
    remove_parts: list = []
    for name in remove_names:
        if name not in set_values:
            exp_names[f"#{name}"] = name
            remove_parts.append(f"#{name}")
    expression = "SET" + ",".join(f" {part}" for part in set_parts)
    if remove_parts:
        expression += " REMOVE" + ",".join(f" {part}" for part in remove_parts)
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"id": util.to_dynamodb(data.get("id"))},
        "update": {
            "expression": expression,
            "expressionNames": exp_names,
            "expressionValues": exp_values,
        },
        "condition": condition,
    }


def update_scheduled_response(ctx: Context) -> Any:
    if ctx.error:
        if _eq(ctx.error.get("type"), CONDITIONAL_CHECK_FAILED):
            as_read = ctx.stash.get("vpAsRead")
            owner = as_read.get("Owner") if isinstance(as_read, dict) else None
            if _truthy(ctx.stash.get("vpCallerRestricted")) and not _eq(
                util.default_if_null(owner, ""), _identity(ctx).get("username")
            ):
                util.error(
                    f"User {_user(ctx)} is not authorized to change Virtual Participant "
                    f"{_input_id(ctx)}",
                    "AuthorizationError",
                )
            if not _truthy(ctx.stash.get("vpFound")):
                util.error(f"Virtual Participant {_input_id(ctx)} was not found", "NotFound")
            util.error(
                f"Virtual Participant {_input_id(ctx)} changed while it was being edited, and "
                "may have started; reload it to see its current state",
                "ConflictError",
            )
        _raise_data_source_error(ctx)
    result = ctx.result
    if isinstance(result, dict):
        has_password = not _blank(result.get("meetingPassword"))
        result.pop("meetingPassword", None)
        result["hasMeetingPassword"] = has_password
    return result


# ── the resolvers ───────────────────────────────────────────────────────────


def _before(ctx: Context) -> dict:
    return {}


def _after(ctx: Context) -> Any:
    return ctx.result


VALIDATE_PREPARATION = Step(
    "ValidateMeetingPreparationAppSyncFunction",
    PREPARATION_LAMBDA,
    validate_preparation_request,
    validate_preparation_response,
    "validateMeetingPreparation.request.vtl",
    "validateMeetingPreparation.response.vtl",
)


def _pipeline(resource: str, *steps: Step) -> Pipeline:
    return Pipeline(
        steps,
        _before,
        _after,
        f"{resource}.RequestMappingTemplate",
        f"{resource}.ResponseMappingTemplate",
    )


def _unit(resource: str, request, response, response_key: str | None = None) -> Unit:
    return Unit(
        Step(
            resource,
            VP_TABLE,
            request,
            response,
            f"{resource}.RequestMappingTemplate",
            response_key or f"{resource}.ResponseMappingTemplate",
        )
    )


RESOLVERS = {
    "updateVirtualParticipant": _unit(
        "UpdateVirtualParticipantResolver",
        update_vp_request,
        update_vp_response,
        "updateVirtualParticipant.response.vtl",
    ),
    "acknowledgeVPFailure": _unit(
        "AcknowledgeVPFailureResolver", acknowledge_request, acknowledge_response
    ),
    "listVirtualParticipants": _unit(
        "ListVirtualParticipantsResolver",
        list_vp_request,
        list_vp_response,
        "listVirtualParticipants.response.vtl",
    ),
    "getVirtualParticipant": _unit(
        "GetVirtualParticipantResolver",
        get_vp_request,
        get_vp_response,
        "getVirtualParticipant.response.vtl",
    ),
    "shareVirtualParticipant": _unit(
        "ShareVirtualParticipantResolver", share_vp_request, share_vp_response
    ),
    "createVirtualParticipant": _pipeline(
        "CreateVirtualParticipantResolver",
        VALIDATE_PREPARATION,
        Step(
            "CheckVirtualParticipantVideoRecordingAppSyncFunction",
            PREPARATION_LAMBDA,
            check_video_recording_request,
            check_video_recording_response,
            "checkVirtualParticipantVideoRecording.request.vtl",
            "checkVirtualParticipantVideoRecording.response.vtl",
        ),
        Step(
            "CreateVirtualParticipantAppSyncFunction",
            VP_TABLE,
            create_vp_request,
            create_vp_response,
            "CreateVirtualParticipantAppSyncFunction.RequestMappingTemplate",
            "CreateVirtualParticipantAppSyncFunction.ResponseMappingTemplate",
        ),
    ),
    "unshareVirtualParticipant": _pipeline(
        "UnshareVirtualParticipantResolver",
        Step(
            "ReadVirtualParticipantSharingAppSyncFunction",
            VP_TABLE,
            read_by_input_id_request,
            read_sharing_response,
            "ReadVirtualParticipantSharingAppSyncFunction.RequestMappingTemplate",
            "ReadVirtualParticipantSharingAppSyncFunction.ResponseMappingTemplate",
        ),
        Step(
            "UnshareVirtualParticipantAppSyncFunction",
            VP_TABLE,
            unshare_vp_request,
            unshare_vp_response,
            "unshareVirtualParticipant.request.vtl",
            "UnshareVirtualParticipantAppSyncFunction.ResponseMappingTemplate",
        ),
    ),
    "updateScheduledVirtualParticipant": _pipeline(
        "UpdateScheduledVirtualParticipantResolver",
        VALIDATE_PREPARATION,
        Step(
            "ReadScheduledVirtualParticipantAppSyncFunction",
            VP_TABLE,
            read_by_input_id_request,
            read_scheduled_response,
            "ReadScheduledVirtualParticipantAppSyncFunction.RequestMappingTemplate",
            "ReadScheduledVirtualParticipantAppSyncFunction.ResponseMappingTemplate",
        ),
        Step(
            "UpdateScheduledVirtualParticipantAppSyncFunction",
            VP_TABLE,
            update_scheduled_request,
            update_scheduled_response,
            "updateScheduledVirtualParticipant.request.vtl",
            "UpdateScheduledVirtualParticipantAppSyncFunction.ResponseMappingTemplate",
        ),
    ),
}

__all__ = ["RESOLVERS", "AppSyncError"]
