# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting row writes: createCall, the updateCall family, startCallSession,
addCallDetectedLanguage, shareCall, deleteCall, unshareCall, and the response
template they share (dDbPutCondition.response.vtl)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, LISTED, OTHER_LISTED, OWNER, SHAPES, case, info  # noqa: E402

CASES = []
BACKEND = CALLERS["backend"]
CREATED = "2026-03-05T14:23:45.678Z"

# ── createCall ──────────────────────────────────────────────────────────────
CREATE = "CreateCallAppSyncResolver.RequestMappingTemplate"
CREATE_INPUTS = {
    "minimal": {"CallId": "c1", "CreatedAt": CREATED},
    "full": {
        "CallId": "c1",
        "CreatedAt": CREATED,
        "AgentId": "agent",
        "ExpiresAfter": 1800000000,
        "Owner": OWNER,
        "SharedWith": f"{OTHER_LISTED},{LISTED}",
        "Labels": [{"Name": "x", "Color": "red"}],
        "GuidanceEnabled": False,
        "WhiteboardsEnabled": True,
        "Metadatajson": "{}",
    },
    "blank-shared-with": {"CallId": "c1", "CreatedAt": CREATED, "SharedWith": "  ", "Owner": OWNER},
    "empty-shared-with": {"CallId": "c1", "CreatedAt": CREATED, "SharedWith": ""},
    "midnight": {"CallId": "c1", "CreatedAt": "2026-03-05T00:00:00.000Z"},
    "late": {"CallId": "c1", "CreatedAt": "2026-03-05T23:59:59Z"},
    "hour-four": {"CallId": "c1", "CreatedAt": "2026-03-05T04:00:00Z"},
    "hour-nine": {"CallId": "c1", "CreatedAt": "2026-03-05T09:10:00Z"},
    "storage-name": {"CallId": "__My Meeting: 2026/03/05 ü.mp4__", "CreatedAt": CREATED},
    "storage-name-astral": {"CallId": "a\U0001f600b", "CreatedAt": CREATED},
    "updated-at-given": {"CallId": "c1", "CreatedAt": CREATED, "UpdatedAt": "2020-01-01T00:00:00Z"},
    "no-created-at": {"CallId": "c1"},
}
for name, value in CREATE_INPUTS.items():
    CASES.append(
        case(
            f"createCall-request-{name}",
            CREATE,
            "request",
            {"arguments": {"input": value}, "identity": BACKEND},
        )
    )

CREATE_RESPONSE = "createCall.response.vtl"
CASES.append(
    case(
        "createCall-response-ok",
        CREATE_RESPONSE,
        "response",
        {
            "arguments": {"input": {"CallId": "c1", "Owner": OWNER}},
            "result": {
                "keys": [{"PK": "c#c1", "SK": "c#c1"}, {"PK": "cls#x", "SK": "ts#y"}],
                "cancellationReasons": None,
            },
        },
    )
)
CASES.append(
    case(
        "createCall-response-no-owner",
        CREATE_RESPONSE,
        "response",
        {
            "arguments": {"input": {"CallId": "c1"}},
            "result": {"keys": [{"PK": "c#c1", "SK": "c#c1"}]},
        },
    )
)
CASES.append(
    case(
        "createCall-response-exists",
        CREATE_RESPONSE,
        "response",
        {
            "arguments": {"input": {"CallId": "c1", "Owner": OWNER}},
            "error": {
                "type": "DynamoDB:TransactionCanceledException",
                "message": "Transaction cancelled",
            },
            "result": {
                "keys": None,
                "cancellationReasons": [
                    {"type": "ConditionalCheckFailed", "message": "x"},
                    {"type": "None"},
                ],
            },
        },
    )
)
CASES.append(
    case(
        "createCall-response-cancelled-otherwise",
        CREATE_RESPONSE,
        "response",
        {
            "arguments": {"input": {"CallId": "c1", "Owner": OWNER}},
            "error": {
                "type": "DynamoDB:TransactionCanceledException",
                "message": "Transaction cancelled",
            },
            "result": {
                "keys": None,
                "cancellationReasons": [{"type": "None"}, {"type": "ConditionalCheckFailed"}],
            },
        },
    )
)

