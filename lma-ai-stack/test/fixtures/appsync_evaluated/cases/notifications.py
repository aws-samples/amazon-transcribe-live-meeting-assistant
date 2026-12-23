# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Meeting notifications, notification preferences, the VNC preview toggle and chat tokens.

meetingAccess.js for every caller against every stored SharedWith shape, for
the pipelines and the three subscriptions it answers; the publish pipeline's
input checks, meeting read, rate limit, dedup and write; the notification
list, the caller's state and preferences, the VNC preview record, the chat
token, and the pipelines' inline code.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, LISTED, OWNER, SHAPES, case, info  # noqa: E402

CASES = []

MEETING_ACCESS = "meetingAccess.js"

ACCESS_OPERATIONS = {
    "listMeetingNotifications": ("Query", {"CallId": "c1"}),
    "updateMyMeetingNotificationState": (
        "Mutation",
        {"input": {"CallId": "c1", "Dismiss": ["n1"]}},
    ),
    "toggleVNCPreview": ("Mutation", {"input": {"CallId": "c1", "Show": True}}),
    "onSendChatMessage": ("Subscription", {"CallId": "c1"}),
    "onAddChatToken": ("Subscription", {"CallId": "c1", "MessageId": "m1"}),
    "onVNCPreviewToggle": ("Subscription", {"CallId": "c1"}),
}

# ── meetingAccess.js request ────────────────────────────────────────────────
for field, (parent, arguments) in ACCESS_OPERATIONS.items():
    for caller in ("owner", "admin", "backend", "participant", "iam-user", "no-groups"):
        CASES.append(
            case(
                f"meetingAccess-request-{field}-{caller}",
                MEETING_ACCESS,
                "request",
                {"arguments": arguments, "identity": CALLERS[caller], "info": info(field, parent)},
            )
        )
for name, arguments in {
    "no-call-id": {},
    "empty-call-id": {"CallId": ""},
    "input-without-call-id": {"input": {"Show": True}},
    "null-input": {"input": None},
}.items():
    for field in ("onSendChatMessage", "toggleVNCPreview"):
        parent = ACCESS_OPERATIONS[field][0]
        for caller in ("owner", "admin"):
            CASES.append(
                case(
                    f"meetingAccess-request-{name}-{field}-{caller}",
                    MEETING_ACCESS,
                    "request",
                    {
                        "arguments": arguments,
                        "identity": CALLERS[caller],
                        "info": info(field, parent),
                    },
                )
            )
CASES.append(
    case(
        "meetingAccess-request-admin-chat-without-username",
        MEETING_ACCESS,
        "request",
        {
            "arguments": {"CallId": "c1"},
            "identity": {**CALLERS["admin"], "username": ""},
            "info": info("onAddChatToken", "Subscription"),
        },
    )
)

# ── meetingAccess.js response ───────────────────────────────────────────────
RESPONSE_CALLERS = (
    "owner",
    "listed",
    "stranger",
    "participant",
    "participant-owner",
    "suffix-of-entry",
    "no-groups",
    "admin",
)
for shape, value in SHAPES.items():
    meeting = {"PK": "c#c1", "SK": "c#c1", "Owner": OWNER}
    if value is not None:
        meeting["SharedWith"] = value
    for caller in RESPONSE_CALLERS:
        for field in ("listMeetingNotifications", "onAddChatToken", "onVNCPreviewToggle"):
            parent, arguments = ACCESS_OPERATIONS[field]
            CASES.append(
                case(
                    f"meetingAccess-response-{shape}-{caller}-{field}",
                    MEETING_ACCESS,
                    "response",
                    {
                        "arguments": arguments,
                        "identity": CALLERS[caller],
                        "info": info(field, parent),
                        "result": meeting,
                    },
                )
            )
for caller in ("owner", "listed"):
    CASES.append(
        case(
            f"meetingAccess-response-missing-{caller}",
            MEETING_ACCESS,
            "response",
            {
                "arguments": {"CallId": "c1"},
                "identity": CALLERS[caller],
                "info": info("listMeetingNotifications"),
                "result": None,
            },
        )
    )
