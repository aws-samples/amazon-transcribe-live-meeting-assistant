# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The attributes a signed-in user may write through each of the user pool's app clients (no AWS).

An account's ``name`` counts towards recognising the person among a meeting's
attendees (docs/meeting-consent.md#the-match-is-by-display-name), so it is set
by an Admin: through LMA's user management or the user pool itself. Every app
client the stacks create names its ``WriteAttributes``, without ``name``. A
client that names none may write every attribute, so a client without the
list, or a new client, fails here.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ai_stack_templates import flattened, load

REPO_ROOT = Path(__file__).resolve().parents[2]
COGNITO = REPO_ROOT / "lma-cognito-stack" / "deployment" / "lma-cognito-stack.yaml"

#: The standard attributes a user keeps writing for themselves.
SELF_WRITTEN = {
    "address",
    "birthdate",
    "email",
    "family_name",
    "gender",
    "given_name",
    "locale",
    "middle_name",
    "nickname",
    "phone_number",
    "picture",
    "preferred_username",
    "profile",
    "updated_at",
    "website",
    "zoneinfo",
}


def _clients() -> dict[str, dict]:
    found = {}
    for source, template in (("cognito", load(COGNITO)), ("ai", flattened())):
        for name, resource in (template.get("Resources") or {}).items():
            if resource.get("Type") == "AWS::Cognito::UserPoolClient":
                found[f"{source}:{name}"] = resource.get("Properties") or {}
    return found


CLIENTS = _clients()


def test_the_app_clients_are_the_ones_checked() -> None:
    assert set(CLIENTS) == {"cognito:UserPoolClient", "ai:MCPServerExternalAppClient"}


@pytest.mark.parametrize("client", sorted(CLIENTS))
def test_no_app_client_lets_a_user_write_their_own_name(client: str) -> None:
    written = CLIENTS[client].get("WriteAttributes")
    assert written, f"{client} names no WriteAttributes, so every attribute is writable"
    assert "name" not in written
    assert set(written) == SELF_WRITTEN
