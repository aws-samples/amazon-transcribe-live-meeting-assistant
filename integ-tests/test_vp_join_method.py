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

The meeting page sends that query as its signed-in owner, and the list answers a
caller who is not an Admin with the rows it owns or that are shared with it. A
request signed with IAM credentials carries no Cognito groups, so the list
answers it the same way, matching each row's Owner against the IAM caller's
username. The Virtual Participant is therefore created without an ``owner`` in
its input, so that the create resolver records the IAM caller as its owner, and
the list returns it to the same caller, as it returns the meeting page's VP to
the user who owns it.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from lma_sdk import LMAClient
from lma_sdk.exceptions import LMAError

STALE_MEETING_ID = "0000000000"
FALLBACK = "browser:acs-refused:5723"
LIST_ATTEMPTS = 4
LIST_RETRY_SECONDS = 3
UI_QUERIES = (
    Path(__file__).resolve().parents[1]
    / "lma-ai-stack/source/ui/src/graphql/queries/virtualParticipantQueries.js"
)

CREATE_VP = """
mutation CreateVirtualParticipant($input: CreateVirtualParticipantInput!) {
  createVirtualParticipant(input: $input) { id status Owner }
}
"""
GET_VP = """
query GetVirtualParticipant($id: ID!) {
  getVirtualParticipant(id: $id) { id joinMethod }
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
        created = client.appsync.graphql(
            CREATE_VP,
            {
                "input": {
                    "meetingName": "integ-test (VP join method, never launched)",
                    "meetingPlatform": "TEAMS",
                    "meetingId": STALE_MEETING_ID,
                    "status": "SCHEDULED",
                    "isScheduled": True,
                    "meetingTime": int(time.time()) + 24 * 3600,
                }
            },
        )["createVirtualParticipant"]
        vp_id = created["id"]
        assert created.get("Owner"), f"createVirtualParticipant recorded no Owner for {vp_id}"
        written = client.appsync.graphql(
            SET_JOIN_METHOD, {"input": {"id": vp_id, "joinMethod": FALLBACK}}
        )
        assert written["updateVirtualParticipant"]["joinMethod"] == FALLBACK, written

        stored = client.appsync.graphql(GET_VP, {"id": vp_id})["getVirtualParticipant"]
        assert stored and stored.get("joinMethod") == FALLBACK, (
            f"getVirtualParticipant({vp_id}) does not return the join method just written: {stored}"
        )

        # The list is a Scan, which reads eventually consistently, so a row just
        # written may be missing from the first answer: ask a few times.
        row, rows = None, []
        for attempt in range(LIST_ATTEMPTS):
            if attempt:
                time.sleep(LIST_RETRY_SECONDS)
            rows = [r for r in client.appsync.graphql(query)["listVirtualParticipants"] or [] if r]
            row = next((r for r in rows if r.get("id") == vp_id), None)
            if row is not None and row.get("joinMethod") == FALLBACK:
                break
        assert row is not None, (
            f"the meeting page's listVirtualParticipants query does not return Virtual"
            f" Participant {vp_id} to the IAM caller recorded as its owner after"
            f" {LIST_ATTEMPTS} attempts {LIST_RETRY_SECONDS}s apart; the last returned"
            f" {len(rows)} rows. getVirtualParticipant returns the row, so the list"
            f" resolver's owner filter or its single Scan page left it out"
        )
        assert row.get("joinMethod") == FALLBACK, (
            f"the meeting page's listVirtualParticipants query returns Virtual Participant"
            f" {vp_id} with joinMethod {row.get('joinMethod')!r}, not {FALLBACK!r}: {row}"
        )
    finally:
        _end(client, vp_id)
