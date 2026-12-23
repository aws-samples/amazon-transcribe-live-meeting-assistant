# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Meeting notifications, notification preferences, the VNC preview toggle and chat tokens.

Ports of the APPSYNC_JS functions and resolvers:

* ``meetingAccess.js`` -- the access check that opens the notification reads
  and writes and the VNC preview toggle, and answers the chat and VNC preview
  subscriptions (``meeting_access_request`` / ``meeting_access_response``, and
  ``can_access_meeting`` / ``chat_filter`` for lma_realtime);
* ``notificationPublishMeeting.js``, ``notificationPublishRate.js``,
  ``notificationPublishDedup.js``, ``notificationPublishWrite.js`` -- the
  publishMeetingNotification pipeline: check the input and read the meeting,
  count the meeting's notifications this minute, resolve a dedup key to the
  notification it names, write the notification;
* ``listMeetingNotifications.js``, ``myMeetingNotificationState.js``,
  ``notificationMeetingExpiry.js`` -- a meeting's notifications and the
  caller's dismissed and muted lists for it;
* ``myNotificationPreferences.js`` -- the caller's muted categories;
* ``toggleVNCPreview.js`` -- the record of a VNC preview being opened or closed;
* ``addChatToken.js`` -- a chat token, published without a write;
* the pipelines' inline before/after code, which passes the last function's
  result on.

JavaScript semantics kept, as the APPSYNC_JS runtime has them: a value that is
``undefined`` is rendered as null in a returned object and as ``{"NULL": null}``
by ``toMapValues`` (``_present``), a template literal renders a missing value
as ``undefined`` and a null one as ``null`` (``_js``), string lengths are
counted in UTF-16 code units (``_length``), and ``String.split`` drops trailing
empty strings, as Java's does (measured).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from lma_access import published_shared_with, shared_with_entries

from ..appsync import AppSyncError, Context, EarlyReturn, java_split, util
from . import Pipeline, Step, Unit

EVENT_SOURCING = ("dynamodb", "EventSourcingTable")
NONE = ("none", None)

#: A key JavaScript would read as ``undefined``.
_UNDEFINED = object()


def _get(container: Any, key: str) -> Any:
    if isinstance(container, dict) and key in container:
        return container[key]
    return _UNDEFINED


def _js(value: Any) -> str:
    """``value`` as a JavaScript template literal renders it."""
    if value is _UNDEFINED:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _nullish(value: Any) -> bool:
    return value is None or value is _UNDEFINED


def _present(values: dict) -> dict:
    """An object as the APPSYNC_JS runtime renders it: a value that is undefined
    is rendered as null (measured with the evaluate API)."""
    return {k: (None if v is _UNDEFINED else v) for k, v in values.items()}


def _map_values(values: dict) -> dict:
    """``util.dynamodb.toMapValues`` of an object that may hold undefined values,
    which it renders as ``{"NULL": null}``."""
    return util.to_map_values(_present(values))


