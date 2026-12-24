# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The request and response templates of every Lambda-backed resolver (each distinct response template text once).

For each Lambda field: its request template on a signed-in caller's context
(the payload the function receives, held to the field's payload profile), and
each distinct response template on a result, an invocation error and the
result shapes its shaper reads (held to the field's response shape).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, LISTED, OTHER_LISTED, OWNER, case, info  # noqa: E402

REPO = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(REPO / "scripts" / "api"))
from record_appsync_fixtures import template_source  # noqa: E402

INVENTORY = json.loads((REPO / "scripts" / "api" / "appsync_inventory.json").read_text())


def _key(row: dict, which: str) -> str | None:
    ref = row.get(which)
    if not ref:
        return None
    if "file" in ref:
        return ref["file"]
    prop = {
        "request": "RequestMappingTemplate",
        "response": "ResponseMappingTemplate",
        "code": "Code",
    }[which]
    return f"{row['resource']}.{prop}"


ARGUMENTS = {"input": {"CallId": "c1", "Note": "x"}, "CallId": "c1"}
HEADERS = {"user-agent": "Mozilla/5.0 (test)", "x-other": "1"}

RESULTS = {
    "plain": {
        "CallId": "c1",
        "Owner": OWNER,
        "SharedWith": [OTHER_LISTED, LISTED],
        "Status": "ENDED",
    },
    "text-shared": {"CallId": "c1", "Owner": OWNER, "SharedWith": f" {OTHER_LISTED} ,{LISTED}"},
    "empty-shared": {"CallId": "c1", "Owner": OWNER, "SharedWith": ""},
    "no-shared": {"CallId": "c1", "Owner": OWNER},
    "empty-map": {},
    "error-type": {"errorType": "MeetingNotFound", "message": "No such meeting"},
    "share-error": {
        "Calls": [],
        "Result": "The sharing list changed",
        "ErrorType": "SharingListChanged",
    },
    "status-200": {
        "statusCode": 200,
        "body": {
            "id": "vp1",
            "Owner": OWNER,
            "SharedWith": f"{OTHER_LISTED},{LISTED}",
            "meetingPassword": "secret",
            "status": "ENDED",
        },
    },
    "status-400": {
        "statusCode": 400,
        "body": {"error": "Cannot end it", "errorType": "BadRequest"},
    },
    "status-500-bare": {"statusCode": 500, "body": {}},
    "list": [1, 2],
    "null": None,
    "string": "done",
}
ERRORS = {
    "lambda": {"type": "Lambda:Unhandled", "message": "The function failed"},
    "named": {"type": "PermissionError", "message": "Unauthorized: not yours"},
    "condition": {
        "type": "DynamoDB:ConditionalCheckFailedException",
        "message": "The conditional request failed",
    },
}

CASES = []
seen_responses = set()
for row in INVENTORY["resolvers"]:
    if row["port"] != "lambda":
        continue
    field, parent = row["field"], row["type"]
    js = row["runtime"] == "APPSYNC_JS"
    request_key = _key(row, "code" if js else "request")
    response_key = _key(row, "code" if js else "response")
    if request_key is None:
        continue  # a direct Lambda resolver: no template
    for caller in ("owner", "backend"):
        CASES.append(
            case(
                f"{field}-request-{caller}",
                request_key,
                "request",
                {
                    "arguments": ARGUMENTS,
                    "identity": CALLERS[caller],
                    "source": None,
                    "info": info(field, parent),
                    "request": {"headers": HEADERS},
                    "stash": {},
                    "prev": None,
                },
                port={"kind": "payload", "profile": row["payload"], "field": field, "type": parent},
            )
        )
    shape = row["response_shape"]
    # Templates with the same text render alike: each distinct text is recorded
    # once, under the first resolver that has it.
    text = template_source(response_key)[1]
    if js:
        text = text[text.index("export function response") :]
    if (text, shape) in seen_responses:
        continue
    seen_responses.add((text, shape))
    contexts = {f"result-{name}": {"result": value} for name, value in RESULTS.items()}
    contexts.update(
        {f"error-{name}": {"result": None, "error": value} for name, value in ERRORS.items()}
    )
    for name, extra in contexts.items():
        CASES.append(
            case(
                f"{response_key}-{shape}-response-{name}",
                response_key,
                "response",
                {
                    "arguments": ARGUMENTS,
                    "identity": CALLERS["owner"],
                    "info": info(field, parent),
                    "stash": {},
                    **extra,
                },
                port={"kind": "response_shape", "shape": shape},
            )
        )
