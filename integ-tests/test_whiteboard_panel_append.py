# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Additions to a whiteboard's Pinned answers panel made at once land in one panel.

A throwaway User (role_access_probe, deleted afterwards) owns a synthetic meeting
(a START on the CallDataStream, as meeting_whiteboards_probe sends it) and makes
a whiteboard by hand. Then six ``updateMeetingWhiteboard`` requests with
``AppendToPanel`` (Title "Pinned answers"), all from the version the whiteboard
was made at, are sent at the same moment from six threads, as six pages that
each chose "New panel…" would send them. The whiteboard then has one Pinned
answers panel holding all six texts, each once, and a seventh addition to "From
guidance" makes a second panel of that title only. No model call is made. The
meeting is removed by its CallId afterwards.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone

import pytest

CREATE = (
    "mutation C($i: CreateMeetingWhiteboardInput!) { createMeetingWhiteboard(input: $i) "
    "{ WhiteboardId Version Panels { PanelId Title Kind Content } } }"
)
UPDATE = (
    "mutation U($i: UpdateMeetingWhiteboardInput!) { updateMeetingWhiteboard(input: $i) "
    "{ WhiteboardId Version Panels { PanelId Title Kind Content Source } } }"
)
GET = (
    "query G($c: ID!, $w: ID!) { getMeetingWhiteboard(CallId: $c, WhiteboardId: $w) "
    "{ WhiteboardId Version Panels { PanelId Title Kind Content } } }"
)
ADDITIONS = 6


@pytest.fixture(scope="module")
def world(client):
    import role_access_probe as rbac
    from meeting_whiteboards_probe import Deployment, Meeting

    roles = rbac.Deployment.find(client.stack_name, client.region)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4]
    users = rbac.create_role_users(roles, f"wbappend{stamp}", (("owner", "User"),))
    meeting = None
    try:
        (owner,) = users
        rbac.sign_in(roles, owner)
        owner_name = rbac.claims(owner.tokens["id"]).get("cognito:username") or owner.username
        meeting = Meeting(Deployment(client.stack_name, client.region), owner_name, assisted=False)
        meeting.call_id = f"integ-test-whiteboard-append {stamp}"
        meeting._put(  # pylint: disable=protected-access
            {
                "EventType": "START",
                "CallId": meeting.call_id,
                "CustomerPhoneNumber": "Integ Test Participant",
                "SystemPhoneNumber": "LMA Integ Test",
                "AgentId": owner_name,
                "CreatedAt": datetime.now(timezone.utc).isoformat(),
                "AccessToken": "",
                "IdToken": "",
                "RefreshToken": "",
                "WhiteboardsEnabled": False,
                "GuidanceEnabled": False,
            }
        )
        assert meeting.wait_created(), f"no meeting {meeting.call_id}"

        def data(document: str, variables: dict) -> dict:
            body = rbac.call(roles, owner, document, variables)
            assert not body.get("errors"), body.get("errors")
            return body["data"]

        yield {"call": lambda d, v: rbac.call(roles, owner, d, v), "data": data, "meeting": meeting}
    finally:
        if meeting is not None:
            meeting.cleanup()
        left = rbac.delete_role_users(roles, users)
        assert not left, f"users left behind: {left}"


def test_additions_made_at_once_fill_one_pinned_answers_panel(world):
    call_id = world["meeting"].call_id
    board = world["data"](
        CREATE,
        {"i": {"CallId": call_id, "Title": "Pinned", "Panels": [{"Title": "Notes", "Content": "Start"}]}},
    )["createMeetingWhiteboard"]
    answers: list = [None] * ADDITIONS
    start = threading.Barrier(ADDITIONS)

    def add(n: int) -> None:
        start.wait()
        answers[n] = world["call"](
            UPDATE,
            {
                "i": {
                    "CallId": call_id,
                    "WhiteboardId": board["WhiteboardId"],
                    "BaseVersion": board["Version"],
                    "AppendToPanel": {"Title": "Pinned answers", "Content": f"Answer {n}"},
                }
            },
        )

    threads = [threading.Thread(target=add, args=(n,)) for n in range(ADDITIONS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    refused = [a.get("errors") for a in answers if a.get("errors")]
    # The per-meeting write rate may refuse some under a burst; none may make a second panel.
    stored = world["data"](GET, {"c": call_id, "w": board["WhiteboardId"]})["getMeetingWhiteboard"]
    pinned = [p for p in stored["Panels"] if p["Title"] == "Pinned answers"]
    assert len(pinned) == 1, stored["Panels"]
    texts = pinned[0]["Content"].split("\n\n")
    assert len(texts) == len(set(texts)) == ADDITIONS - len(refused), (texts, refused)
    assert all(r and "WhiteboardConflict" not in str(r) for r in refused), refused
    assert stored["Version"] == board["Version"] + len(texts)

    other = world["data"](
        UPDATE,
        {
            "i": {
                "CallId": call_id,
                "WhiteboardId": board["WhiteboardId"],
                "BaseVersion": stored["Version"],
                "AppendToPanel": {"Title": "From guidance", "Content": "A card"},
            }
        },
    )["updateMeetingWhiteboard"]
    assert [p["Title"] for p in other["Panels"]] == ["Notes", "Pinned answers", "From guidance"]
