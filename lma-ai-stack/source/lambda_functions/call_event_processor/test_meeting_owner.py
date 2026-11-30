# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The user a START event creates its meeting for (pure.meeting_owner).

The order is the event's ``Owner`` (set by the WebSocket transcriber from the
caller it verified), then a verified access token's username, then ``AgentId``
(the Virtual Participant and upload paths, which send no token). The token
check is a stub here; get_owner_from_jwt is the real one.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pure import SYSTEM_OWNER, meeting_owner  # noqa: E402

TOKENS = {"ana-token": "ana", "bob-token": "bob"}


class TokenCheck:
    """Verifies the stub tokens above, and records what it was asked."""

    def __init__(self):
        self.calls = []

    def __call__(self, token):
        self.calls.append(token)
        return TOKENS.get(token) if isinstance(token, str) else None


def test_owner_field_takes_precedence_over_token_and_agent_id():
    check = TokenCheck()
    message = {"Owner": "ana", "AccessToken": "bob-token", "AgentId": "carol"}
    assert meeting_owner(message, check) == "ana"
    # A meeting the transcriber named an owner for does not depend on the token.
    assert check.calls == []


def test_verified_token_user_is_owner_when_event_names_no_owner():
    for owner in (None, ""):
        message = {"AccessToken": "bob-token", "AgentId": "carol"}
        if owner is not None:
            message["Owner"] = owner
        assert meeting_owner(message, TokenCheck()) == "bob"


def test_agent_id_is_owner_only_without_owner_or_verified_token():
    # The Virtual Participant's START: no token, AgentId is the user it acts for.
    assert meeting_owner({"AccessToken": "", "AgentId": "dave"}, TokenCheck()) == "dave"
    assert meeting_owner({"AgentId": "dave"}, TokenCheck()) == "dave"
    # A token that does not verify does not name the owner.
    assert (
        meeting_owner({"AccessToken": "not-a-valid-token", "AgentId": "dave"}, TokenCheck())
        == "dave"
    )


@pytest.mark.parametrize("message", [{}, {"AgentId": ""}, {"AgentId": None}, {"Owner": None}])
def test_start_naming_nobody_is_owned_by_the_system_user(message):
    assert meeting_owner(message, TokenCheck()) == SYSTEM_OWNER


def test_owner_that_is_not_a_string_is_not_used():
    message = {"Owner": ["ana"], "AccessToken": "bob-token"}
    assert meeting_owner(message, TokenCheck()) == "bob"