# ── the updateCall family ───────────────────────────────────────────────────
UPDATE = "updateCall.request.vtl"
UPDATE_INPUTS = {
    "updateCallStatus": {
        "status": {"CallId": "c1", "Status": "ENDED"},
        "status-dated": {
            "CallId": "c1",
            "Status": "ENDED",
            "UpdatedAt": "2026-01-01T00:00:00Z",
            "Owner": OWNER,
        },
        "status-blank-fields": {
            "CallId": "c1",
            "Status": "ENDED",
            "Owner": "",
            "SharedWith": " ",
            "FailureReason": None,
        },
        "status-updated-at-first": {
            "UpdatedAt": "2026-01-01T00:00:00Z",
            "CallId": "c1",
            "Status": "FAILED",
        },
        "status-created-at": {"CallId": "c1", "Status": "ENDED", "CreatedAt": CREATED},
    },
    "updateRecordingUrl": {
        "recording": {"CallId": "c1", "RecordingUrl": "s3://b/k.wav"},
        "recording-session": {
            "CallId": "c1",
            "RecordingUrl": "s3://b/k.wav",
            "RecordingUrlSession": 2,
        },
        "recording-additional": {
            "CallId": "c1",
            "RecordingUrl": "s3://b/k2.wav",
            "RecordingUrlSession": 2,
            "AdditionalRecording": True,
        },
        "recording-not-additional": {
            "CallId": "c1",
            "RecordingUrl": "s3://b/k.wav",
            "AdditionalRecording": False,
        },
        "recording-blank": {"CallId": "c1", "RecordingUrl": " ", "RecordingUrlSession": 3},
        "recording-session-text": {
            "CallId": "c1",
            "RecordingUrl": "s3://b/k.wav",
            "RecordingUrlSession": "2",
        },
    },
    "updateVideoRecordingUrl": {
        "video": {
            "CallId": "c1",
            "VideoRecordingUrl": "s3://b/v.webm",
            "VideoRecordingUrlSession": 1,
        },
        "video-no-session": {"CallId": "c1", "VideoRecordingUrl": "s3://b/v.webm"},
    },
    "updateCaptureContext": {
        "capture": {
            "CallId": "c1",
            "CaptureSource": "browser",
            "TranscriptionEngine": "transcribe",
        },
    },
    "updateTranscriptionPause": {
        "pause": {"CallId": "c1", "TranscriptionPause": "PAUSED"},
    },
    "updateAgent": {
        "agent": {"CallId": "c1", "AgentId": "a1", "Owner": OWNER, "SharedWith": LISTED},
    },
    "addCallSummaryText": {
        "summary": {
            "CallId": "c1",
            "CallSummaryText": "text",
            "CallSummaryState": "DONE",
            "ActionItems": [{"Text": "do it"}],
        },
        "summary-empty-items": {"CallId": "c1", "CallSummaryText": "text", "ActionItems": []},
    },
    "updateCallAggregation": {
        "aggregation": {
            "CallId": "c1",
            "TotalConversationDurationMillis": 1234.5,
            "Sentiment": {"OverallSentiment": {"AGENT": 1.5}, "SentimentByPeriod": {}},
        },
        "aggregation-zero": {"CallId": "c1", "TotalConversationDurationMillis": 0},
        "aggregation-empty-map": {"CallId": "c1", "Sentiment": {}},
    },
}
for field, inputs in UPDATE_INPUTS.items():
    for name, value in inputs.items():
        CASES.append(
            case(
                f"updateCall-request-{field}-{name}",
                UPDATE,
                "request",
                {
                    "arguments": {"input": value},
                    "identity": BACKEND,
                    "info": info(field, "Mutation"),
                },
            )
        )
CASES.append(
    case(
        "updateCall-request-only-call-id",
        UPDATE,
        "request",
        {
            "arguments": {"input": {"CallId": "c1", "UpdatedAt": None}},
            "info": info("updateCallStatus", "Mutation"),
        },
    )
)

