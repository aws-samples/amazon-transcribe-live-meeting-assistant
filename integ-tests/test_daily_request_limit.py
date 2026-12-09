# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The per-caller daily request limit and the asker on metering records, on a deployed stack.

See docs/meeting-assistant.md#daily-request-limit and
docs/meeting-cost-estimate.md#cost-by-person for the behaviour asserted.

Two throwaway accounts, a User and an Admin, are created with a permanent
password and no invitation message and signed in through SRP as the web UI
signs in. The User owns a throwaway meeting with one transcript segment. The
limits are read from the deployment's Meeting Assistant section and never
changed: the User's count for today is written directly, as the four counting
functions write it, to put them at the limit. Then:

``test_a_user_at_the_daily_limit_is_refused_each_counted_request``
    At the limit, sendChatMessage, regenerateCallSummary and deriveCallAgenda
    are each refused with the time the count starts again (00:00 UTC), and the
    count does not move.
``test_a_question_under_the_limit_is_counted_and_metered_for_the_asker``
    Below it, a question is accepted and counted once; once the meeting
    assistant has answered, its MeetingAssistant metering record names the User
    (RequestedBy) and getCallCost lists the User in RequesterTotals. The part
    after the count skips where the deployment has no meeting assistant.
``test_an_admins_question_is_not_counted_when_admins_have_no_limit``
    With dailyRequestsPerAdmin at 0 (the shipped value), an Admin's question
    leaves no count. Skipped where the deployment sets an Admin limit.

The whole module skips where dailyRequestsPerUser is 0 (no limit). The
accounts, their counts, the meeting and its records are deleted afterwards,
also when a test fails.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest
import role_access_probe as rbac
import security_access_probe as probe

pytest.importorskip("pycognito")

ACCOUNTS = (("limit-user", "User"), ("limit-admin", "Admin"))
ANSWER_SECONDS = 180

SEND = (
    "mutation ($input: SendChatMessageInput!) { sendChatMessage(input: $input) "
    "{ MessageId Status Requester } }"
)
REGENERATE = (
    "mutation ($input: RegenerateCallSummaryInput!) { regenerateCallSummary(input: $input) "
    "{ Success Message } }"
)
DERIVE = (
    "mutation ($input: DeriveCallAgendaInput!) { deriveCallAgenda(input: $input) "
    "{ Success Message Derived } }"
)
COST = (
    "query ($c: ID!) { getCallCost(CallId: $c) { TotalCost RequesterTotals "
    "{ Requester Cost RecordCount } } }"
)


def _limits_module():
    from meeting_consent_probe import _lma_config  # pylint: disable=import-outside-toplevel

    _lma_config()  # puts the configuration layer on sys.path
    import lma_request_limits  # pylint: disable=import-outside-toplevel

    return lma_request_limits


limits = _limits_module()


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    return rbac.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def configured(client) -> dict:
    """The deployment's Meeting Assistant section as the functions resolve it."""
    from meeting_consent_probe import (  # pylint: disable=import-outside-toplevel
        ConsentSettingsOverride,
        Stack,
    )

    section = ConsentSettingsOverride(
        Stack.find(client.stack_name, client.region), section=limits.SECTION
    ).resolved()
    user_limit = section.get(limits.USER_SETTING, limits.DEFAULT_USER_LIMIT)
    if not user_limit:
        pytest.skip(f"{limits.USER_SETTING} is 0 on this deployment: there is no limit to test")
    return {
        "user": int(user_limit),
        "admin": int(section.get(limits.ADMIN_SETTING, limits.DEFAULT_ADMIN_LIMIT) or 0),
    }


@pytest.fixture(scope="module")
def ddb(deployment):
    return deployment.session.client("dynamodb")


@pytest.fixture(scope="module")
def table(deployment) -> str:
    return deployment.ai_resources["EventSourcingTable"]


@pytest.fixture(scope="module")
def accounts(deployment: rbac.Deployment, ddb, table):
    probe.sweep_stale_accounts(deployment)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, stamp, ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        for user in made:
            _delete_counts(ddb, table, user.username)
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def meeting(deployment: rbac.Deployment, accounts):
    created = probe.Meeting(deployment, accounts["limit-user"])
    try:
        created.create()
        created.seed()
        yield created
    finally:
        created.cleanup()


def _key(username: str) -> dict:
    return limits.count_key(username, limits.day_of(time.time()))


def _count(ddb, table: str, username: str) -> int | None:
    item = ddb.get_item(TableName=table, Key=_key(username), ConsistentRead=True).get("Item")
    return int(item[limits.COUNT_ATTRIBUTE]["N"]) if item else None


def _set_count(ddb, table: str, username: str, count: int) -> None:
    ddb.put_item(
        TableName=table,
        Item={
            **_key(username),
            limits.COUNT_ATTRIBUTE: {"N": str(count)},
            "ExpiresAfter": {"N": str(int(time.time()) + limits.KEEP_SECONDS)},
        },
    )


