# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An Admin's change to an account names the Admin who made it, on a deployed stack.

See docs/user-management.md#who-made-each-change for the behaviour asserted.

Default run (no live meeting needed, under a minute, self-cleaning). Two
throwaway users are created with a permanent password and no invitation
message: an Admin, who signs in through SRP as the web UI does, and a
Participant. Then:

``test_an_admins_changes_to_an_account_are_kept_naming_the_admin``
    The Admin sets the Participant's display name (setUserAccountNames) and
    moves them to the User role (setUserRole). The meetings table then holds an
    audit entry for each, under ``admaudit#<YYYY-MM>``: ``user.set_names`` and
    ``user.set_role``, each naming the Admin's address as ``Actor`` and the
    Participant as ``Target``, the role change with ``from`` Participant and
    ``to`` User, and each with an ``ExpiresAfter`` within the meeting records'
    retention of now. The display name itself is in neither entry.

``test_an_mcp_servers_oauth_sign_in_keeps_who_started_it_and_records_nothing_until_it_completes``
    The Admin starts an MCP server OAuth sign-in (initOAuthFlow) for a server id
    no deployment uses, with endpoints under ``example.invalid``. The sign-in's
    state record then names the Admin as ``InitiatedBy``. A callback
    (handleOAuthCallback) with a code no provider issued fails at the token
    exchange, and neither call leaves an audit entry for the server. A completed
    sign-in needs a real OAuth provider, so the entry it writes
    (``mcp_server.oauth_sign_in``) is covered by the OAuthManager unit tests;
    this checks that the deployed function has the audit module and records the
    starter from the verified token. Skipped when the account is at its MCP
    server limit, which refuses a sign-in for a new server.

Teardown deletes the audit entries it found, the Participant's names and their
search entries by their keys, the sign-in's state record, and both users. Needs
pycognito and graphql-core (requirements.txt).
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

import pytest
import role_access_probe as probe
from live_meeting import wait_for

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

AUDIT_PREFIX = "admaudit#"
ENTRY_TIMEOUT_S = 30.0
SET_USER_NAMES = (
    "mutation Set($input: SetUserAccountNamesInput!) { setUserAccountNames(input: $input) { username displayName } }"
)
SET_USER_ROLE = "mutation Role($input: SetUserRoleInput!) { setUserRole(input: $input) { username role } }"


def _data(response: dict, field: str) -> dict:
    assert not response.get("errors"), response.get("errors")
    return (response.get("data") or {})[field]


def _key(name: str) -> str:
    """A name as the search entries key it (lma_consent.rules.normalize_name, near enough here)."""
    return re.sub(r"\s+", " ", name.casefold()).strip()


def _months(start: datetime) -> list[str]:
    """The partitions an entry written from ``start`` until now can be in."""
    now = datetime.now(timezone.utc)
    return sorted({start.strftime("%Y-%m"), now.strftime("%Y-%m")})


def _entries_for(ddb, table: str, months: list[str], target: str) -> list[dict]:
    found: list[dict] = []
    for month in months:
        kwargs = {
            "TableName": table,
            "KeyConditionExpression": "PK = :pk",
            "FilterExpression": "Target = :target",
            "ExpressionAttributeValues": {":pk": {"S": AUDIT_PREFIX + month}, ":target": {"S": target}},
        }
        while True:
            page = ddb.query(**kwargs)
            found.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return found


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")