# ── startCallSession, addCallDetectedLanguage ───────────────────────────────
for name, value in {
    "plain": {"CallId": "c1", "SessionNumber": 2},
    "offset": {"CallId": "c1", "SessionNumber": 3, "SessionOffsetSeconds": 125.5},
    "offset-zero": {"CallId": "c1", "SessionNumber": 2, "SessionOffsetSeconds": 0},
    "offset-null": {"CallId": "c1", "SessionNumber": 2, "SessionOffsetSeconds": None},
}.items():
    CASES.append(
        case(
            f"startCallSession-request-{name}",
            "startCallSession.request.vtl",
            "request",
            {"arguments": {"input": value}},
        )
    )
for name, value in {
    "en": {"CallId": "c1", "LanguageCode": "en-US"},
    "null-call": {"LanguageCode": "fr-FR"},
}.items():
    CASES.append(
        case(
            f"addCallDetectedLanguage-request-{name}",
            "addCallDetectedLanguage.request.vtl",
            "request",
            {"arguments": {"input": value}},
        )
    )

# ── the shared response: dDbPutCondition.response.vtl ───────────────────────
PUT = "dDbPutCondition.response.vtl"
for shape, value in SHAPES.items():
    row = {"PK": "c#c1", "SK": "c#c1", "CallId": "c1", "Owner": OWNER, "Status": "ENDED"}
    if value is not None:
        row["SharedWith"] = value
    CASES.append(
        case(
            f"dDbPutCondition-response-{shape}",
            PUT,
            "response",
            {"arguments": {}, "identity": BACKEND, "result": row},
        )
    )
CASES.append(
    case("dDbPutCondition-response-null-result", PUT, "response", {"arguments": {}, "result": None})
)
CASES.append(
    case(
        "dDbPutCondition-response-shared-with-null",
        PUT,
        "response",
        {"arguments": {}, "result": {"PK": "c#c1", "SharedWith": None}},
    )
)
CASES.append(
    case(
        "dDbPutCondition-response-condition-failed",
        PUT,
        "response",
        {
            "arguments": {},
            "result": None,
            "error": {
                "type": "DynamoDB:ConditionalCheckFailedException",
                "message": "The conditional request failed",
            },
        },
    )
)
CASES.append(
    case(
        "dDbPutCondition-response-other-error",
        PUT,
        "response",
        {
            "arguments": {},
            "result": None,
            "error": {"type": "DynamoDB:ValidationException", "message": "bad expression"},
        },
    )
)

# ── shareCall ───────────────────────────────────────────────────────────────
SHARE = "ShareCallAppSyncResolver.RequestMappingTemplate"
LIST_PK = "cls#2026-03-05#s#03"
LIST_SK = f"ts#{CREATED}#id#c1"
for name, value in {
    "ok": {
        "CallId": "c1",
        "ListPK": LIST_PK,
        "ListSK": LIST_SK,
        "SharedWith": [OTHER_LISTED, LISTED],
        "Owner": OWNER,
    },
    "unshare-all": {"CallId": "c1", "ListPK": LIST_PK, "ListSK": LIST_SK, "SharedWith": []},
    "null-shared-with": {"CallId": "c1", "ListPK": LIST_PK, "ListSK": LIST_SK},
    "null-entry": {
        "CallId": "c1",
        "ListPK": LIST_PK,
        "ListSK": LIST_SK,
        "SharedWith": [None, LISTED],
    },
    "comma": {
        "CallId": "c1",
        "ListPK": LIST_PK,
        "ListSK": LIST_SK,
        "SharedWith": [f"{OTHER_LISTED},{LISTED}"],
    },
    "bracket-open": {"CallId": "c1", "ListPK": LIST_PK, "ListSK": LIST_SK, "SharedWith": ["[x"]},
    "bracket-close": {
        "CallId": "c1",
        "ListPK": LIST_PK,
        "ListSK": LIST_SK,
        "SharedWith": [LISTED, "x]"],
    },
    "bad-list-pk": {"CallId": "c1", "ListPK": "c#c1", "ListSK": LIST_SK, "SharedWith": [LISTED]},
    "bad-list-sk": {"CallId": "c1", "ListPK": LIST_PK, "ListSK": "s#1", "SharedWith": [LISTED]},
    "other-meetings-row": {
        "CallId": "c1",
        "ListPK": LIST_PK,
        "ListSK": f"ts#{CREATED}#id#c2",
        "SharedWith": [LISTED],
    },
    "suffix-meeting-row": {
        "CallId": "1",
        "ListPK": LIST_PK,
        "ListSK": f"ts#{CREATED}#id#c1",
        "SharedWith": [LISTED],
    },
    "no-list-keys": {"CallId": "c1", "SharedWith": [LISTED]},
}.items():
    CASES.append(
        case(
            f"shareCall-request-{name}",
            SHARE,
            "request",
            {"arguments": {"input": value}, "identity": CALLERS["owner"]},
        )
    )