CASES.append(
    case(
        "meetingAccess-response-error",
        MEETING_ACCESS,
        "response",
        {
            "arguments": {"CallId": "c1"},
            "identity": CALLERS["owner"],
            "info": info("listMeetingNotifications"),
            "result": None,
            "error": {"type": "DynamoDB:ProvisionedThroughputExceededException", "message": "slow"},
        },
    )
)
CASES.append(
    case(
        "meetingAccess-response-empty-username",
        MEETING_ACCESS,
        "response",
        {
            "arguments": {"CallId": "c1"},
            "identity": {**CALLERS["owner"], "username": ""},
            "info": info("onSendChatMessage", "Subscription"),
            "result": {"PK": "c#c1", "SK": "c#c1", "Owner": ""},
        },
    )
)

# ── notificationPublishMeeting.js request: the input checks ─────────────────
BASE = {
    "CallId": "c1",
    "Category": "guidance",
    "Type": "next_question",
    "Severity": "INFO",
    "Title": "Ask about budget",
    "Body": "The customer has not said.",
    "Source": "live-guidance",
}
COPY = {"Kind": "COPY", "Label": "Copy", "Payload": json.dumps({"text": "Ask it"})}
MUTATION = {
    "Kind": "MUTATION",
    "Label": "Covered",
    "Payload": json.dumps(
        {"action": "set_checklist_item_status", "args": {"itemId": "item-1", "status": "covered"}}
    ),
}


def mutation(payload) -> dict:
    return {"Kind": "MUTATION", "Label": "Do", "Payload": json.dumps(payload)}


INPUTS = {
    "valid": BASE,
    "valid-full": {
        **BASE,
        "DedupKey": "budget:1",
        "Refs": ["seg-1", "seg-2"],
        "Actions": [COPY, MUTATION],
        "CreatedBy": "agent",
        "ExpiresAfter": 1800000000,
    },
    "blank-call-id": {**BASE, "CallId": "  "},
    "long-call-id": {**BASE, "CallId": "x" * 257},
    "no-category": {k: v for k, v in BASE.items() if k != "Category"},
    "category-bad-chars": {**BASE, "Category": "Guid ance"},
    "category-starts-with-digit": {**BASE, "Category": "1guidance"},
    "category-too-long": {**BASE, "Category": "a" * 33},
    "type-bad-chars": {**BASE, "Type": "next question"},
    "title-too-long": {**BASE, "Title": "t" * 201},
    "title-astral-length": {**BASE, "Title": "\U0001f600" * 101},
    "body-not-string": {**BASE, "Body": 5},
    "blank-source": {**BASE, "Source": ""},
    "dedup-bad-chars": {**BASE, "DedupKey": "a b"},
    "dedup-blank": {**BASE, "DedupKey": "   "},
    "too-many-refs": {**BASE, "Refs": [f"r{i}" for i in range(21)]},
    "blank-ref": {**BASE, "Refs": ["r1", " "]},
    "too-many-actions": {**BASE, "Actions": [COPY, COPY, COPY]},
    "action-no-label": {**BASE, "Actions": [{**COPY, "Label": ""}]},
    "action-payload-array": {**BASE, "Actions": [{**COPY, "Payload": "[1]"}]},
    "copy-extra-key": {**BASE, "Actions": [{**COPY, "Payload": json.dumps({"text": "a", "x": 1})}]},
    "copy-blank-text": {**BASE, "Actions": [{**COPY, "Payload": json.dumps({"text": ""})}]},
    "mutation-unknown-action": {**BASE, "Actions": [mutation({"action": "delete_all"})]},
    "mutation-extra-key": {
        **BASE,
        "Actions": [mutation({"action": "set_checklist_item_status", "args": {}, "x": 1})],
    },
    "mutation-args-not-object": {
        **BASE,
        "Actions": [mutation({"action": "set_checklist_item_status", "args": [1]})],
    },
    "mutation-unknown-arg": {
        **BASE,
        "Actions": [
            mutation(
                {
                    "action": "set_checklist_item_status",
                    "args": {"itemId": "i", "status": "open", "extra": "x"},
                }
            )
        ],
    },
    "mutation-missing-arg": {
        **BASE,
        "Actions": [mutation({"action": "set_checklist_item_status", "args": {"itemId": "i"}})],
    },
    "mutation-bad-status": {
        **BASE,
        "Actions": [
            mutation(
                {"action": "set_checklist_item_status", "args": {"itemId": "i", "status": "done"}}
            )
        ],
    },
    "mutation-bad-item-id": {
        **BASE,
        "Actions": [
            mutation(
                {"action": "set_checklist_item_status", "args": {"itemId": "a b", "status": "open"}}
            )
        ],
    },
    "mutation-long-item-id": {
        **BASE,
        "Actions": [
            mutation(
                {
                    "action": "set_checklist_item_status",
                    "args": {"itemId": "a" * 65, "status": "open"},
                }
            )
        ],
    },
}
for name, value in INPUTS.items():
    CASES.append(
        case(
            f"publishMeeting-request-{name}",
            "notificationPublishMeeting.js",
            "request",
            {"arguments": {"input": value}, "identity": CALLERS["backend"], "stash": {}},
        )
    )