def _length(text: str) -> int:
    """``text.length`` in JavaScript: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _truthy(value: Any) -> bool:
    if value is _UNDEFINED or value is None or value is False:
        return False
    if value == 0 and not isinstance(value, bool) and isinstance(value, (int, float)):
        return False
    if isinstance(value, str) and value == "":
        return False
    return True


def _groups(identity: Any) -> list:
    groups = _get(identity or {}, "groups")
    return groups if isinstance(groups, list) else []


def _identity(ctx: Context) -> dict:
    return ctx.identity if isinstance(ctx.identity, dict) else {}


def _raise_ctx_error(ctx: Context) -> None:
    if ctx.error:
        util.error(ctx.error.get("message"), ctx.error.get("type"))


# ── meetingAccess.js ────────────────────────────────────────────────────────

CHAT_SUBSCRIPTIONS = ("onSendChatMessage", "onAddChatToken")


def is_backend_role(identity: Any) -> bool:
    arn = _get(identity or {}, "userArn")
    return isinstance(arn, str) and ":assumed-role/" in arn


def is_admin(identity: Any) -> bool:
    return "Admin" in _groups(identity)


def chat_filter(args: dict, username: str) -> dict:
    """The filter of a chat subscription: the caller's own messages, of the
    meeting (and message) the subscription names."""
    found = {"Requester": {"eq": username}}
    if _truthy(_get(args, "CallId")):
        found["CallId"] = {"eq": args["CallId"]}
    if _truthy(_get(args, "MessageId")):
        found["MessageId"] = {"eq": args["MessageId"]}
    return found


def _is_chat_subscription(ctx: Context) -> bool:
    return isinstance(ctx.info, dict) and ctx.info.get("fieldName") in CHAT_SUBSCRIPTIONS


def _set_chat_filter(ctx: Context) -> None:
    username = _get(_identity(ctx), "username")
    if not isinstance(username, str) or username == "":
        util.unauthorized()
    ctx.stash["subscriptionFilter"] = chat_filter(ctx.args or {}, username)


def can_access_meeting(identity: Any, meeting: Any) -> bool:
    """meetingAccess.js's rule once the meeting is read: the owner or a
    SharedWith entry, and a Participant as a SharedWith entry only. (A backend
    role and an Admin are admitted before the meeting is read.)"""
    if is_backend_role(identity) or is_admin(identity):
        return True
    username = _get(identity or {}, "username")
    if (
        not isinstance(meeting, dict)
        or not meeting
        or not isinstance(username, str)
        or not username
    ):
        return False
    entries = shared_with_entries(meeting.get("SharedWith"))
    allowed = meeting.get("Owner") == username or username in entries
    if allowed and "Participant" in _groups(identity) and username not in entries:
        return False
    return allowed


def meeting_access_request(ctx: Context) -> Any:
    identity = _identity(ctx)
    if is_backend_role(identity):
        raise EarlyReturn(None)
    if is_admin(identity):
        if _is_chat_subscription(ctx):
            _set_chat_filter(ctx)
        raise EarlyReturn(None)
    args = ctx.args or {}
    call_id = _get(args, "CallId")
    if not _truthy(call_id):
        call_id = _get(args, "input")
        call_id = _get(call_id, "CallId") if _truthy(call_id) else call_id
    if not _truthy(call_id):
        util.unauthorized()
    key = f"c#{_js(call_id)}"
    return {
        "operation": "GetItem",
        "key": util.to_map_values({"PK": key, "SK": key}),
        "consistentRead": True,
    }


def meeting_access_response(ctx: Context) -> Any:
    _raise_ctx_error(ctx)
    meeting = ctx.result
    username = _get(_identity(ctx), "username")
    allowed = (
        _truthy(meeting)
        and isinstance(username, str)
        and len(username) > 0
        and (
            _get(meeting, "Owner") == username
            or username in shared_with_entries(_get(meeting, "SharedWith"))
        )
    )
    participant = "Participant" in _groups(_identity(ctx))
    if allowed and participant and username not in shared_with_entries(_get(meeting, "SharedWith")):
        util.unauthorized()
    if not allowed:
        util.unauthorized()
    if _is_chat_subscription(ctx):
        _set_chat_filter(ctx)
    return None


MEETING_ACCESS = Step(
    "meetingAccess",
    EVENT_SOURCING,
    meeting_access_request,
    meeting_access_response,
    "meetingAccess.js",
    "meetingAccess.js",
)

# ── notificationPublishMeeting.js ───────────────────────────────────────────

LOWER = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
UPPER = LOWER.upper()
CATEGORY_CHARS = f"{LOWER}{DIGITS}_-"
NAME_CHARS = f"{LOWER}{UPPER}{DIGITS}_.:/-"

MAX_CALL_ID = 256
MAX_CATEGORY = 32
MAX_TYPE = 64
MAX_TITLE = 200
MAX_BODY = 2000
MAX_REFS = 20
MAX_REF = 200
MAX_DEDUP_KEY = 200
MAX_SOURCE = 64
MAX_CREATED_BY = 256
MAX_ACTIONS = 2
MAX_LABEL = 40
MAX_PAYLOAD = 2200
MAX_COPY_TEXT = 2000
MAX_ARG = 200

MUTATION_ACTIONS = {"set_checklist_item_status": ["itemId", "status"]}
MUTATION_ACTION_VALUES = {
    "set_checklist_item_status": {
        "status": ["open", "covered", "partial", "deferred", "not_applicable"],
        "itemId": {"chars": f"{LOWER}{UPPER}{DIGITS}._:-", "max": 64},
    }
}
TRANSCRIPT_BOUND_CATEGORIES = ("guidance",)

#: What JavaScript's String.prototype.trim removes besides str.strip's whitespace.
_JS_TRIM = " \t\n\r\x0b\x0c\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def _bad(message: str) -> None:
    util.error(message, "BadRequest")


def _only_chars(value: str, allowed: str) -> bool:
    return all(character in allowed for character in value)


def _is_blank(value: Any) -> bool:
    return _nullish(value) or (isinstance(value, str) and value.strip(_JS_TRIM) == "")


def _check_text(value: Any, field: str, maximum: int, required: bool) -> None:
    if _is_blank(value):
        if required:
            _bad(f"{field} is required")
        return
    if not isinstance(value, str):
        _bad(f"{field} must be a string")
    if _length(value) > maximum:
        _bad(f"{field} is longer than {maximum} characters")


def _check_name(value: Any, field: str, maximum: int, allowed: str) -> None:
    _check_text(value, field, maximum, True)
    if not _only_chars(value, allowed):
        _bad(f"{field} may hold only the characters {allowed}")


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _check_copy(payload: dict) -> None:
    if ",".join(payload.keys()) != "text":
        _bad("A COPY action payload holds text only")
    _check_text(_get(payload, "text"), "COPY action text", MAX_COPY_TEXT, True)


def _check_mutation(payload: dict) -> None:
    name = _get(payload, "action")
    if not isinstance(name, str) or name not in MUTATION_ACTIONS:
        _bad(f"A MUTATION action must name one of: {', '.join(MUTATION_ACTIONS) or 'none yet'}")
    if not all(key in ("action", "args") for key in payload):
        _bad("A MUTATION action payload holds action and args only")
    args = _get(payload, "args")
    args = {} if args is _UNDEFINED else args
    if not _is_object(args):
        _bad("A MUTATION action args must be an object")
    allowed = MUTATION_ACTIONS[name]
    for key in args:
        if key not in allowed:
            _bad(f"Action {name} does not take {key}")
    fixed = MUTATION_ACTION_VALUES.get(name) or {}
    for key in allowed:
        value = _get(args, key)
        _check_text(value, f"Action {name} {key}", MAX_ARG, True)
        rule = fixed.get(key)
        if isinstance(rule, list) and value not in rule:
            _bad(f"Action {name} {key} must be one of: {', '.join(rule)}")
        if (
            rule
            and not isinstance(rule, list)
            and (_length(value) > rule["max"] or not _only_chars(value, rule["chars"]))
        ):
            _bad(f"Action {name} {key} is not a valid value")


def _parse_json(text: str) -> Any:
    import json  # noqa: PLC0415

    try:
        return json.loads(text)
    except ValueError as error:
        raise AppSyncError(f"JSON.parse: {error}") from None


def _check_action(action: Any) -> None:
    _check_text(_get(action, "Label"), "Action Label", MAX_LABEL, True)
    _check_text(_get(action, "Payload"), "Action Payload", MAX_PAYLOAD, True)
    payload = _parse_json(action["Payload"])
    if not _is_object(payload):
        _bad("An action payload must be a JSON object")
    if _get(action, "Kind") == "COPY":
        _check_copy(payload)
    else:
        _check_mutation(payload)


def _check_input(data: dict) -> None:
    _check_text(_get(data, "CallId"), "CallId", MAX_CALL_ID, True)
    _check_name(_get(data, "Category"), "Category", MAX_CATEGORY, CATEGORY_CHARS)
    if data["Category"][:1] not in LOWER:
        _bad("Category must start with a lower-case letter")
    _check_name(_get(data, "Type"), "Type", MAX_TYPE, NAME_CHARS)
    _check_text(_get(data, "Title"), "Title", MAX_TITLE, False)
    _check_text(_get(data, "Body"), "Body", MAX_BODY, False)
    _check_text(_get(data, "Source"), "Source", MAX_SOURCE, True)
    _check_text(_get(data, "CreatedBy"), "CreatedBy", MAX_CREATED_BY, False)
    if not _is_blank(_get(data, "DedupKey")):
        _check_name(data["DedupKey"], "DedupKey", MAX_DEDUP_KEY, NAME_CHARS)
    refs = _get(data, "Refs")
    refs = refs if _truthy(refs) else []
    if len(refs) > MAX_REFS:
        _bad(f"At most {MAX_REFS} Refs")
    for ref in refs:
        _check_text(ref, "Each of Refs", MAX_REF, True)
    actions = _get(data, "Actions")
    actions = actions if _truthy(actions) else []
    if len(actions) > MAX_ACTIONS:
        _bad(f"At most {MAX_ACTIONS} Actions")
    for action in actions:
        _check_action(action)


def publish_meeting_request(ctx: Context) -> dict:
    data = ctx.args["input"]
    _check_input(data)
    key = f"c#{_js(_get(data, 'CallId'))}"
    return {
        "operation": "GetItem",
        "key": util.to_map_values({"PK": key, "SK": key}),
        "consistentRead": True,
    }


def _or_null(value: Any) -> Any:
    return None if value is _UNDEFINED else value


def publish_meeting_response(ctx: Context) -> Any:
    _raise_ctx_error(ctx)
    meeting = ctx.result
    data = ctx.args["input"]
    call_id = _js(_get(data, "CallId"))
    if not _truthy(meeting):
        util.error(f"Meeting {call_id} was not found", "NotFound")
    category = _get(data, "Category")
    transcript_bound = category in TRANSCRIPT_BOUND_CATEGORIES
    if transcript_bound and _truthy(_get(meeting, "TranscriptDeletedAt")):
        util.error(
            f"Meeting {call_id} has had its transcript deleted, so {_js(category)} is not kept for it",
            "TranscriptDeleted",
        )
    ctx.stash["notificationTranscriptBound"] = transcript_bound
    now = util.epoch_millis_to_iso(util.now_epoch_millis())
    notification_id = util.auto_id()
    ctx.stash["notificationMeeting"] = {
        "Owner": _or_null(_get(meeting, "Owner")),
        "SharedWith": _or_null(_get(meeting, "SharedWith")),
        "ExpiresAfter": _or_null(_get(meeting, "ExpiresAfter")),
    }
    asked = _get(data, "ExpiresAfter")
    meeting_expiry = ctx.stash["notificationMeeting"]["ExpiresAfter"]
    if not _nullish(asked) and meeting_expiry is not None:
        expires_after = min(asked, meeting_expiry)
    elif not _nullish(asked):
        expires_after = asked
    else:
        expires_after = meeting_expiry
    ctx.stash["notificationExpiresAfter"] = expires_after
    ctx.stash["notificationNow"] = now
    ctx.stash["notificationId"] = notification_id
    ctx.stash["notificationSK"] = f"n#{now}#{notification_id}"
    return None


# ── notificationPublishRate.js ──────────────────────────────────────────────

RATE_PER_MINUTE = 120
COUNTER_TTL_SECONDS = 3600


def publish_rate_request(ctx: Context) -> dict:
    now = util.now_epoch_seconds()
    minute = math.floor(now / 60)
    call_id = _js(_get(ctx.args["input"], "CallId"))
    return {
        "operation": "UpdateItem",
        "key": util.to_map_values({"PK": f"nt#{call_id}", "SK": f"r#{minute}"}),
        "update": {
            "expression": "SET #ttl = if_not_exists(#ttl, :ttl) ADD #count :one",
            "expressionNames": {"#ttl": "ExpiresAfter", "#count": "Count"},
            "expressionValues": util.to_map_values({":ttl": now + COUNTER_TTL_SECONDS, ":one": 1}),
        },
        "condition": {
            "expression": "attribute_not_exists(#count) OR #count < :limit",
            "expressionNames": {"#count": "Count"},
            "expressionValues": util.to_map_values({":limit": RATE_PER_MINUTE}),
        },
    }


def publish_rate_response(ctx: Context) -> Any:
    if ctx.error:
        if ctx.error.get("type") == "DynamoDB:ConditionalCheckFailedException":
            util.error(
                f"Meeting {_js(_get(ctx.args['input'], 'CallId'))} has had {RATE_PER_MINUTE} "
                "notifications this minute; try again in a minute",
                "RateLimited",
            )
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    return None


# ── notificationPublishDedup.js ─────────────────────────────────────────────


def publish_dedup_request(ctx: Context) -> dict:
    data = ctx.args["input"]
    dedup = _get(data, "DedupKey")
    if _nullish(dedup) or dedup == "":
        raise EarlyReturn(None)
    expires_after = _get(ctx.stash, "notificationExpiresAfter")
    values = {
        ":id": _get(ctx.stash, "notificationId"),
        ":sk": _get(ctx.stash, "notificationSK"),
        ":category": _get(data, "Category"),
    }
    expression = (
        "SET #id = if_not_exists(#id, :id), #sk = if_not_exists(#sk, :sk), #category = :category"
    )
    names = {
        "#id": "NotificationId",
        "#sk": "NotificationSK",
        "#category": "Category",
        "#ttl": "ExpiresAfter",
    }
    if not _nullish(expires_after):
        if _truthy(_get(ctx.stash, "notificationTranscriptBound")):
            expression = f"{expression}, #ttl = if_not_exists(#ttl, :ttl)"
        else:
            expression = f"{expression}, #ttl = :ttl"
        values[":ttl"] = expires_after
    else:
        expression = f"{expression} REMOVE #ttl"
    return {
        "operation": "UpdateItem",
        "key": util.to_map_values(
            {
                "PK": f"nt#{_js(_get(data, 'CallId'))}",
                "SK": f"d#{_js(_get(data, 'Category'))}#{_js(dedup)}",
            }
        ),
        "update": {
            "expression": expression,
            "expressionNames": names,
            "expressionValues": _map_values(values),
        },
    }


def publish_dedup_response(ctx: Context) -> Any:
    _raise_ctx_error(ctx)
    ctx.stash["notificationId"] = _or_null(_get(ctx.result, "NotificationId"))
    ctx.stash["notificationSK"] = _or_null(_get(ctx.result, "NotificationSK"))
    return None


# ── notificationPublishWrite.js ─────────────────────────────────────────────

REQUIRED_FIELDS = ("Category", "Type", "Severity", "Source")
OPTIONAL_FIELDS = ("Title", "Body", "Refs", "DedupKey", "Actions", "CreatedBy", "ExpiresAt")


def _is_absent(value: Any) -> bool:
    return _nullish(value) or value == "" or (isinstance(value, list) and len(value) == 0)


def publish_write_request(ctx: Context) -> dict:
    data = ctx.args["input"]
    now = _get(ctx.stash, "notificationNow")
    names = {
        "#callId": "CallId",
        "#id": "NotificationId",
        "#createdAt": "CreatedAt",
        "#updatedAt": "UpdatedAt",
        "#revision": "Revision",
    }
    values = {
        ":callId": _get(data, "CallId"),
        ":id": _get(ctx.stash, "notificationId"),
        ":now": now,
        ":one": 1,
    }
    sets = [
        "#callId = :callId",
        "#id = :id",
        "#createdAt = if_not_exists(#createdAt, :now)",
        "#updatedAt = :now",
    ]
    removes = []
    for field in REQUIRED_FIELDS:
        names[f"#{field}"] = field
        values[f":{field}"] = _get(data, field)
        sets.append(f"#{field} = :{field}")
    for field in OPTIONAL_FIELDS:
        names[f"#{field}"] = field
        value = _get(data, field)
        if _is_absent(value):
            removes.append(f"#{field}")
        else:
            values[f":{field}"] = value
            sets.append(f"#{field} = :{field}")
    names["#ttl"] = "ExpiresAfter"
    expires_after = _get(ctx.stash, "notificationExpiresAfter")
    if _nullish(expires_after):
        removes.append("#ttl")
    else:
        values[":ttl"] = expires_after
        sets.append(
            "#ttl = if_not_exists(#ttl, :ttl)"
            if _truthy(_get(ctx.stash, "notificationTranscriptBound"))
            else "#ttl = :ttl"
        )
    expression = f"SET {', '.join(sets)} ADD #revision :one"
    if removes:
        expression = f"{expression} REMOVE {', '.join(removes)}"
    return {
        "operation": "UpdateItem",
        "key": _map_values(
            {"PK": f"nt#{_js(_get(data, 'CallId'))}", "SK": _get(ctx.stash, "notificationSK")}
        ),
        "update": {
            "expression": expression,
            "expressionNames": names,
            "expressionValues": _map_values(values),
        },
    }


NOTIFICATION_FIELDS = (
    "CallId",
    "NotificationId",
    "Category",
    "Type",
    "Severity",
    "Title",
    "Body",
    "Refs",
    "DedupKey",
    "Actions",
    "Source",
    "CreatedBy",
    "CreatedAt",
    "UpdatedAt",
    "Revision",
    "ExpiresAt",
)


def _notification(row: Any) -> dict:
    return _present({name: _get(row, name) for name in NOTIFICATION_FIELDS})


def publish_write_response(ctx: Context) -> dict:
    _raise_ctx_error(ctx)
    row = ctx.result
    meeting = ctx.stash["notificationMeeting"]
    shared = _get(meeting, "SharedWith")
    shared = None if shared is _UNDEFINED else shared
    published = published_shared_with(shared) if shared_with_entries(shared) else None
    return _present(
        {
            **_notification(row),
            "Created": _get(row, "Revision") == 1,
            "Owner": _get(meeting, "Owner"),
            "SharedWith": published,
        }
    )


# ── listMeetingNotifications.js ─────────────────────────────────────────────

DEFAULT_LIMIT = 100
MAX_LIMIT = 500


def _parse_iso8601_millis(text: Any) -> int:
    if not isinstance(text, str):
        raise AppSyncError(f"Invalid ISO8601 date: {_js(text)}")
    candidate = text.strip()
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        raise AppSyncError(f"Invalid ISO8601 date: {text}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(round(moment.timestamp() * 1000))


def _stored_form(time_text: Any) -> str:
    return util.epoch_millis_to_iso(_parse_iso8601_millis(time_text))


def list_notifications_request(ctx: Context) -> dict:
    args = ctx.args or {}
    limit = _get(args, "Limit")
    limit = DEFAULT_LIMIT if _nullish(limit) else limit
    limit = max(1, min(limit, MAX_LIMIT))
    query: dict = {
        "operation": "Query",
        "query": {
            "expression": "PK = :pk AND begins_with(SK, :prefix)",
            "expressionValues": util.to_map_values(
                {":pk": f"nt#{_js(_get(args, 'CallId'))}", ":prefix": "n#"}
            ),
        },
        "scanIndexForward": _get(args, "NewestFirst") is not True,
        "limit": limit,
    }
    if _truthy(_get(args, "NextToken")):
        query["nextToken"] = args["NextToken"]
    filters, names, values = [], {}, {}
    if _truthy(_get(args, "Category")):
        filters.append("#category = :category")
        names["#category"] = "Category"
        values[":category"] = args["Category"]
    if _truthy(_get(args, "Since")):
        filters.append("#updatedAt >= :since")
        names["#updatedAt"] = "UpdatedAt"
        values[":since"] = _stored_form(args["Since"])
    if filters:
        query["filter"] = {
            "expression": " AND ".join(filters),
            "expressionNames": names,
            "expressionValues": util.to_map_values(values),
        }
    return query


def list_notifications_response(ctx: Context) -> dict:
    _raise_ctx_error(ctx)
    items = _get(ctx.result, "items")
    items = items if _truthy(items) else []
    return _present(
        {"Items": [_notification(row) for row in items], "NextToken": _get(ctx.result, "nextToken")}
    )


# ── myMeetingNotificationState.js ───────────────────────────────────────────

MAX_DISMISSED = 1000
MAX_MUTED = 50
MAX_PER_CHANGE = 50
MAX_ID = 64


def _username(ctx: Context) -> str:
    name = _get(_identity(ctx), "username") if ctx.identity else None
    if not isinstance(name, str) or len(name) == 0:
        util.unauthorized()
    return name


def _state_key(ctx: Context, call_id: Any) -> dict:
    return util.to_map_values({"PK": f"nt#{_js(call_id)}", "SK": f"u#{_username(ctx)}"})


def _given(items: Any) -> bool:
    return isinstance(items, list) and len(items) > 0


def _check_state_list(items: Any, field: str, maximum: int, allowed: str | None) -> None:
    if not _given(items):
        return
    if len(items) > MAX_PER_CHANGE:
        util.error(f"At most {MAX_PER_CHANGE} entries in {field}", "BadRequest")
    for entry in items:
        if not isinstance(entry, str) or len(entry) == 0 or _length(entry) > maximum:
            util.error(f"Each entry of {field} is 1 to {maximum} characters", "BadRequest")
        if allowed and not _only_chars(entry, allowed):
            util.error(f"{field} names categories, which hold only {allowed}", "BadRequest")


def _state_update_request(ctx: Context) -> dict:
    data = ctx.args["input"]
    dismiss, restore = _get(data, "Dismiss"), _get(data, "Restore")
    mute, unmute = _get(data, "Mute"), _get(data, "Unmute")
    _check_state_list(dismiss, "Dismiss", MAX_ID, None)
    _check_state_list(restore, "Restore", MAX_ID, None)
    _check_state_list(mute, "Mute", MAX_CATEGORY, CATEGORY_CHARS)
    _check_state_list(unmute, "Unmute", MAX_CATEGORY, CATEGORY_CHARS)
    if _given(dismiss) and _given(restore):
        util.error("Give Dismiss or Restore, not both", "BadRequest")
    if _given(mute) and _given(unmute):
        util.error("Give Mute or Unmute, not both", "BadRequest")
    names = {"#callId": "CallId", "#updatedAt": "UpdatedAt"}
    values = {
        ":callId": util.to_dynamodb(_or_null(_get(data, "CallId"))),
        ":now": util.to_dynamodb(util.now_iso8601()),
    }
    sets = ["#callId = :callId", "#updatedAt = :now"]
    adds, deletes = [], []
    expires_after = _get(ctx.stash, "meetingExpiresAfter")
    if not _nullish(expires_after):
        names["#ttl"] = "ExpiresAfter"
        values[":ttl"] = util.to_dynamodb(expires_after)
        sets.append("#ttl = :ttl")
    caps, cap_names, cap_values = [], {}, {}
    if _given(dismiss):
        names["#dismissed"] = "Dismissed"
        values[":dismiss"] = util.to_string_set(dismiss)
        adds.append("#dismissed :dismiss")
        caps.append("(attribute_not_exists(#dismissed) OR size(#dismissed) < :maxDismissed)")
        cap_names["#dismissed"] = "Dismissed"
        cap_values[":maxDismissed"] = util.to_dynamodb(MAX_DISMISSED - len(dismiss) + 1)
    if _given(restore):
        names["#dismissed"] = "Dismissed"
        values[":restore"] = util.to_string_set(restore)
        deletes.append("#dismissed :restore")
    if _given(mute):
        names["#muted"] = "MutedCategories"
        values[":mute"] = util.to_string_set(mute)
        adds.append("#muted :mute")
        caps.append("(attribute_not_exists(#muted) OR size(#muted) < :maxMuted)")
        cap_names["#muted"] = "MutedCategories"
        cap_values[":maxMuted"] = util.to_dynamodb(MAX_MUTED - len(mute) + 1)
    if _given(unmute):
        names["#muted"] = "MutedCategories"
        values[":unmute"] = util.to_string_set(unmute)
        deletes.append("#muted :unmute")
    if not adds and not deletes:
        util.error("Give at least one of Dismiss, Restore, Mute or Unmute", "BadRequest")
    expression = f"SET {', '.join(sets)}"
    if adds:
        expression = f"{expression} ADD {', '.join(adds)}"
    if deletes:
        expression = f"{expression} DELETE {', '.join(deletes)}"
    request = {
        "operation": "UpdateItem",
        "key": _state_key(ctx, _get(data, "CallId")),
        "update": {"expression": expression, "expressionNames": names, "expressionValues": values},
    }
    if caps:
        request["condition"] = {
            "expression": " AND ".join(caps),
            "expressionNames": cap_names,
            "expressionValues": cap_values,
        }
    return request


def state_request(ctx: Context) -> dict:
    if (ctx.info or {}).get("fieldName") == "updateMyMeetingNotificationState":
        return _state_update_request(ctx)
    return {
        "operation": "GetItem",
        "key": _state_key(ctx, _get(ctx.args, "CallId")),
        "consistentRead": True,
    }


def state_response(ctx: Context) -> dict:
    if ctx.error:
        if ctx.error.get("type") == "DynamoDB:ConditionalCheckFailedException":
            util.error(
                f"At most {MAX_DISMISSED} dismissed notifications and {MAX_MUTED} muted "
                "categories are kept per meeting",
                "LimitExceeded",
            )
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    row = ctx.result if _truthy(ctx.result) else {}
    data = _get(ctx.args, "input")
    call_id = _get(data, "CallId") if _truthy(data) else _get(ctx.args, "CallId")
    dismissed = _get(row, "Dismissed")
    muted = _get(row, "MutedCategories")
    return _present(
        {
            "CallId": call_id,
            "Dismissed": dismissed if _truthy(dismissed) else [],
            "MutedCategories": muted if _truthy(muted) else [],
        }
    )


# ── notificationMeetingExpiry.js ────────────────────────────────────────────


def meeting_expiry_request(ctx: Context) -> dict:
    key = f"c#{_js(_get(ctx.args['input'], 'CallId'))}"
    return {
        "operation": "GetItem",
        "key": util.to_map_values({"PK": key, "SK": key}),
        "projection": {"expression": "#ttl", "expressionNames": {"#ttl": "ExpiresAfter"}},
    }


def meeting_expiry_response(ctx: Context) -> Any:
    _raise_ctx_error(ctx)
    if not _truthy(ctx.result):
        util.error(f"Meeting {_js(_get(ctx.args['input'], 'CallId'))} was not found", "NotFound")
    ctx.stash["meetingExpiresAfter"] = _or_null(_get(ctx.result, "ExpiresAfter"))
    return None


# ── myNotificationPreferences.js ────────────────────────────────────────────


def _preferences_key(ctx: Context) -> dict:
    name = _get(_identity(ctx), "username") if ctx.identity else None
    if not isinstance(name, str) or len(name) == 0:
        util.unauthorized()
    return util.to_map_values({"PK": f"usr#{name}", "SK": "notification-prefs"})


def _check_preferences_list(items: Any, field: str) -> None:
    if not _given(items):
        return
    if len(items) > MAX_PER_CHANGE:
        util.error(f"At most {MAX_PER_CHANGE} entries in {field}", "BadRequest")
    for entry in items:
        if (
            not isinstance(entry, str)
            or len(entry) == 0
            or _length(entry) > MAX_CATEGORY
            or not _only_chars(entry, CATEGORY_CHARS)
        ):
            util.error(f"Each entry of {field} is a category name", "BadRequest")


def preferences_request(ctx: Context) -> dict:
    if (ctx.info or {}).get("fieldName") != "updateMyNotificationPreferences":
        return {"operation": "GetItem", "key": _preferences_key(ctx), "consistentRead": True}
    data = ctx.args["input"]
    mute, unmute = _get(data, "Mute"), _get(data, "Unmute")
    _check_preferences_list(mute, "Mute")
    _check_preferences_list(unmute, "Unmute")
    if _given(mute) == _given(unmute):
        util.error("Give Mute or Unmute", "BadRequest")
    names = {"#muted": "MutedCategories", "#updatedAt": "UpdatedAt"}
    values = {":now": util.to_dynamodb(util.now_iso8601())}
    expression = "SET #updatedAt = :now"
    request: dict = {"operation": "UpdateItem", "key": _preferences_key(ctx)}
    if _given(mute):
        values[":mute"] = util.to_string_set(mute)
        expression = f"{expression} ADD #muted :mute"
        request["condition"] = {
            "expression": "attribute_not_exists(#muted) OR size(#muted) < :max",
            "expressionNames": {"#muted": "MutedCategories"},
            "expressionValues": {":max": util.to_dynamodb(MAX_MUTED - len(mute) + 1)},
        }
    else:
        values[":unmute"] = util.to_string_set(unmute)
        expression = f"{expression} DELETE #muted :unmute"
    request["update"] = {
        "expression": expression,
        "expressionNames": names,
        "expressionValues": values,
    }
    return request


def preferences_response(ctx: Context) -> dict:
    if ctx.error:
        if ctx.error.get("type") == "DynamoDB:ConditionalCheckFailedException":
            util.error(f"At most {MAX_MUTED} categories can be muted", "LimitExceeded")
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    row = ctx.result if _truthy(ctx.result) else {}
    muted = _get(row, "MutedCategories")
    return {"MutedCategories": muted if _truthy(muted) else []}


# ── toggleVNCPreview.js ─────────────────────────────────────────────────────


def toggle_vnc_request(ctx: Context) -> dict:
    data = ctx.arguments["input"]
    call_id = _get(data, "CallId")
    show = _get(data, "Show")
    identity = _identity(ctx)
    user_email: Any = "unknown"
    claims = _get(identity, "claims")
    if _truthy(claims) and _truthy(_get(claims, "email")):
        user_email = claims["email"]
    elif _truthy(_get(identity, "userArn")):
        name = _get(identity, "username")
        if _truthy(name):
            user_email = name
        else:
            parts = java_split(identity["userArn"], "/")
            last = parts[-1] if parts else ""
            user_email = last if last else "lambda"
    return {
        "operation": "PutItem",
        "key": util.to_map_values(
            {"PK": f"vnc#{_js(call_id)}", "SK": f"control#{util.now_iso8601()}"}
        ),
        "attributeValues": _map_values(
            {
                "CallId": call_id,
                "Action": "open" if _truthy(show) else "close",
                "Timestamp": util.now_iso8601(),
                "Success": True,
                "RequestedBy": user_email,
                "TTL": util.now_epoch_seconds() + 86400,
            }
        ),
    }


def toggle_vnc_response(ctx: Context) -> Any:
    _raise_ctx_error(ctx)
    return ctx.result


# ── addChatToken.js ─────────────────────────────────────────────────────────


def add_chat_token_request(ctx: Context) -> dict:
    return {}


def add_chat_token_response(ctx: Context) -> dict:
    data = ctx.arguments["input"]
    thinking = _get(data, "ThinkingStep")
    requester = _get(data, "Requester")
    return _present(
        {
            "CallId": _get(data, "CallId"),
            "MessageId": _get(data, "MessageId"),
            "Token": _get(data, "Token"),
            "IsComplete": _get(data, "IsComplete"),
            "Sequence": _get(data, "Sequence"),
            "Timestamp": util.now_iso8601(),
            "ThinkingStep": thinking if _truthy(thinking) else None,
            "Requester": requester if _truthy(requester) else None,
        }
    )


# ── the pipelines' inline code ──────────────────────────────────────────────


def _pipeline_before(ctx: Context) -> dict:
    return {}


def _pipeline_after(ctx: Context) -> Any:
    return (ctx.prev or {}).get("result")


def _pipeline(resource: str, *steps: Step) -> Pipeline:
    return Pipeline(
        steps=steps,
        before=_pipeline_before,
        after=_pipeline_after,
        before_key=f"{resource}.Code",
        after_key=f"{resource}.Code",
    )


def _js_step(name: str, file: str, request, response, data_source=EVENT_SOURCING) -> Step:
    return Step(name, data_source, request, response, file, file)


PUBLISH_MEETING = _js_step(
    "notificationPublishMeeting",
    "notificationPublishMeeting.js",
    publish_meeting_request,
    publish_meeting_response,
)
PUBLISH_RATE = _js_step(
    "notificationPublishRate",
    "notificationPublishRate.js",
    publish_rate_request,
    publish_rate_response,
)
PUBLISH_DEDUP = _js_step(
    "notificationPublishDedup",
    "notificationPublishDedup.js",
    publish_dedup_request,
    publish_dedup_response,
)
PUBLISH_WRITE = _js_step(
    "notificationPublishWrite",
    "notificationPublishWrite.js",
    publish_write_request,
    publish_write_response,
)
LIST_NOTIFICATIONS = _js_step(
    "listMeetingNotifications",
    "listMeetingNotifications.js",
    list_notifications_request,
    list_notifications_response,
)
STATE = _js_step(
    "myMeetingNotificationState", "myMeetingNotificationState.js", state_request, state_response
)
MEETING_EXPIRY = _js_step(
    "notificationMeetingExpiry",
    "notificationMeetingExpiry.js",
    meeting_expiry_request,
    meeting_expiry_response,
)
PREFERENCES = _js_step(
    "myNotificationPreferences",
    "myNotificationPreferences.js",
    preferences_request,
    preferences_response,
)
TOGGLE_VNC = _js_step(
    "toggleVNCPreview", "toggleVNCPreview.js", toggle_vnc_request, toggle_vnc_response
)
ADD_CHAT_TOKEN = _js_step(
    "addChatToken", "addChatToken.js", add_chat_token_request, add_chat_token_response, NONE
)

RESOLVERS = {
    "publishMeetingNotification": _pipeline(
        "PublishMeetingNotificationAppSyncResolver",
        PUBLISH_MEETING,
        PUBLISH_RATE,
        PUBLISH_DEDUP,
        PUBLISH_WRITE,
    ),
    "listMeetingNotifications": _pipeline(
        "ListMeetingNotificationsAppSyncResolver", MEETING_ACCESS, LIST_NOTIFICATIONS
    ),
    "getMyMeetingNotificationState": _pipeline(
        "GetMyMeetingNotificationStateAppSyncResolver", MEETING_ACCESS, STATE
    ),
    "updateMyMeetingNotificationState": _pipeline(
        "UpdateMyMeetingNotificationStateAppSyncResolver", MEETING_ACCESS, MEETING_EXPIRY, STATE
    ),
    "getMyNotificationPreferences": Unit(PREFERENCES),
    "updateMyNotificationPreferences": Unit(PREFERENCES),
    "toggleVNCPreview": _pipeline("ToggleVNCPreviewResolver", MEETING_ACCESS, TOGGLE_VNC),
    "addChatToken": Unit(ADD_CHAT_TOKEN),
}

#: The subscriptions meetingAccess.js answers (served by lma_realtime, not routed).
SUBSCRIPTION_ACCESS = {
    "onSendChatMessage": MEETING_ACCESS,
    "onAddChatToken": MEETING_ACCESS,
    "onVNCPreviewToggle": MEETING_ACCESS,
}
