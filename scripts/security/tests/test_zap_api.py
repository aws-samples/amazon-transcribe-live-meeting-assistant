# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline tests of zap_api.py: the REST API's ZAP seed made from the API specifications."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import zap_api

BASE = "https://abc123.execute-api.us-east-1.amazonaws.com/prod"
MANIFEST, VALIDATION = zap_api.load_specs()
ROOTS = {n: e for n, e in MANIFEST["fields"].items() if e["type"] in ("Query", "Mutation")}


def _fields(document: dict, route: str = "op") -> set[str]:
    prefix = f"/{route}/"
    return {p[len(prefix) :] for p in document["paths"] if p.startswith(prefix)}


def test_every_never_scanned_name_is_a_root_field_of_the_api() -> None:
    assert zap_api.NEVER_SCANNED <= set(ROOTS)


def test_the_seed_is_served_under_the_stage_path() -> None:
    document = zap_api.openapi(BASE + "/", "admin", False, MANIFEST, VALIDATION)
    assert document["servers"] == [{"url": BASE}]
    assert all(p.startswith(("/op/", "/iam/op/")) for p in document["paths"])


@pytest.mark.parametrize("persona", ["admin", "user", "participant"])
def test_a_signed_in_caller_is_sent_exactly_the_fields_its_role_may_call(
    persona,
) -> None:
    role = zap_api.PERSONAS[persona]
    for active in (False, True):
        document = zap_api.openapi(BASE, persona, active, MANIFEST, VALIDATION)
        expected = {
            n
            for n, e in ROOTS.items()
            if role in e["cognito"]
            and n not in zap_api.NEVER_SCANNED
            and (active or e["type"] == "Query")
        }
        assert _fields(document) == expected
        assert not _fields(document, "iam/op")


def test_a_passive_scan_of_a_signed_in_caller_sends_no_mutation() -> None:
    for persona in ("admin", "user", "participant"):
        document = zap_api.openapi(BASE, persona, False, MANIFEST, VALIDATION)
        assert all(ROOTS[f]["type"] == "Query" for f in _fields(document))


def test_the_caller_with_no_credential_is_sent_every_field_of_both_routes() -> None:
    document = zap_api.openapi(BASE, "anonymous", False, MANIFEST, VALIDATION)
    assert _fields(document) == {
        n for n, e in ROOTS.items() if e["cognito"] and n not in zap_api.NEVER_SCANNED
    }
    assert _fields(document, "iam/op") == {
        n for n, e in ROOTS.items() if e["iam"] and n not in zap_api.NEVER_SCANNED
    }
    assert any(ROOTS[f]["type"] == "Mutation" for f in _fields(document))


def test_no_seed_holds_a_never_scanned_field() -> None:
    for persona in zap_api.PERSONAS:
        for active in (False, True):
            document = zap_api.openapi(BASE, persona, active, MANIFEST, VALIDATION)
            sent = _fields(document) | _fields(document, "iam/op")
            assert not sent & zap_api.NEVER_SCANNED


def test_every_request_body_is_an_arguments_object_with_every_required_argument() -> None:
    document = zap_api.openapi(BASE, "anonymous", False, MANIFEST, VALIDATION)
    for path, item in document["paths"].items():
        field = path.rsplit("/", 1)[1]
        content = item["post"]["requestBody"]["content"]["application/json"]
        example = content["example"]
        assert list(example) == ["arguments"], path
        required = [
            a["name"] for a in VALIDATION["fields"][field]["args"] if a["type"].endswith("!")
        ]
        assert set(required) <= set(example["arguments"]), path


def test_placeholders_have_the_argument_types() -> None:
    assert zap_api.schema_of("ID!", VALIDATION)["example"] == "zap-placeholder-id"
    assert zap_api.schema_of("Int", VALIDATION) == {"type": "integer", "example": 1}
    assert zap_api.schema_of("[String!]!", VALIDATION)["example"] == ["zap"]
    enum = next(iter(VALIDATION["enums"]))
    assert zap_api.schema_of(enum, VALIDATION)["example"] == VALIDATION["enums"][enum][0]
    an_input = next(iter(VALIDATION["inputs"]))
    schema = zap_api.schema_of(an_input + "!", VALIDATION)
    assert schema["type"] == "object" and set(schema["example"]) == set(schema["properties"])
    with pytest.raises(ValueError):
        zap_api.schema_of("[[String]]", VALIDATION)


def test_the_fields_are_read_from_the_shipped_specs() -> None:
    cognito, iam = zap_api.fields_for(MANIFEST, "anonymous", False)
    assert "getCall" in cognito and iam
