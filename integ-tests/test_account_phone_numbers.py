# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Phone numbers kept with an account's names, matched to a phone label, on a deployed stack.

See docs/meeting-consent.md#attendees-who-join-by-phone for the behaviour asserted.

Default run (no live meeting or Virtual Participant needed, a few minutes,
self-cleaning). Four throwaway users are created with a permanent password and
no invitation message, and signed in through SRP as the web UI signs in: an
Admin, a User who owns the meeting, and two Participants (Ana and Bo) on its
participant list by address only. The numbers are fictional (555-01xx) and
share their first seven digits.

``test_a_person_keeps_phone_numbers_that_wait_for_an_admin``
    Ana keeps a number on My consents (updateMyAccountNames), normalised to
    its digits with the country code and waiting for confirmation
    (``UnconfirmedPhoneNumbers``); a number without a country code is refused;
    the Admin sets Bo's (setUserAccountNames), confirmed at once, and sees
    Ana's in listUsers, not confirmed; names saved without numbers keep them.
``test_an_attendee_shown_by_a_phone_label_is_matched_by_a_confirmed_number``
    What a Virtual Participant does, without one: the runner's assumed role
    starts the meeting's consent (opt-in), records the notice and lists the
    attendees (setMeetingConsentParticipants, the call the Virtual Participant
    makes). Ana and Bo give a consent for the meeting. A Zoom-style label of
    Ana's number (``<first 4 digits>****<last 3> (Guest)``) is not matched
    while her number waits; once the Admin confirms it (Confirm names), a
    label showing only the digits both numbers share matches nobody, and the
    Zoom-style label is recorded as consented under Ana's consent with
    ``MatchedNameSource`` ``phone_number`` and ``MatchedPhoneNumber`` the
    number masked but for its last three digits; the full number and the
    address are nowhere on the record. Skipped unless the runner's credentials
    are an assumed role, which the consent API treats as a backend role, or
    where Meeting Consent › Allow consent given in advance is off.

Teardown clears each user's names and numbers, deletes the users, their
consents and names by their keys, and the meeting's record and list row. Needs
pycognito and graphql-core (requirements.txt). No environment variable beyond
the suite's own (the stack name and Region).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import meeting_cleanup
import pytest
import role_access_probe as probe
from live_meeting import read_meeting, wait_for

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

MEETING_RECORD_TIMEOUT_S = 90.0

# Fictional numbers, the same first seven digits.
ANA_NUMBER = "12025550123"
BO_NUMBER = "12025550143"

NAMES = "DisplayName ShortNames UnconfirmedNames PhoneNumbers UnconfirmedPhoneNumbers"
UPDATE_MY_NAMES = (
    "mutation Names($input: UpdateMyAccountNamesInput!) { updateMyAccountNames(input: $input) { %s } }"
    % NAMES
)
SET_USER_NAMES = (
    "mutation Set($input: SetUserAccountNamesInput!) { setUserAccountNames(input: $input) "
    "{ username displayName shortNames unconfirmedNames phoneNumbers unconfirmedPhoneNumbers } }"
)
LIST_USERS = "query Users { listUsers { users { username phoneNumbers unconfirmedPhoneNumbers } } }"
INVITATION = (
    "query Invitation($CallId: ID) { getAdvanceConsentInvitation(CallId: $CallId) "
    "{ Listed Enabled NoticeHash } }"
)
GIVE = (
    "mutation Give($input: GiveAdvanceConsentInput!) "
    "{ giveAdvanceConsent(input: $input) { ConsentId Status } }"
)
CONSENT_FIELDS = (
    "Mode Status CaptureAllowed "
    "Events { ParticipantName Decision Source "
    "PreMeeting { ConsentId MatchBasis MatchedNameSource MatchedPhoneNumber ListedName } }"
)
START_CONSENT = (
    "mutation Start($input: StartMeetingConsentInput!) { startMeetingConsent(input: $input) "
    "{ Consent { %s } } }" % CONSENT_FIELDS
)
RECORD_NOTICE = (
    "mutation Notice($input: RecordMeetingConsentNoticeInput!) "
    "{ recordMeetingConsentNotice(input: $input) { Consent { %s } } }" % CONSENT_FIELDS
)
LIST_PRESENT = (
    "mutation Present($input: SetMeetingConsentParticipantsInput!) "
    "{ setMeetingConsentParticipants(input: $input) { Consent { %s } } }"
    % CONSENT_FIELDS
)


def _data(response: dict, field: str) -> Any:
    assert not response.get("errors"), response.get("errors")
    return (response.get("data") or {})[field]