# ── notificationPublishMeeting.js response ──────────────────────────────────
MEETING_ROWS = {
    "shared": {"PK": "c#c1", "Owner": OWNER, "SharedWith": [LISTED], "ExpiresAfter": 1900000000},
    "no-expiry": {"PK": "c#c1", "Owner": OWNER},
    "transcript-deleted": {
        "PK": "c#c1",
        "Owner": OWNER,
        "TranscriptDeletedAt": "2026-01-01T00:00:00.000Z",
        "ExpiresAfter": 1900000000,
    },
    "null-fields": {"PK": "c#c1", "Owner": None, "SharedWith": None, "ExpiresAfter": None},
}
for row_name, row in MEETING_ROWS.items():
    for input_name, value in {
        "guidance": BASE,
        "other-category": {**BASE, "Category": "reminder"},
        "asked-earlier": {**BASE, "ExpiresAfter": 1850000000},
        "asked-later": {**BASE, "ExpiresAfter": 1950000000},
    }.items():
        CASES.append(
            case(
                f"publishMeeting-response-{row_name}-{input_name}",
                "notificationPublishMeeting.js",
                "response",
                {
                    "arguments": {"input": value},
                    "identity": CALLERS["backend"],
                    "result": row,
                    "stash": {},
                },
            )
        )
CASES.append(
    case(
        "publishMeeting-response-missing",
        "notificationPublishMeeting.js",
        "response",
        {"arguments": {"input": BASE}, "identity": CALLERS["backend"], "result": None, "stash": {}},
    )
)
CASES.append(
    case(
        "publishMeeting-response-error",
        "notificationPublishMeeting.js",
        "response",
        {
            "arguments": {"input": BASE},
            "identity": CALLERS["backend"],
            "result": None,
            "error": {"type": "DynamoDB:InternalServerError", "message": "boom"},
            "stash": {},
        },
    )
)

# ── notificationPublishRate.js ──────────────────────────────────────────────
CASES.append(
    case(
        "publishRate-request",
        "notificationPublishRate.js",
        "request",
        {"arguments": {"input": BASE}, "identity": CALLERS["backend"]},
        # The counter's key is the minute AppSync evaluated in; the port's clock
        # is set to that instant, read back from the TTL (one hour after it).
        clock_from={"path": ["update", "expressionValues", ":ttl", "N"], "offset": -3600},
    )
)
for name, error in {
    "limited": {
        "type": "DynamoDB:ConditionalCheckFailedException",
        "message": "The conditional request failed",
    },
    "other-error": {"type": "DynamoDB:ThrottlingException", "message": "slow"},
    "ok": None,
}.items():
    context = {"arguments": {"input": BASE}, "identity": CALLERS["backend"], "result": {"Count": 3}}
    if error:
        context["error"] = error
        context["result"] = None
    CASES.append(
        case(f"publishRate-response-{name}", "notificationPublishRate.js", "response", context)
    )

