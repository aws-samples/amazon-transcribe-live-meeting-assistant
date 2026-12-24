# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""getCall and the transcript segment reads: every caller against every stored shape."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, OWNER, SHAPES, case  # noqa: E402

CASES = []

for call_id in ("c1", "meeting with spaces", None):
    CASES.append(
        case(
            f"getCall-request-{call_id}",
            "getCall.request.vtl",
            "request",
            {"arguments": {"CallId": call_id}},
        )
    )

for shape, value in SHAPES.items():
    for caller, identity in CALLERS.items():
        meeting = {"PK": "c#c1", "SK": "c#c1", "CallId": "c1", "Owner": OWNER, "Status": "STARTED"}
        if value is not None:
            meeting["SharedWith"] = value
        CASES.append(
            case(
                f"getCall-response-{shape}-{caller}",
                "getCall.response.vtl",
                "response",
                {"arguments": {"CallId": "c1"}, "identity": identity, "result": meeting},
            )
        )
for caller in ("listed", "admin", "backend"):
    CASES.append(
        case(
            f"getCall-response-missing-{caller}",
            "getCall.response.vtl",
            "response",
            {"arguments": {"CallId": "c1"}, "identity": CALLERS[caller], "result": None},
        )
    )
CASES.append(
    case(
        "getCall-response-error",
        "getCall.response.vtl",
        "response",
        {
            "arguments": {"CallId": "c1"},
            "identity": CALLERS["owner"],
            "result": None,
            "error": {
                "type": "DynamoDB:ProvisionedThroughputExceededException",
                "message": "slow down",
            },
        },
    )
)

for template in ("getTranscriptSegments", "getTranscriptSegmentsWithSentiment"):
    for args_id, arguments in {
        "first-page": {"callId": "c1"},
        "next-page": {"callId": "c1", "nextToken": "tok"},
        "empty-token": {"callId": "c1", "nextToken": ""},
        "partials": {"callId": "c1", "isPartial": True},
        "finals": {"callId": "c1", "isPartial": False},
    }.items():
        CASES.append(
            case(
                f"{template}-request-{args_id}",
                f"{template}.request.vtl",
                "request",
                {"arguments": arguments},
            )
        )
    items = [
        {
            "PK": "trs#c1",
            "SK": f"s#{i}",
            "Owner": OWNER,
            **({"SharedWith": v} if v is not None else {}),
        }
        for i, v in enumerate(SHAPES.values())
    ]
    items.append({"PK": "trs#c1", "SK": "s#other", "Owner": "someone@example.com"})
    for caller, identity in CALLERS.items():
        CASES.append(
            case(
                f"{template}-response-{caller}",
                f"{template}.response.vtl",
                "response",
                {
                    "arguments": {"callId": "c1"},
                    "identity": identity,
                    "result": {"items": items, "nextToken": "n1"},
                },
            )
        )
    CASES.append(
        case(
            f"{template}-response-error",
            f"{template}.response.vtl",
            "response",
            {
                "arguments": {"callId": "c1"},
                "identity": CALLERS["owner"],
                "result": None,
                "error": {"type": "DynamoDB:ValidationException", "message": "bad"},
            },
        )
    )