def _errors(response: dict) -> str:
    return " ".join(e.get("message", "") for e in response.get("errors") or [])


def zoom_label(digits: str) -> str:
    """The label Zoom shows a caller: the first four digits, masks, the last three, a role."""
    return f"{digits[:4]}{'*' * (len(digits) - 7)}{digits[-3:]} (Guest)"


def masked(digits: str) -> str:
    return "*" * (len(digits) - 3) + digits[-3:]


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")


def _delete_partition(ddb, table: str, pk: str) -> None:
    for item in ddb.query(
        TableName=table,
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": {"S": pk}},
        ProjectionExpression="PK, SK",
    ).get("Items", []):
        ddb.delete_item(TableName=table, Key={"PK": item["PK"], "SK": item["SK"]})


@pytest.fixture(scope="module")
def users(deployment, stamp):
    accounts = (
        ("admin", "Admin"),
        ("owner", "User"),
        ("ana", "Participant"),
        ("bo", "Participant"),
    )
    made = probe.create_role_users(deployment, f"phones-{stamp}", accounts)
    by_label = dict(zip((label for label, _ in accounts), made))
    try:
        for user in made:
            probe.sign_in(deployment, user)
        yield by_label
    finally:
        ddb = deployment.session.client("dynamodb")
        table = deployment.ai_resources["EventSourcingTable"]
        for user in made:
            try:
                probe.call(
                    deployment,
                    user,
                    UPDATE_MY_NAMES,
                    {
                        "input": {
                            "DisplayName": "",
                            "ShortNames": [],
                            "PhoneNumbers": [],
                        }
                    },
                )
            except Exception:  # noqa: BLE001 - the keys are deleted below either way
                pass
            # The consents and the names (with the numbers, which have no search entry).
            _delete_partition(ddb, table, f"pmc#{user.username.casefold()}")
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def meeting(deployment, users, stamp):
    """A meeting owned by the User, listing Ana and Bo by address only."""
    session = deployment.session
    ddb = session.client("dynamodb")
    table = deployment.ai_resources["EventSourcingTable"]
    call_id = f"integ-test-phone-numbers-{stamp}"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    owner = users["owner"].username
    meeting_cleanup.track(call_id)
    session.client("kinesis").put_record(
        StreamName=deployment.outputs["CallDataStreamName"],
        Data=json.dumps(
            {
                "EventType": "START",
                "CallId": call_id,
                "CustomerPhoneNumber": "Integ Test Phone Numbers",
                "SystemPhoneNumber": "LMA Integ Test",
                "AgentId": owner,
                "CreatedAt": created_at,
                "AccessToken": "",
                "IdToken": "",
                "RefreshToken": "",
                "Participants": [
                    {"name": "", "email": users[label].username}
                    for label in ("ana", "bo")
                ],
                "ParticipantsUpdatedBy": owner,
                "ParticipantsUpdatedAt": created_at,
            }
        ).encode(),
        PartitionKey=call_id,
    )
    try:
        found = wait_for(
            lambda: read_meeting(ddb, table, call_id),
            timeout=MEETING_RECORD_TIMEOUT_S,
            interval=3.0,
        )
        assert found, (
            f"the START for {call_id} did not create a meeting within {MEETING_RECORD_TIMEOUT_S:.0f}s"
        )
        yield call_id
    finally:
        meeting_cleanup.delete_meeting(
            deployment.stack_name, call_id, session=session, created_at=created_at
        )


def _set_bo(deployment, users) -> dict:
    return _data(
        probe.call(
            deployment,
            users["admin"],
            SET_USER_NAMES,
            {
                "input": {
                    "username": users["bo"].username,
                    "displayName": "",
                    "phoneNumbers": [f"+{BO_NUMBER}"],
                }
            },
        ),
        "setUserAccountNames",
    )


def _ana_keeps_her_number(deployment, users) -> dict:
    return _data(
        probe.call(
            deployment,
            users["ana"],
            UPDATE_MY_NAMES,
            {
                "input": {
                    "DisplayName": "",
                    "ShortNames": [],
                    "PhoneNumbers": ["+1 (202) 555-0123"],
                }
            },
        ),
        "updateMyAccountNames",
    )