# ── notificationPublishDedup.js ─────────────────────────────────────────────
PUBLISH_STASH = {
    "notificationId": "11111111-2222-3333-4444-555555555555",
    "notificationSK": "n#2026-12-01T00:00:00.000Z#11111111-2222-3333-4444-555555555555",
    "notificationNow": "2026-12-01T00:00:00.000Z",
    "notificationMeeting": {"Owner": OWNER, "SharedWith": [LISTED], "ExpiresAfter": 1900000000},
}
for name, (value, stash) in {
    "no-dedup": (BASE, {**PUBLISH_STASH, "notificationExpiresAfter": 1900000000}),
    "empty-dedup": (
        {**BASE, "DedupKey": ""},
        {**PUBLISH_STASH, "notificationExpiresAfter": 1900000000},
    ),
    "dedup-bound": (
        {**BASE, "DedupKey": "k1"},
        {
            **PUBLISH_STASH,
            "notificationExpiresAfter": 1900000000,
            "notificationTranscriptBound": True,
        },
    ),
    "dedup-unbound": (
        {**BASE, "DedupKey": "k1", "Category": "reminder"},
        {
            **PUBLISH_STASH,
            "notificationExpiresAfter": 1900000000,
            "notificationTranscriptBound": False,
        },
    ),
    "dedup-no-expiry": (
        {**BASE, "DedupKey": "k1"},
        {**PUBLISH_STASH, "notificationExpiresAfter": None, "notificationTranscriptBound": True},
    ),
}.items():
    CASES.append(
        case(
            f"publishDedup-request-{name}",
            "notificationPublishDedup.js",
            "request",
            {"arguments": {"input": value}, "identity": CALLERS["backend"], "stash": stash},
        )
    )
for name, (result, error) in {
    "existing": ({"NotificationId": "old-id", "NotificationSK": "n#old"}, None),
    "error": (None, {"type": "DynamoDB:ThrottlingException", "message": "slow"}),
}.items():
    context = {
        "arguments": {"input": {**BASE, "DedupKey": "k1"}},
        "identity": CALLERS["backend"],
        "stash": dict(PUBLISH_STASH),
        "result": result,
    }
    if error:
        context["error"] = error
    CASES.append(
        case(f"publishDedup-response-{name}", "notificationPublishDedup.js", "response", context)
    )

# ── notificationPublishWrite.js ─────────────────────────────────────────────
for name, (value, extra) in {
    "minimal": (
        BASE,
        {"notificationExpiresAfter": 1900000000, "notificationTranscriptBound": True},
    ),
    "full": (
        {**INPUTS["valid-full"], "ExpiresAt": "2026-12-02T00:00:00.000Z"},
        {"notificationExpiresAfter": 1800000000, "notificationTranscriptBound": False},
    ),
    "empty-optionals": (
        {**BASE, "Title": "", "Refs": [], "Actions": None},
        {"notificationExpiresAfter": None, "notificationTranscriptBound": False},
    ),
    "missing-severity": (
        {k: v for k, v in BASE.items() if k != "Severity"},
        {"notificationExpiresAfter": None},
    ),
}.items():
    CASES.append(
        case(
            f"publishWrite-request-{name}",
            "notificationPublishWrite.js",
            "request",
            {
                "arguments": {"input": value},
                "identity": CALLERS["backend"],
                "stash": {**PUBLISH_STASH, **extra},
            },
        )
    )
WRITTEN = {
    "PK": "nt#c1",
    "SK": PUBLISH_STASH["notificationSK"],
    "CallId": "c1",
    "NotificationId": PUBLISH_STASH["notificationId"],
    "Category": "guidance",
    "Type": "next_question",
    "Severity": "INFO",
    "Title": "Ask about budget",
    "Source": "live-guidance",
    "CreatedAt": "2026-12-01T00:00:00.000Z",
    "UpdatedAt": "2026-12-01T00:00:00.000Z",
    "Revision": 1,
    "ExpiresAfter": 1900000000,
    "Internal": "not returned",
}
for shape, value in SHAPES.items():
    CASES.append(
        case(
            f"publishWrite-response-{shape}",
            "notificationPublishWrite.js",
            "response",
            {
                "arguments": {"input": BASE},
                "identity": CALLERS["backend"],
                "stash": {
                    **PUBLISH_STASH,
                    "notificationMeeting": {"Owner": OWNER, "SharedWith": value},
                },
                "result": WRITTEN,
            },
        )
    )
