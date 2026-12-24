# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's API grant, asserted from the template (no AWS).

Every ``execute-api:Invoke`` resource the meeting assistant's role names is one
field of the IAM route of this deployment's own REST API (``LMARestApiId``,
which ``lma-main.yaml`` fills from the AI stack's output; held by
``test_api_iam_grants.py``). The fields are listed one by one, and none of them
deletes anything.
"""

from __future__ import annotations

import json

import test_api_iam_grants as grants

KEY = ("meetingassist", "StrandsMeetingAssistFunctionRole")
PINNED = json.loads(grants.FIXTURE.read_text(encoding="utf-8"))[":".join(KEY)]["allowed"]


def _resources() -> list[str]:
    template = grants._load(grants.TEMPLATES[KEY[0]])
    resource = template["Resources"][KEY[1]]
    return [
        r
        for statement in grants._statements(resource, "execute-api:Invoke")
        for r in grants._resource_strings(statement)
    ]


def test_every_api_resource_is_one_field_of_the_stacks_own_api() -> None:
    resources = _resources()
    assert resources, "the meeting assistant needs API access to stream its answers"
    fields = [grants.IAM_ROUTE.match(r).group("field") for r in resources]
    assert "*" not in fields
    assert "addChatToken" in fields
    assert len(fields) == len(set(fields))


def test_the_whiteboard_fields_granted_never_delete() -> None:
    assert {
        "listMeetingWhiteboards",
        "getMeetingWhiteboard",
        "createMeetingWhiteboard",
        "updateMeetingWhiteboard",
    } <= set(PINNED)
    assert not [field for field in PINNED if field.lower().startswith("delete")]


