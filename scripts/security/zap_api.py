# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The ZAP seed of the LMA REST API: an OpenAPI document made from the API's specifications.

``zap_scan.py``'s ``api`` target scans the REST API (stack output ``ApiBaseUrl``)
once per caller: as a throwaway Admin, User and Participant, each with its own
ID token in the ``Authorization`` header, and with no credential at all. Each
scan is seeded with ``openapi(...)``: one ``POST /op/<field>`` per root field
(``POST /iam/op/<field>`` for the fields backends call with AWS credentials),
with a request body ``{"arguments": {...}}`` whose example holds a placeholder
value of the right type for every argument.

What each caller is sent, from ``api_rbac_manifest.json`` (the roles of every
root field) and ``api_validation_spec.json`` (every field's arguments):

* a signed-in role: the fields the role may call. A passive scan sends the
  queries only; an active scan sends the mutations too.
* no credential: every field of both routes, queries and mutations, since each
  request is refused before any operation runs. The IAM route is sent
  unsigned: ZAP cannot sign requests with Signature Version 4.

``NEVER_SCANNED`` fields are left out of every scan.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
SPECS_DIR = (
    REPO_ROOT
    / "lma-ai-stack"
    / "source"
    / "lambda_layers"
    / "configuration_layer"
    / "lma_api"
    / "specs"
)
MANIFEST_PATH = SPECS_DIR / "api_rbac_manifest.json"
VALIDATION_PATH = SPECS_DIR / "api_validation_spec.json"

#: The callers the ``api`` target scans as: label -> Cognito role ("" for no credential).
PERSONAS = {
    "admin": "Admin",
    "user": "User",
    "participant": "Participant",
    "anonymous": "",
}

# Root fields no scan sends. The queries call a model (cost, and a placeholder
# question tells nothing). The mutations start paid work (a Virtual
# Participant, a model, a troubleshooting run, an upload pipeline, an MCP server
# build), manage accounts (which sends invitations, and an active scan as the
# stack's Admin must not remove its own accounts), or change stack-wide settings
# that the tests run after the scan on the same stack depend on.
NEVER_SCANNED = frozenset(
    {
        # a model
        "queryKnowledgeBase",
        "parseMeetingInvitation",
        "regenerateCallSummary",
        "deriveCallAgenda",
        "resolveSpeakerNames",
        "requestMeetingDigest",
        "requestWhiteboardUpdate",
        "createMeetingWhiteboard",
        "applyMeetingPlaybook",
        "sendChatMessage",
        # other paid work
        "createVirtualParticipant",
        "startVirtualParticipant",
        "updateScheduledVirtualParticipant",
        "rejoinVirtualParticipant",
        "joinAgainVirtualParticipant",
        "startTroubleshooting",
        "createUploadMeeting",
        "prepareMeetingArchive",
        "enrolMyVoice",
        "installMCPServer",
        "uninstallMCPServer",
        "updateMCPServer",
        "importMCPServerLibrary",
        # accounts
        "createUser",
        "createParticipantAccounts",
        "setUserRole",
        "deleteUser",
        "askToBeAddedToMeeting",
        # stack-wide settings
        "updateConfiguration",
        "activateConfigurationProfile",
        "createConfigurationProfile",
        "deleteConfigurationProfile",
        "restoreConfigurationRevision",
        "updateAsrConfig",
        "updateNovaSonicConfig",
        "updateChatButtonConfig",
        "updateLLMPromptTemplate",
        "updateCallPricing",
        "acceptVocabularySuggestions",
    }
)

#: Placeholder values by scalar. IDs name nothing that exists, so a mutation
#: that is sent changes nothing the stack holds.
PLACEHOLDERS = {
    "ID": "zap-placeholder-id",
    "String": "zap",
    "Int": 1,
    "Float": 1.5,
    "Boolean": False,
    "AWSDate": "2026-01-01",
    "AWSTime": "12:00:00.000Z",
    "AWSDateTime": "2026-01-01T12:00:00.000Z",
    "AWSTimestamp": 1767268800,
    "AWSEmail": "zap@example.invalid",
    "AWSJSON": "{}",
    "AWSURL": "https://example.invalid/",
    "AWSPhone": "+12065550100",
    "AWSIPAddress": "192.0.2.1",
}
OPENAPI_TYPES = {
    "Int": "integer",
    "Float": "number",
    "Boolean": "boolean",
    "AWSTimestamp": "integer",
}

_TYPE = re.compile(r"^\[?([A-Za-z0-9_]+)!?\]?!?$")


def load_specs() -> tuple[dict, dict]:
    return (
        json.loads(MANIFEST_PATH.read_text(encoding="utf-8")),
        json.loads(VALIDATION_PATH.read_text(encoding="utf-8")),
    )


def _base(type_text: str) -> tuple[str, bool, bool]:
    """(named type, is a list, is required) of a GraphQL type such as ``[Item!]!``."""
    text = type_text.strip()
    required = text.endswith("!")
    match = _TYPE.match(text)
    if not match:
        raise ValueError(f"unexpected argument type {type_text!r}")
    return match.group(1), text.startswith("["), required


def schema_of(type_text: str, validation: dict, depth: int = 0) -> dict:
    """The OpenAPI schema of an argument type, with an example value."""
    name, is_list, _ = _base(type_text)
    if name in validation.get("enums", {}):
        values = validation["enums"][name]
        item = {"type": "string", "enum": values, "example": values[0]}
    elif name in validation.get("inputs", {}):
        properties = {}
        required = []
        for field in validation["inputs"][name]:
            optional = not _base(field["type"])[2]
            if optional and depth >= 2:
                continue  # an input that holds itself would never end
            properties[field["name"]] = schema_of(field["type"], validation, depth + 1)
            if not optional:
                required.append(field["name"])
        item = {"type": "object", "properties": properties}
        if required:
            item["required"] = required
        item["example"] = {key: value["example"] for key, value in properties.items()}
    else:
        item = {
            "type": OPENAPI_TYPES.get(name, "string"),
            "example": PLACEHOLDERS.get(name, "zap"),
        }
    if is_list:
        return {"type": "array", "items": item, "example": [item["example"]]}
    return item


def arguments_schema(field: str, validation: dict) -> dict:
    """The ``arguments`` object of a field's request body."""
    args = (validation.get("fields", {}).get(field) or {}).get("args") or []
    properties = {a["name"]: schema_of(a["type"], validation) for a in args}
    schema: dict = {"type": "object", "properties": properties}
    required = [a["name"] for a in args if _base(a["type"])[2]]
    if required:
        schema["required"] = required
    schema["example"] = {key: value["example"] for key, value in properties.items()}
    return schema


def fields_for(
    manifest: dict, persona: str, include_mutations: bool
) -> tuple[list[str], list[str]]:
    """(fields on ``/op/``, fields on ``/iam/op/``) that a scan as ``persona`` sends."""
    role = PERSONAS[persona]
    cognito, iam = [], []
    for name, entry in sorted(manifest["fields"].items()):
        kind = entry.get("type")
        if kind not in ("Query", "Mutation") or name in NEVER_SCANNED:
            continue
        if not role:
            if entry.get("cognito"):
                cognito.append(name)
            if entry.get("iam"):
                iam.append(name)
            continue
        if kind == "Mutation" and not include_mutations:
            continue
        if role in (entry.get("cognito") or []):
            cognito.append(name)
    return cognito, iam


def _operation(field: str, route: str, validation: dict) -> dict:
    arguments = arguments_schema(field, validation)
    return {
        "post": {
            "operationId": f"{route}_{field}",
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["arguments"],
                            "properties": {"arguments": arguments},
                        },
                        "example": {"arguments": arguments["example"]},
                    }
                },
            },
            "responses": {"200": {"description": "the field's value"}},
        }
    }


def openapi(
    base_url: str,
    persona: str,
    include_mutations: bool,
    manifest: dict | None = None,
    validation: dict | None = None,
) -> dict:
    """The OpenAPI 3 document a scan as ``persona`` is seeded with."""
    if manifest is None or validation is None:
        manifest, validation = load_specs()
    parts = urlsplit(base_url.rstrip("/"))
    cognito, iam = fields_for(manifest, persona, include_mutations)
    paths = {f"/op/{field}": _operation(field, "op", validation) for field in cognito}
    paths.update({f"/iam/op/{field}": _operation(field, "iam", validation) for field in iam})
    return {
        "openapi": "3.0.0",
        "info": {"title": f"LMA REST API as {persona} (ZAP seed)", "version": "1.0"},
        "servers": [{"url": f"{parts.scheme}://{parts.netloc}{parts.path}"}],
        "paths": paths,
    }