CASES.append(
    case(
        "publishWrite-response-revised",
        "notificationPublishWrite.js",
        "response",
        {
            "arguments": {"input": BASE},
            "identity": CALLERS["backend"],
            "stash": PUBLISH_STASH,
            "result": {**WRITTEN, "Revision": 3, "Refs": ["r1"], "DedupKey": "k1"},
        },
    )
)
CASES.append(
    case(
        "publishWrite-response-error",
        "notificationPublishWrite.js",
        "response",
        {
            "arguments": {"input": BASE},
            "identity": CALLERS["backend"],
            "stash": PUBLISH_STASH,
            "result": None,
            "error": {"type": "DynamoDB:ThrottlingException", "message": "slow"},
        },
    )
)

# ── listMeetingNotifications.js ─────────────────────────────────────────────
for name, arguments in {
    "default": {"CallId": "c1"},
    "limit-low": {"CallId": "c1", "Limit": 0},
    "limit-high": {"CallId": "c1", "Limit": 9999},
    "limit-null": {"CallId": "c1", "Limit": None},
    "newest-first": {"CallId": "c1", "NewestFirst": True},
    "newest-false": {"CallId": "c1", "NewestFirst": False},
    "next-token": {"CallId": "c1", "NextToken": "tok"},
    "category": {"CallId": "c1", "Category": "guidance"},
    "since-z": {"CallId": "c1", "Since": "2026-12-01T10:00:00Z"},
    "since-offset": {
        "CallId": "c1",
        "Since": "2026-12-01T10:00:00.5+02:00",
        "Category": "guidance",
    },
}.items():
    CASES.append(
        case(
            f"listNotifications-request-{name}",
            "listMeetingNotifications.js",
            "request",
            {"arguments": arguments, "identity": CALLERS["owner"]},
        )
    )
for name, result in {
    "items": {
        "items": [WRITTEN, {"CallId": "c1", "NotificationId": "n2", "Revision": 2}],
        "nextToken": "nt",
    },
    "empty": {"items": [], "nextToken": None},
    "no-items": {},
}.items():
    CASES.append(
        case(
            f"listNotifications-response-{name}",
            "listMeetingNotifications.js",
            "response",
            {"arguments": {"CallId": "c1"}, "identity": CALLERS["owner"], "result": result},
        )
    )
CASES.append(
    case(
        "listNotifications-response-error",
        "listMeetingNotifications.js",
        "response",
        {
            "arguments": {"CallId": "c1"},
            "identity": CALLERS["owner"],
            "result": None,
            "error": {"type": "DynamoDB:ValidationException", "message": "bad token"},
        },
    )
)

# ── myMeetingNotificationState.js ───────────────────────────────────────────
STATE = "myMeetingNotificationState.js"
for caller in ("owner", "backend"):
    CASES.append(
        case(
            f"state-request-get-{caller}",
            STATE,
            "request",
            {
                "arguments": {"CallId": "c1"},
                "identity": CALLERS[caller],
                "info": info("getMyMeetingNotificationState"),
            },
        )
    )