def test_a_person_keeps_phone_numbers_that_wait_for_an_admin(deployment, users) -> None:
    mine = _ana_keeps_her_number(deployment, users)
    assert mine["PhoneNumbers"] == [ANA_NUMBER]
    assert mine["UnconfirmedPhoneNumbers"] == [ANA_NUMBER]
    refused = probe.call(
        deployment,
        users["ana"],
        UPDATE_MY_NAMES,
        {"input": {"PhoneNumbers": ["202 555 0123"]}},
    )
    assert "country code" in _errors(refused), refused
    bo = _set_bo(deployment, users)
    assert bo["phoneNumbers"] == [BO_NUMBER] and bo["unconfirmedPhoneNumbers"] == []
    listed = {
        u["username"]: u
        for u in _data(
            probe.call(deployment, users["admin"], LIST_USERS, {}), "listUsers"
        )["users"]
    }
    assert listed[users["ana"].username]["unconfirmedPhoneNumbers"] == [ANA_NUMBER]
    # Names saved without numbers keep them.
    kept = _data(
        probe.call(
            deployment,
            users["ana"],
            UPDATE_MY_NAMES,
            {"input": {"DisplayName": "", "ShortNames": []}},
        ),
        "updateMyAccountNames",
    )
    assert kept["PhoneNumbers"] == [ANA_NUMBER]


def test_an_attendee_shown_by_a_phone_label_is_matched_by_a_confirmed_number(
    deployment, users, meeting
) -> None:
    arn = deployment.session.client("sts").get_caller_identity()["Arn"]
    if ":assumed-role/" not in arn:
        pytest.skip(
            "the meeting consent API treats only an assumed role as a backend role"
        )
    from security_access_probe import sigv4_graphql  # pylint: disable=import-outside-toplevel

    def backend(document: str, variables: dict) -> dict:
        _status, body = sigv4_graphql(
            deployment.session, deployment.graphql_url, document, variables
        )
        assert not body.get("errors"), body
        return body["data"]

    # Kept here too, so this test does not rely on the one before it.
    _ana_keeps_her_number(deployment, users)
    _set_bo(deployment, users)
    given = {}
    for label in ("ana", "bo"):
        page = _data(
            probe.call(deployment, users[label], INVITATION, {"CallId": meeting}),
            "getAdvanceConsentInvitation",
        )
        if not page["Enabled"]:
            pytest.skip(
                "Meeting Consent › Allow consent given in advance is off on this stack"
            )
        assert page["Listed"] is True, f"{label} is listed by address, with no name"
        given[label] = _data(
            probe.call(
                deployment,
                users[label],
                GIVE,
                {"input": {"CallId": meeting, "NoticeHash": page["NoticeHash"]}},
            ),
            "giveAdvanceConsent",
        )["ConsentId"]
    backend(
        START_CONSENT,
        {"input": {"CallId": meeting, "Mode": "opt_in", "Rule": "each_participant"}},
    )
    backend(RECORD_NOTICE, {"input": {"CallId": meeting, "Channel": "chat"}})

    def pre_meeting(*shown: str) -> tuple:
        record = backend(
            LIST_PRESENT, {"input": {"CallId": meeting, "Participants": list(shown)}}
        )
        record = record["setMeetingConsentParticipants"]["Consent"]
        return record, {
            e["ParticipantName"]: e
            for e in record["Events"]
            if e["Source"] == "pre_meeting"
        }

    label = zoom_label(ANA_NUMBER)
    # Ana's number waits for an Admin: her label is not matched.
    assert pre_meeting(label)[1] == {}
    confirmed = _data(
        probe.call(
            deployment,
            users["admin"],
            SET_USER_NAMES,
            {
                "input": {
                    "username": users["ana"].username,
                    "displayName": "",
                    "shortNames": [],
                    "phoneNumbers": [f"+{ANA_NUMBER}"],
                    "confirmOnly": True,
                }
            },
        ),
        "setUserAccountNames",
    )
    assert confirmed["unconfirmedPhoneNumbers"] == []

    # A label showing only the digits both numbers share matches nobody.
    shared = ANA_NUMBER[:7] + "*" * (len(ANA_NUMBER) - 7)
    assert BO_NUMBER.startswith(ANA_NUMBER[:7])
    assert pre_meeting(shared)[1] == {}

    record, events = pre_meeting(label)
    assert set(events) == {label}, events
    pre = events[label]["PreMeeting"]
    assert pre["ConsentId"] == given["ana"]
    assert pre["MatchBasis"] == "display_name"
    assert pre["MatchedNameSource"] == "phone_number"
    assert pre["MatchedPhoneNumber"] == masked(ANA_NUMBER)
    kept = json.dumps(record)
    assert ANA_NUMBER not in kept and "@" not in kept, (
        "no full number or address on the meeting record"
    )
