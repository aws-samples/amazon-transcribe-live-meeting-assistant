# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Transcript segments, key frames, chat attachments and the authorizeCallWrite pipelines."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, OWNER, SHAPES, case  # noqa: E402

CASES = []
CREATED = "2026-01-02T03:04:05.678Z"

# ── addTranscriptSegment ────────────────────────────────────────────────────

SEGMENT = {
    "CallId": "c1",
    "SegmentId": "seg-1",
    "StartTime": 1.5,
    "EndTime": 2.25,
    "Transcript": "hello",
    "IsPartial": False,
    "Speaker": "Bob",
    "Status": "TRANSCRIBING",
    "Owner": OWNER,
    "SharedWith": "[alice@example.com, bob@example.com]",
    "ExpiresAfter": 1798000000,
}
SEGMENT_INPUTS = {
    "final-caller": {**SEGMENT, "Channel": "CALLER", "CreatedAt": CREATED},
    "final-agent": {**SEGMENT, "Channel": "AGENT", "CreatedAt": CREATED},
    "final-remote": {**SEGMENT, "Channel": "REMOTE", "CreatedAt": CREATED},
    "final-assistant": {**SEGMENT, "Channel": "AGENT_ASSISTANT", "CreatedAt": CREATED},
    "partial": {**SEGMENT, "Channel": "LOCAL", "IsPartial": True, "CreatedAt": CREATED},
    "no-created-at": {**SEGMENT, "Channel": "LOCAL"},
    "blank-created-at": {**SEGMENT, "Channel": "LOCAL", "CreatedAt": "  "},
    "null-partial": {**SEGMENT, "Channel": "LOCAL", "IsPartial": None, "CreatedAt": CREATED},
    "no-ids": {"Channel": "LOCAL", "Transcript": "x", "CreatedAt": CREATED},
    "null-fields": {**SEGMENT, "Channel": None, "Speaker": None, "CreatedAt": CREATED},
}
for name, data in SEGMENT_INPUTS.items():
    CASES.append(
        case(
            f"addTranscriptSegment-request-{name}",
            "addTranscriptSegment.request.vtl",
            "request",
            {"arguments": {"input": data}, "identity": CALLERS["backend"]},
        )
    )

# ── addVideoKeyframe ────────────────────────────────────────────────────────

FRAME = {"CallId": "c1", "FrameId": "f-1", "S3Key": "k/f1.jpg", "Owner": OWNER, "Score": 0.5}
for name, data in {
    "created": {**FRAME, "CreatedAt": CREATED},
    "no-created-at": FRAME,
    "no-ids": {"S3Key": "x"},
}.items():
    CASES.append(
        case(
            f"addVideoKeyframe-request-{name}",
            "addVideoKeyframe.request.vtl",
            "request",
            {"arguments": {"input": data}, "identity": CALLERS["backend"]},
        )
    )
for shape, value in SHAPES.items():
    result = {"PK": "kf#c1", "SK": "f#f-1", "Owner": OWNER}
    if value is not None:
        result["SharedWith"] = value
    CASES.append(
        case(
            f"addVideoKeyframe-response-{shape}",
            "addVideoKeyframe.response.vtl",
            "response",
            {"arguments": {"input": FRAME}, "identity": CALLERS["backend"], "result": result},
        )
    )
CASES.append(
    case(
        "addVideoKeyframe-response-error",
        "addVideoKeyframe.response.vtl",
        "response",
        {
            "arguments": {"input": FRAME},
            "identity": CALLERS["backend"],
            "result": None,
            "error": {"type": "DynamoDB:ValidationException", "message": "bad"},
        },
    )
)

# ── addChatAttachment ───────────────────────────────────────────────────────