CASES.append(
    case(
        "state-request-get-no-username",
        STATE,
        "request",
        {
            "arguments": {"CallId": "c1"},
            "identity": {**CALLERS["owner"], "username": ""},
            "info": info("getMyMeetingNotificationState"),
        },
    )
)
UPDATE = info("updateMyMeetingNotificationState", "Mutation")
for name, (value, stash) in {
    "dismiss": ({"CallId": "c1", "Dismiss": ["n1", "n2"]}, {"meetingExpiresAfter": 1900000000}),
    "restore": ({"CallId": "c1", "Restore": ["n1"]}, {"meetingExpiresAfter": None}),
    "mute": ({"CallId": "c1", "Mute": ["guidance"]}, {}),
    "unmute": ({"CallId": "c1", "Unmute": ["guidance"]}, {"meetingExpiresAfter": 1900000000}),
    "dismiss-and-mute": ({"CallId": "c1", "Dismiss": ["n1"], "Mute": ["guidance"]}, {}),
    "restore-and-unmute": ({"CallId": "c1", "Restore": ["n1"], "Unmute": ["x"]}, {}),
    "dismiss-and-restore": ({"CallId": "c1", "Dismiss": ["n1"], "Restore": ["n2"]}, {}),
    "mute-and-unmute": ({"CallId": "c1", "Mute": ["a"], "Unmute": ["b"]}, {}),
    "nothing": ({"CallId": "c1"}, {}),
    "empty-lists": ({"CallId": "c1", "Dismiss": [], "Mute": []}, {}),
    "too-many": ({"CallId": "c1", "Dismiss": [f"n{i}" for i in range(51)]}, {}),
    "long-id": ({"CallId": "c1", "Dismiss": ["x" * 65]}, {}),
    "empty-id": ({"CallId": "c1", "Dismiss": [""]}, {}),
    "bad-category": ({"CallId": "c1", "Mute": ["Guidance"]}, {}),
    "long-category": ({"CallId": "c1", "Unmute": ["a" * 33]}, {}),
}.items():
    CASES.append(
        case(
            f"state-request-update-{name}",
            STATE,
            "request",
            {
                "arguments": {"input": value},
                "identity": CALLERS["listed"],
                "info": UPDATE,
                "stash": stash,
            },
        )
    )
for name, (arguments, result, error) in {
    "get-row": ({"CallId": "c1"}, {"Dismissed": ["n1"], "MutedCategories": ["guidance"]}, None),
    "get-none": ({"CallId": "c1"}, None, None),
    "update-row": ({"input": {"CallId": "c2", "Dismiss": ["n1"]}}, {"Dismissed": ["n1"]}, None),
    "limit": (
        {"input": {"CallId": "c1", "Dismiss": ["n1"]}},
        None,
        {"type": "DynamoDB:ConditionalCheckFailedException", "message": "failed"},
    ),
    "error": ({"CallId": "c1"}, None, {"type": "DynamoDB:ThrottlingException", "message": "slow"}),
}.items():
    context = {"arguments": arguments, "identity": CALLERS["listed"], "result": result}
    if error:
        context["error"] = error
    CASES.append(case(f"state-response-{name}", STATE, "response", context))

# ── notificationMeetingExpiry.js ────────────────────────────────────────────
EXPIRY = "notificationMeetingExpiry.js"
CASES.append(
    case(
        "expiry-request",
        EXPIRY,
        "request",
        {
            "arguments": {"input": {"CallId": "c1", "Dismiss": ["n1"]}},
            "identity": CALLERS["listed"],
        },
    )
)
for name, (result, error) in {
    "with-ttl": ({"ExpiresAfter": 1900000000}, None),
    "without-ttl": ({"PK": "c#c1"}, None),
    "missing": (None, None),
    "error": (None, {"type": "DynamoDB:ThrottlingException", "message": "slow"}),
}.items():
    context = {
        "arguments": {"input": {"CallId": "c1", "Dismiss": ["n1"]}},
        "identity": CALLERS["listed"],
        "result": result,
        "stash": {},
    }
    if error:
        context["error"] = error
    CASES.append(case(f"expiry-response-{name}", EXPIRY, "response", context))

# ── myNotificationPreferences.js ────────────────────────────────────────────
PREFS = "myNotificationPreferences.js"
GET_PREFS = info("getMyNotificationPreferences")
UPDATE_PREFS = info("updateMyNotificationPreferences", "Mutation")
CASES.append(
    case(
        "prefs-request-get",
        PREFS,
        "request",
        {"arguments": {}, "identity": CALLERS["owner"], "info": GET_PREFS},
    )
)
CASES.append(
    case(
        "prefs-request-get-backend",
        PREFS,
        "request",
        {"arguments": {}, "identity": {**CALLERS["backend"], "username": None}, "info": GET_PREFS},
    )
)
for name, value in {
    "mute": {"Mute": ["guidance", "reminder"]},
    "unmute": {"Unmute": ["guidance"]},
    "both": {"Mute": ["a"], "Unmute": ["b"]},
    "neither": {},
    "empty": {"Mute": []},
    "bad-category": {"Mute": ["Bad"]},
    "long-category": {"Unmute": ["a" * 33]},
    "not-string": {"Mute": [5]},
    "too-many": {"Mute": [f"c{i}" for i in range(51)]},
}.items():
    CASES.append(
        case(
            f"prefs-request-update-{name}",
            PREFS,
            "request",
            {"arguments": {"input": value}, "identity": CALLERS["owner"], "info": UPDATE_PREFS},
        )
    )
