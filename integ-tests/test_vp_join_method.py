# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A Virtual Participant's join method reaches the meeting page, end to end.

See docs/teams-acs-sdk.md#which-method-joined for the behaviour asserted. No
meeting is needed: the Virtual Participant here is scheduled a day ahead, so it
never launches, and is cancelled in the test's teardown.

``test_the_meeting_page_reads_the_join_method``
    A join method written to a Virtual Participant's record with
    updateVirtualParticipant, as the Virtual Participant writes it after
    admission (``browser:acs-refused:<subCode>`` after a fallback), is returned
    by listVirtualParticipants as the meeting page asks for it, the query in
    lma-ai-stack/source/ui/src/graphql/queries/virtualParticipantQueries.js.
    The unit tests mock AppSync, so only a deployed stack shows that the
    resolver returns the field to that query.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from lma_sdk import LMAClient
from lma_sdk.exceptions import LMAError

OWNER = "integ-test@lma.aws"
STALE_MEETING_ID = "0000000000"
FALLBACK = "browser:acs-refused:5723"
UI_QUERIES = (
    Path(__file__).resolve().parents[1]
    / "lma-ai-stack/source/ui/src/graphql/queries/virtualParticipantQueries.js"
)

CREATE_VP = """
mutation CreateVirtualParticipant($input: CreateVirtualParticipantInput!) {
  createVirtualParticipant(input: $input) { id status }
}
"""
SET_JOIN_METHOD = """
mutation UpdateVirtualParticipant($input: UpdateVirtualParticipantInput!) {
  updateVirtualParticipant(input: $input) { id joinMethod }
}
"""


def _meeting_page_list_query() -> str:
    """The meeting page's listVirtualParticipants document, as the UI sends it."""
    text = UI_QUERIES.read_text(encoding="utf-8")
    match = re.search(r"export const listVirtualParticipants = /\* GraphQL \*/ `([^`]*)`", text)
    assert match, f"listVirtualParticipants not found in {UI_QUERIES}"
    return match.group(1)


def _end(client: LMAClient, vp_id: str | None) -> None:
    if not vp_id:
        return
    for attempt in range(3):
        try:
            client.vp.end(vp_id, reason="integ-test VP join method: cancelled before launch")
            return
        except LMAError as err:
            print(f"ending Virtual Participant {vp_id} failed (attempt {attempt + 1}): {err}")
            time.sleep(5)
    pytest.fail(
        f"could not end Virtual Participant {vp_id}; end it on the Virtual Participants page"
    )


def test_the_meeting_page_reads_the_join_method(client: LMAClient) -> None:
    query = _meeting_page_list_query()
    assert "joinMethod" in query, "the meeting page's query selects the join method"
    vp_id = None
    try:
        vp_id = client.appsync.graphql(
            CREATE_VP,
            {
                "input": {
                    "meetingName": "integ-test (VP join method, never launched)",
                    "meetingPlatform": "TEAMS",
                    "meetingId": STALE_MEETING_ID,
                    "owner": OWNER,
                    "status": "SCHEDULED",
                    "isScheduled": True,
                    "meetingTime": int(time.time()) + 24 * 3600,
                }
            },
        )["createVirtualParticipant"]["id"]
        written = client.appsync.graphql(
            SET_JOIN_METHOD, {"input": {"id": vp_id, "joinMethod": FALLBACK}}
        )
        assert written["updateVirtualParticipant"]["joinMethod"] == FALLBACK

        rows = client.appsync.graphql(query)["listVirtualParticipants"] or []
        row = next((r for r in rows if r and r.get("id") == vp_id), None)
        assert row is not None, "the scheduled Virtual Participant is listed"
        assert row["joinMethod"] == FALLBACK, row
    finally:
        _end(client, vp_id)