ATTACHMENT = {
    "CallId": "c1",
    "AttachmentId": "a-1",
    "FileName": "notes.pdf",
    "Size": 1234,
    "Owner": OWNER,
    "MessageId": None,
}
for name, data in {
    "created": {**ATTACHMENT, "CreatedAt": CREATED},
    "no-created-at": ATTACHMENT,
    "only-ids": {"CallId": "c1", "AttachmentId": "a-2"},
}.items():
    CASES.append(
        case(
            f"addChatAttachment-request-{name}",
            "addChatAttachment.request.vtl",
            "request",
            {"arguments": {"input": data}, "identity": CALLERS["backend"]},
        )
    )
CASES.append(
    case(
        "addChatAttachment-response-ok",
        "addChatAttachment.response.vtl",
        "response",
        {"arguments": {"input": ATTACHMENT}, "result": {"PK": "att#c1", "SK": "a#a-1", "Size": 3}},
    )
)
CASES.append(
    case(
        "addChatAttachment-response-error",
        "addChatAttachment.response.vtl",
        "response",
        {
            "arguments": {"input": ATTACHMENT},
            "result": None,
            "error": {"type": "DynamoDB:ConditionalCheckFailedException", "message": "failed"},
        },
    )
)

# ── deleteTranscriptSegment, shareTranscriptSegment ─────────────────────────

for template in ("deleteTranscriptSegment", "shareTranscriptSegment"):
    for name, data in {
        "transcript": {"PK": "trs#c1", "SK": "s#1", "SharedWith": ["bob@example.com"]},
        "text-shared": {"PK": "trs#c1", "SK": "s#1", "SharedWith": "bob@example.com"},
        "meeting-row": {"PK": "c#c1", "SK": "c#c1", "SharedWith": []},
        "no-pk": {"SK": "s#1"},
    }.items():
        CASES.append(
            case(
                f"{template}-request-{name}",
                f"{template}.request.vtl",
                "request",
                {"arguments": {"input": data}, "identity": CALLERS["backend"]},
            )
        )
for name, result in {"deleted": {"PK": "trs#c1", "SK": "s#1"}, "absent": None}.items():
    CASES.append(
        case(
            f"deleteTranscriptSegment-response-{name}",
            "DeleteTranscriptSegmentAppSyncResolver.ResponseMappingTemplate",
            "response",
            {"arguments": {"input": {"PK": "trs#c1", "SK": "s#1"}}, "result": result},
        )
    )
CASES.append(
    case(
        "shareTranscriptSegment-response",
        "ShareTranscriptSegmentAppSyncResolver.ResponseMappingTemplate",
        "response",
        {"arguments": {"input": {"PK": "trs#c1", "SK": "s#1"}}, "result": {"PK": "trs#c1"}},
    )
)

# ── authorizeCallWrite ──────────────────────────────────────────────────────

for call_id in ("c1", None):
    CASES.append(
        case(
            f"authorizeCallWrite-request-{call_id}",
            "authorizeCallWrite.request.vtl",
            "request",
            {"arguments": {"input": {"CallId": call_id}}, "identity": CALLERS["owner"]},
        )
    )
for shape, value in SHAPES.items():
    for caller in ("owner", "listed", "admin", "stranger", "backend", "suffix-of-entry"):
        meeting = {"PK": "c#c1", "SK": "c#c1", "Owner": OWNER}
        if value is not None:
            meeting["SharedWith"] = value
        CASES.append(
            case(
                f"authorizeCallWrite-response-{shape}-{caller}",
                "authorizeCallWrite.response.vtl",
                "response",
                {
                    "arguments": {"input": {"CallId": "c1"}},
                    "identity": CALLERS[caller],
                    "result": meeting,
                },
            )
        )
for name, context in {
    "missing-meeting": {"result": None, "identity": CALLERS["listed"]},
    "no-username": {
        "result": {"PK": "c#c1", "Owner": OWNER, "SharedWith": [OWNER]},
        "identity": {"groups": []},
    },
    "error": {
        "result": None,
        "identity": CALLERS["owner"],
        "error": {"type": "DynamoDB:ProvisionedThroughputExceededException", "message": "slow"},
    },
}.items():
    CASES.append(
        case(
            f"authorizeCallWrite-response-{name}",
            "authorizeCallWrite.response.vtl",
            "response",
            {"arguments": {"input": {"CallId": "c1"}}, **context},
        )
    )