@pytest.fixture(scope="module")
def started() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def users(deployment, stamp, started):
    accounts = (("admin", "Admin"), ("member", "Participant"))
    made = probe.create_role_users(deployment, f"audit-{stamp}", accounts)
    admin, member = made
    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    try:
        probe.sign_in(deployment, admin)
        yield {"admin": admin, "member": member, "display": f"Integ Audit {stamp}"}
    finally:
        for item in _entries_for(ddb, table, _months(started), member.username):
            ddb.delete_item(TableName=table, Key={"PK": item["PK"], "SK": item["SK"]})
        ddb.delete_item(
            TableName=table, Key={"PK": {"S": f"pmc#{member.username.casefold()}"}, "SK": {"S": "account-names"}}
        )
        key = _key(f"Integ Audit {stamp}")
        ddb.delete_item(
            TableName=table,
            Key={"PK": {"S": f"acn#{key[:3]}"}, "SK": {"S": f"{key}\t{member.username.casefold()}"}},
        )
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def test_an_admins_changes_to_an_account_are_kept_naming_the_admin(deployment, users, started) -> None:
    admin, member = users["admin"], users["member"]
    named = _data(
        probe.call(
            deployment,
            admin,
            SET_USER_NAMES,
            {"input": {"username": member.username, "displayName": users["display"]}},
        ),
        "setUserAccountNames",
    )
    assert named["displayName"] == users["display"]
    moved = _data(
        probe.call(deployment, admin, SET_USER_ROLE, {"input": {"username": member.username, "role": "User"}}),
        "setUserRole",
    )
    assert moved["role"] == "User"

    ddb = deployment.session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]

    def both():
        found = _entries_for(ddb, table, _months(started), member.username)
        return found if {i["Action"]["S"] for i in found} >= {"user.set_names", "user.set_role"} else None

    entries = wait_for(both, timeout=ENTRY_TIMEOUT_S, interval=2.0)
    assert entries, f"no audit entries for {member.username} within {ENTRY_TIMEOUT_S:.0f}s"
    by_action = {i["Action"]["S"]: i for i in entries}
    actor = probe.claims(admin.tokens["id"]).get("email") or admin.username
    for action in ("user.set_names", "user.set_role"):
        entry = by_action[action]
        assert entry["Actor"]["S"] == actor, entry
        assert entry["Target"]["S"] == member.username, entry
        assert entry["PK"]["S"].startswith(AUDIT_PREFIX)
        at = datetime.strptime(entry["At"]["S"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        assert started - timedelta(minutes=1) <= at <= datetime.now(timezone.utc) + timedelta(minutes=1)
        assert int(entry["ExpiresAfter"]["N"]) > time.time(), entry
        assert users["display"] not in str(entry)
    details = by_action["user.set_role"]["Details"]["M"]
    assert (details["from"]["S"], details["to"]["S"]) == ("Participant", "User")


INIT_OAUTH_FLOW = (
    "mutation Init($input: InitOAuthFlowInput!) { initOAuthFlow(input: $input) "
    "{ authorizationUrl state success error } }"
)
OAUTH_CALLBACK = (
    "mutation Callback($input: OAuthCallbackInput!) { handleOAuthCallback(input: $input) "
    "{ success serverId error } }"
)
#: How long to wait, after the callback, for an entry that must not appear. The
#: function writes an entry before it answers, so one would already be there;
#: the wait only allows for a read that lags the write.
NO_ENTRY_WAIT_S = 10.0


def test_an_mcp_servers_oauth_sign_in_keeps_who_started_it_and_records_nothing_until_it_completes(
    deployment, users, stamp, started
) -> None:
    admin = users["admin"]
    server_id = f"integ-audit-oauth-{stamp}"
    ddb = deployment.session.client("dynamodb")
    events = deployment.ai_resources["EventSourcingTable"]
    state_table = deployment.ai_resources["OAuthStateTable"]
    state = ""
    try:
        begun = _data(
            probe.call(
                deployment,
                admin,
                INIT_OAUTH_FLOW,
                {
                    "input": {
                        "serverId": server_id,
                        "provider": "custom",
                        "clientId": f"integ-client-{stamp}",
                        "authorizationUrl": "https://authorize.example.invalid/authorize",
                        "tokenUrl": "https://token.example.invalid/token",
                        "codeChallenge": f"integ-challenge-{stamp}",
                        "serverName": f"Integ Audit OAuth {stamp}",
                    }
                },
            ),
            "initOAuthFlow",
        )
        if begun.get("success") is False and "Maximum" in (begun.get("error") or ""):
            pytest.skip(f"the account is at its MCP server limit: {begun['error']}")
        assert begun.get("authorizationUrl"), begun
        state = begun["state"]
        row = ddb.get_item(TableName=state_table, Key={"State": {"S": state}}).get("Item") or {}
        actor = probe.claims(admin.tokens["id"]).get("email") or admin.username
        assert row.get("InitiatedBy") == {"S": actor}, row

        answered = _data(
            probe.call(
                deployment,
                admin,
                OAUTH_CALLBACK,
                {"input": {"code": f"integ-code-{stamp}", "state": state, "codeVerifier": "v" * 43}},
            ),
            "handleOAuthCallback",
        )
        assert answered.get("success") is False, answered

        time.sleep(NO_ENTRY_WAIT_S)
        assert _entries_for(ddb, events, _months(started), server_id) == []
    finally:
        if state:
            ddb.delete_item(TableName=state_table, Key={"State": {"S": state}})
        for item in _entries_for(ddb, events, _months(started), server_id):
            ddb.delete_item(TableName=events, Key={"PK": item["PK"], "SK": item["SK"]})