for name, extra in {
    "ok": {},
    "error": {"error": {"type": "DynamoDB:TransactionCanceledException", "message": "cancelled"}},
}.items():
    CASES.append(
        case(
            f"shareCall-response-{name}",
            "shareCall.response.vtl",
            "response",
            {
                "arguments": {
                    "input": {
                        "CallId": "c1",
                        "Owner": OWNER,
                        "SharedWith": [LISTED],
                        "ListPK": LIST_PK,
                    }
                },
                "result": {"keys": []},
                **extra,
            },
        )
    )
CASES.append(
    case(
        "shareCall-response-no-owner",
        "shareCall.response.vtl",
        "response",
        {"arguments": {"input": {"CallId": "c1"}}, "result": {}},
    )
)

# ── deleteCall ──────────────────────────────────────────────────────────────
DELETE = "DeleteCallAppSyncResolver.RequestMappingTemplate"
for name, value in {
    "ok": {"CallId": "c1", "ListPK": LIST_PK, "ListSK": LIST_SK, "Owner": OWNER},
    "bad-list-pk": {"CallId": "c1", "ListPK": "x", "ListSK": LIST_SK},
    "other-meetings-row": {"CallId": "c1", "ListPK": LIST_PK, "ListSK": f"ts#{CREATED}#id#c9"},
    "no-list-keys": {"CallId": "c1"},
}.items():
    CASES.append(
        case(
            f"deleteCall-request-{name}",
            DELETE,
            "request",
            {"arguments": {"input": value}, "identity": BACKEND},
        )
    )
for shape, value in SHAPES.items():
    given = {"CallId": "c1", "Owner": OWNER}
    if value is not None:
        given["SharedWith"] = value
    CASES.append(
        case(
            f"deleteCall-response-{shape}",
            "deleteCall.response.vtl",
            "response",
            {"arguments": {"input": given}, "result": {}},
        )
    )
CASES.append(
    case(
        "deleteCall-response-error",
        "deleteCall.response.vtl",
        "response",
        {
            "arguments": {"input": {"CallId": "c1"}},
            "result": None,
            "error": {"type": "DynamoDB:TransactionCanceledException", "message": "no"},
        },
    )
)

# ── unshareCall (NONE) ──────────────────────────────────────────────────────
for caller in ("owner", "backend"):
    CASES.append(
        case(
            f"unshareCall-request-{caller}",
            "unshareCall.request.vtl",
            "request",
            {
                "arguments": {"input": {"CallId": "c1", "SharedWith": [LISTED]}},
                "identity": CALLERS[caller],
                "source": None,
                "info": info("unshareCall", "Mutation"),
                "request": {"headers": {"user-agent": "test"}},
                "stash": {},
                "prev": None,
            },
        )
    )
for name, extra in {"ok": {}, "error": {"error": {"type": "Custom", "message": "nope"}}}.items():
    CASES.append(
        case(
            f"unshareCall-response-{name}",
            "unshareCall.response.vtl",
            "response",
            {
                "arguments": {"input": {"CallId": "c1", "SharedWith": [LISTED]}},
                "result": {},
                **extra,
            },
        )
    )
CASES.append(
    case(
        "unshareCall-response-no-list",
        "unshareCall.response.vtl",
        "response",
        {"arguments": {"input": {"CallId": "c1"}}, "result": {}},
    )
)