# ── the checked writes ──────────────────────────────────────────────────────

STASHES = {
    "owner": {"callerAccess": "owner"},
    "shared-list": {"callerAccess": "shared-list"},
    "shared-text": {"callerAccess": "shared-text", "sharedWithAsRead": SHAPES["bracketed"]},
    "none": {"callerAccess": "none"},
}
WRITE_INPUTS = {
    "updateSpeakerIdentities": {
        "ok": {"CallId": "c1", "SpeakerIdentities": '{"spk_0": "Bob"}'},
        "no-call": {"SpeakerIdentities": "{}"},
    },
    "updateCallSummaryText": {
        "text": {"CallId": "c1", "CallSummaryText": "summary"},
        "state": {"CallId": "c1", "CallSummaryState": "READY"},
        "both": {"CallId": "c1", "CallSummaryText": "s", "CallSummaryState": "READY"},
        "text-and-actions": {"CallId": "c1", "CallSummaryText": "s", "ActionItems": '["a"]'},
        "all": {
            "CallId": "c1",
            "CallSummaryText": "s",
            "CallSummaryState": "READY",
            "ActionItems": "[]",
        },
        "state-and-actions": {"CallId": "c1", "CallSummaryState": "READY", "ActionItems": "[]"},
        "neither": {"CallId": "c1"},
    },
    "updateCallAgenda": {
        "ui": {"CallId": "c1", "Agenda": "1. Budget"},
        "mcp": {"CallId": "c1", "Agenda": "1. Budget", "AgendaSource": "mcp"},
        "mcp-by": {
            "CallId": "c1",
            "Agenda": "1. Budget",
            "AgendaSource": "derived",
            "AgendaUpdatedBy": "deriver",
        },
        "bad-source": {"CallId": "c1", "Agenda": "x", "AgendaSource": "elsewhere"},
        "no-source": {"CallId": "c1", "Agenda": "x"},
        "only-if-unset": {
            "CallId": "c1",
            "Agenda": "x",
            "AgendaSource": "scheduled",
            "OnlyIfUnset": True,
        },
        "only-if-unset-false": {
            "CallId": "c1",
            "Agenda": "x",
            "AgendaSource": "ui",
            "OnlyIfUnset": False,
        },
        "too-long": {"CallId": "c1", "Agenda": "a" * 10001, "AgendaSource": "mcp"},
        "at-limit": {"CallId": "c1", "Agenda": "a" * 10000, "AgendaSource": "mcp"},
    },
}
for field, inputs in WRITE_INPUTS.items():
    template = f"{field}.request.vtl"
    for name, data in inputs.items():
        for caller in ("owner", "listed", "admin", "backend", "no-groups"):
            stashes = STASHES if caller in ("listed", "no-groups") else {"owner": STASHES["owner"]}
            for stash_name, stash in stashes.items():
                if caller == "owner" and stash_name != "owner":
                    continue
                CASES.append(
                    case(
                        f"{field}-request-{name}-{caller}-{stash_name}",
                        template,
                        "request",
                        {
                            "arguments": {"input": data},
                            "identity": CALLERS[caller],
                            "stash": dict(stash),
                        },
                    )
                )
    resolver = f"{field[0].upper()}{field[1:]}AppSyncResolver"
    CASES.append(
        case(
            f"{field}-before",
            f"{resolver}.RequestMappingTemplate",
            "request",
            {"arguments": {"input": {"CallId": "c1"}}, "identity": CALLERS["owner"]},
        )
    )
    for name, result in {"written": {"PK": "c#c1", "SharedWith": "[a, b]"}, "null": None}.items():
        CASES.append(
            case(
                f"{field}-after-{name}",
                f"{resolver}.ResponseMappingTemplate",
                "response",
                {
                    "arguments": {"input": {"CallId": "c1"}},
                    "identity": CALLERS["owner"],
                    "result": result,
                    "prev": {"result": result},
                },
            )
        )