for name, (result, error) in {
    "row": ({"MutedCategories": ["guidance"]}, None),
    "none": (None, None),
    "limit": (None, {"type": "DynamoDB:ConditionalCheckFailedException", "message": "failed"}),
    "error": (None, {"type": "DynamoDB:ThrottlingException", "message": "slow"}),
}.items():
    context = {"arguments": {}, "identity": CALLERS["owner"], "info": GET_PREFS, "result": result}
    if error:
        context["error"] = error
    CASES.append(case(f"prefs-response-{name}", PREFS, "response", context))

# ── toggleVNCPreview.js ─────────────────────────────────────────────────────
TOGGLE = "toggleVNCPreview.js"
for name, (identity, show) in {
    "email-claim": (
        {**CALLERS["owner"], "claims": {**CALLERS["owner"]["claims"], "email": OWNER}},
        True,
    ),
    "no-email": (CALLERS["owner"], False),
    "backend": (CALLERS["backend"], True),
    "backend-no-username": ({**CALLERS["backend"], "username": None}, True),
    "backend-trailing-slash": (
        {**CALLERS["backend"], "username": "", "userArn": "arn:aws:sts::1:assumed-role/R/"},
        True,
    ),
}.items():
    CASES.append(
        case(
            f"toggleVNC-request-{name}",
            TOGGLE,
            "request",
            {
                "arguments": {"input": {"CallId": "c1", "Show": show}},
                "identity": identity,
                "prev": {"result": None},
            },
        )
    )
CASES.append(
    case(
        "toggleVNC-response",
        TOGGLE,
        "response",
        {
            "arguments": {"input": {"CallId": "c1", "Show": True}},
            "identity": CALLERS["owner"],
            "result": {"CallId": "c1", "Action": "open", "Success": True},
        },
    )
)
CASES.append(
    case(
        "toggleVNC-response-error",
        TOGGLE,
        "response",
        {
            "arguments": {"input": {"CallId": "c1", "Show": True}},
            "identity": CALLERS["owner"],
            "result": None,
            "error": {"type": "DynamoDB:ThrottlingException", "message": "slow"},
        },
    )
)

# ── addChatToken.js ─────────────────────────────────────────────────────────
TOKEN = {"CallId": "c1", "MessageId": "m1", "Token": "Hel", "IsComplete": False, "Sequence": 3}
CASES.append(
    case(
        "chatToken-request",
        "addChatToken.js",
        "request",
        {"arguments": {"input": TOKEN}, "identity": CALLERS["backend"]},
    )
)
for name, value in {
    "plain": TOKEN,
    "full": {
        **TOKEN,
        "ThinkingStep": {"StepType": "tool", "Content": "x"},
        "Requester": LISTED,
        "IsComplete": True,
    },
    "empty-requester": {**TOKEN, "Requester": ""},
    "minimal": {"CallId": "c1", "MessageId": "m1"},
}.items():
    CASES.append(
        case(
            f"chatToken-response-{name}",
            "addChatToken.js",
            "response",
            {"arguments": {"input": value}, "identity": CALLERS["backend"], "result": {}},
        )
    )

# ── the pipelines' inline code ──────────────────────────────────────────────
for resource in (
    "PublishMeetingNotificationAppSyncResolver",
    "ListMeetingNotificationsAppSyncResolver",
    "GetMyMeetingNotificationStateAppSyncResolver",
    "UpdateMyMeetingNotificationStateAppSyncResolver",
    "ToggleVNCPreviewResolver",
):
    CASES.append(case(f"{resource}-request", f"{resource}.Code", "request", {"arguments": {}}))
    CASES.append(
        case(
            f"{resource}-response",
            f"{resource}.Code",
            "response",
            {
                "arguments": {},
                "prev": {"result": {"CallId": "c1", "Value": 1}},
                "result": {"other": True},
            },
        )
    )
