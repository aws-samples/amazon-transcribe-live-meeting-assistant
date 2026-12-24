# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What a Virtual Participant was created with, as its page reads it back.

The Create Virtual Participant form's values are stored on the VP row by the
createVirtualParticipant resolver and read by getVirtualParticipant. These tests
hold the schema, the form and the page's query to each other; the ports of the
two resolvers (lma_api.ops) are held to AppSync's recorded behaviour by
test_api_ops_match_appsync.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

AI_STACK = Path(__file__).resolve().parents[1]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
UI_VP = AI_STACK / "source" / "ui" / "src" / "components" / "virtual-participant-layout"

# Stored by createVirtualParticipant from the form, and read back by the page.
FORM_FIELDS_STORED = (
    "meetingName",
    "meetingPlatform",
    "meetingId",
    "meetingTime",
    "isScheduled",
    "enableVideoRecording",
    "agenda",
    "consentMode",
    "consentRule",
    "scheduledTimeZone",
    "useStoredZoomAccount",
)


@pytest.fixture(scope="module")
def schema_sdl() -> str:
    return SCHEMA.read_text(encoding="utf-8")


def _block(sdl: str, header: str) -> str:
    start = sdl.index(header)
    return sdl[start : sdl.index("\n}", start)]


def _page_query() -> str:
    page = (UI_VP / "VirtualParticipantDetails.jsx").read_text(encoding="utf-8")
    start = page.index("query GetVirtualParticipant(")
    return page[start : page.index("`;", start)]


# ── schema ──────────────────────────────────────────────────────────────────


def test_the_vp_type_declares_every_stored_form_field(schema_sdl: str) -> None:
    vp = _block(schema_sdl, "type VirtualParticipant ")
    for field in (*FORM_FIELDS_STORED, "hasMeetingPassword"):
        assert re.search(rf"^\t{field}: ", vp, re.M), f"VirtualParticipant does not declare {field}"


def test_the_create_input_accepts_the_new_fields(schema_sdl: str) -> None:
    create = _block(schema_sdl, "input CreateVirtualParticipantInput")
    assert "\tscheduledTimeZone: String" in create
    assert "\tuseStoredZoomAccount: Boolean" in create
    # Answered by the read, never sent.
    assert "hasMeetingPassword" not in create


# ── getVirtualParticipant ───────────────────────────────────────────────────


def test_the_page_selects_every_stored_form_field_and_not_the_password() -> None:
    query = _page_query()
    selected = set(re.findall(r"^\s+(\w+)\s*$", query, re.M))
    for field in (*FORM_FIELDS_STORED, "hasMeetingPassword", "agendaSource", "scheduledFor"):
        assert field in selected, f"the Virtual Participant page does not select {field}"
    assert "meetingPassword" not in selected
    assert "userZoomSub" not in selected


def test_the_form_sends_the_new_fields() -> None:
    form = (UI_VP / "VirtualParticipantList.jsx").read_text(encoding="utf-8")
    assert "vpInput.scheduledTimeZone = timeZone;" in form
    assert "vpInput.useStoredZoomAccount = !!userZoomSub;" in form