def _delete_counts(ddb, table: str, username: str) -> None:
    """Every day's count of the user's, by its partition and sort key prefix."""
    for item in ddb.query(
        TableName=table,
        KeyConditionExpression="PK = :pk AND begins_with(SK, :sk)",
        ExpressionAttributeValues={
            ":pk": {"S": f"{limits.PK_PREFIX}{username}"},
            ":sk": {"S": limits.SK_PREFIX},
        },
        ProjectionExpression="PK, SK",
    ).get("Items", []):
        ddb.delete_item(TableName=table, Key={"PK": item["PK"], "SK": item["SK"]})


def _ask(deployment, user, call_id: str) -> tuple[dict, str]:
    status, body = probe.as_user(
        deployment, user, SEND, {"input": {"CallId": call_id, "Message": "In one sentence, what is this?"}}
    )
    sent = ((body or {}).get("data") or {}).get("sendChatMessage") or {}
    # The whole message: probe.error_text cuts each one short.
    errors = "; ".join(str(e.get("message")) for e in (body or {}).get("errors") or [])
    return sent, "" if sent.get("MessageId") else f"HTTP {status} {errors}"


def _result(body: dict, field: str) -> dict:
    return ((body or {}).get("data") or {}).get(field) or {}


def test_a_user_at_the_daily_limit_is_refused_each_counted_request(
    deployment, configured, accounts, meeting, ddb, table
) -> None:
    user = accounts["limit-user"]
    _set_count(ddb, table, user.username, configured["user"])
    try:
        sent, refusal = _ask(deployment, user, meeting.call_id)
        assert not sent.get("MessageId"), f"a question past the limit was accepted: {sent}"
        _, regenerated = probe.as_user(deployment, user, REGENERATE, {"input": {"CallId": meeting.call_id}})
        _, derived = probe.as_user(deployment, user, DERIVE, {"input": {"CallId": meeting.call_id}})
        outcomes = {
            "sendChatMessage": refusal,
            "regenerateCallSummary": str(_result(regenerated, "regenerateCallSummary")),
            "deriveCallAgenda": str(_result(derived, "deriveCallAgenda")),
        }
        print(f"limit {configured['user']}: {outcomes}")
        unexplained = {name: text for name, text in outcomes.items() if "00:00 UTC" not in text}
        assert not unexplained, f"a request past the limit was not refused with the reset time: {unexplained}"
        assert _result(regenerated, "regenerateCallSummary").get("Success") is False
        assert _result(derived, "deriveCallAgenda").get("Success") is False
        assert _count(ddb, table, user.username) == configured["user"], "a refused request was counted"
    finally:
        _delete_counts(ddb, table, user.username)


def _answer_record(ddb, table: str, call_id: str, username: str) -> dict | None:
    items = ddb.query(
        TableName=table,
        KeyConditionExpression="PK = :pk AND begins_with(SK, :sk)",
        ExpressionAttributeValues={":pk": {"S": f"mtr#{call_id}"}, ":sk": {"S": "MeetingAssistant#"}},
        ConsistentRead=True,
    ).get("Items", [])
    return next((i for i in items if (i.get("RequestedBy") or {}).get("S") == username), None)


def test_a_question_under_the_limit_is_counted_and_metered_for_the_asker(
    deployment, configured, accounts, meeting, ddb, table
) -> None:
    user = accounts["limit-user"]
    _delete_counts(ddb, table, user.username)
    sent, refusal = _ask(deployment, user, meeting.call_id)
    if refusal and "not configured" in refusal:
        pytest.skip(f"the meeting assistant is not deployed here: {refusal}")
    assert sent.get("MessageId"), f"a question under the limit was refused: {refusal}"
    assert _count(ddb, table, user.username) == 1, "the question was not counted once"

    record = None
    deadline = time.monotonic() + ANSWER_SECONDS
    while time.monotonic() < deadline and record is None:
        record = _answer_record(ddb, table, meeting.call_id, user.username)
        if record is None:
            time.sleep(5)
    assert record is not None, (
        f"no MeetingAssistant metering record naming {user.username} within {ANSWER_SECONDS}s"
    )
    print(f"metered: {record['Service']['S']} {record['Usage']['M']}")

    status, body = probe.as_user(deployment, user, COST, {"c": meeting.call_id})
    cost = _result(body, "getCallCost")
    named = {t["Requester"]: t for t in cost.get("RequesterTotals") or []}
    assert user.username in named, f"getCallCost did not list the asker: HTTP {status} {cost}"
    assert named[user.username]["RecordCount"] >= 1
    print(f"cost: total {cost.get('TotalCost')}, by person {cost.get('RequesterTotals')}")


def test_an_admins_question_is_not_counted_when_admins_have_no_limit(
    deployment, configured, accounts, meeting, ddb, table
) -> None:
    if configured["admin"]:
        pytest.skip(f"{limits.ADMIN_SETTING} is {configured['admin']} on this deployment")
    admin = accounts["limit-admin"]
    sent, refusal = _ask(deployment, admin, meeting.call_id)
    if refusal and "not configured" in refusal:
        pytest.skip(f"the meeting assistant is not deployed here: {refusal}")
    assert sent.get("MessageId"), f"an Admin's question was refused: {refusal}"
    assert _count(ddb, table, admin.username) is None, "an Admin's question was counted"
