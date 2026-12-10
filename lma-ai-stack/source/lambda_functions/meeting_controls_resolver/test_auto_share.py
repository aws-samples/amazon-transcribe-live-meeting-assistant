# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Sharing a meeting with the people on its participant list (auto_share.py and the stream handler).

No AWS: the AppSync client and the GraphQL DSL are replaced before import (as
in test_delete_metering_records.py), and the table, the sharing and the setting
are fakes.
"""

from __future__ import annotations

import pytest
from auto_share import list_row_key, listed_addresses, plan_auto_share, shared_with_after
from boto3.dynamodb.types import TypeSerializer
from test_delete_metering_records import index
from test_sharing_fanout import MeetingsTable

OWNER = "owner@example.com"
ANA = "ana@example.com"
BEN = "ben@example.com"
CARL = "carl@example.com"


def _people(*emails):
    return [{"name": e.split("@")[0].title(), "email": e} for e in emails]


# ── the plan ────────────────────────────────────────────────────────────────


def test_a_listed_address_is_shared_with_in_canonical_form() -> None:
    padded = [{"email": f"\u0001{ANA}\u00a0"}, {"email": f"\ufeff{BEN}"}, {"email": ANA}]
    assert listed_addresses(padded) == [ANA, BEN]


def test_rejects_a_listed_address_holding_control_characters_inside() -> None:
    inside = [{"email": "a\u0001na@example.com"}, {"email": "ben\u200b@example.com"}]
    assert listed_addresses(inside) == []


def test_a_new_meeting_is_shared_with_everyone_listed_but_the_owner() -> None:
    plan = plan_auto_share(OWNER, [], _people(ANA, OWNER.upper(), BEN), None)
    assert plan.add == [ANA, BEN]
    assert plan.remove == []
    assert plan.auto_shared == [ANA, BEN]


def test_nothing_changes_once_the_list_is_shared() -> None:
    plan = plan_auto_share(OWNER, [ANA, BEN], _people(ANA, BEN), [ANA, BEN])
    assert not plan.changes_anything


def test_someone_added_to_the_list_is_shared_with() -> None:
    plan = plan_auto_share(OWNER, [ANA], _people(ANA, BEN), [ANA])
    assert plan.add == [BEN]
    assert plan.auto_shared == [ANA, BEN]


def test_someone_taken_off_the_list_loses_the_share_auto_share_made() -> None:
    plan = plan_auto_share(OWNER, [ANA, BEN], _people(ANA), [ANA, BEN])
    assert plan.add == []
    assert plan.remove == [BEN]
    assert plan.auto_shared == [ANA]


def test_a_share_the_owner_made_by_hand_is_never_removed() -> None:
    # Carl was shared with by hand and was never auto-shared: off the list he stays.
    plan = plan_auto_share(OWNER, [ANA, CARL], _people(ANA), [ANA])
    assert plan.remove == []
    assert not plan.changes_anything


def test_a_listed_person_already_shared_with_by_hand_stays_a_manual_share() -> None:
    plan = plan_auto_share(OWNER, [CARL], _people(CARL), None)
    assert plan.add == []
    assert plan.auto_shared == []
    # Taken off the list later, the share stays.
    later = plan_auto_share(OWNER, [CARL], [], plan.auto_shared)
    assert later.remove == []


def test_someone_the_owner_unshared_by_hand_is_not_shared_with_again() -> None:
    # Ana was auto-shared, then removed in the share dialog, and is still listed.
    plan = plan_auto_share(OWNER, [BEN], _people(ANA, BEN), [ANA, BEN])
    assert plan.add == []
    assert plan.remove == []
    assert not plan.changes_anything


def test_taken_off_and_put_back_on_the_list_is_shared_with_again() -> None:
    off = plan_auto_share(OWNER, [BEN], _people(BEN), [ANA, BEN])
    assert off.remove == [] and off.auto_shared == [BEN]
    back = plan_auto_share(OWNER, [BEN], _people(ANA, BEN), off.auto_shared)
    assert back.add == [ANA]


def test_addresses_compare_ignoring_case_and_are_shared_as_listed() -> None:
    plan = plan_auto_share(OWNER, [ANA.upper()], _people(ANA, "Ben@Example.com"), None)
    assert plan.add == ["Ben@Example.com"]
    removed = plan_auto_share(OWNER, [ANA.upper()], [], [ANA])
    assert removed.remove == [ANA.upper()]


def test_a_cleared_list_removes_every_auto_share() -> None:
    plan = plan_auto_share(OWNER, [ANA, BEN, CARL], [], [ANA, BEN])
    assert sorted(plan.remove) == [ANA, BEN]
    assert plan.auto_shared == []
    assert shared_with_after([ANA, BEN, CARL], plan) == [CARL]


def test_an_address_the_share_dialog_would_refuse_is_never_shared_with() -> None:
    assert listed_addresses([{"email": "a,b@example.com"}, {"email": "[x@example.com"}]) == []
    assert listed_addresses([{"email": "not-an-address"}, {"email": "a b@example.com"}]) == []
    assert listed_addresses([{"email": "x@y@example.com"}, {"email": "x@example"}]) == []
    # Every address the list keeps is one share_meetings accepts.
    assert all(
        index.RECIPIENT_PATTERN.fullmatch(a) for a in listed_addresses(_people(ANA, BEN, CARL))
    )
    assert listed_addresses("not a list") == []
    assert listed_addresses([{"email": ANA}, {"email": ANA.upper()}, {"name": "no email"}]) == [ANA]


def test_the_sharing_list_keeps_its_entries_and_adds_the_new_ones() -> None:
    plan = plan_auto_share(OWNER, [CARL], _people(ANA), None)
    assert shared_with_after([CARL], plan) == [CARL, ANA]


def test_the_list_row_key_is_the_one_create_call_writes() -> None:
    assert list_row_key("m1", "2026-11-24T17:05:00.000Z") == {
        "PK": "cls#2026-11-24#s#04",
        "SK": "ts#2026-11-24T17:05:00.000Z#id#m1",
    }
    assert list_row_key("m1", "2026-11-24T03:00:00Z")["PK"].endswith("#s#00")
    assert list_row_key("m1", None) is None


# ── the stream handler ──────────────────────────────────────────────────────


def _record(item, sequence="1", event_name="MODIFY"):
    serializer = TypeSerializer()
    image = {name: serializer.serialize(value) for name, value in item.items()}
    return {
        "eventName": event_name,
        "dynamodb": {
            "Keys": {"PK": image["PK"], "SK": image["SK"]},
            "NewImage": image,
            "SequenceNumber": sequence,
        },
    }


def _meeting(call_id="m1", **attributes):
    pk = f"c#{call_id}"
    return {
        "PK": pk,
        "SK": pk,
        "CallId": call_id,
        "Owner": OWNER,
        "CreatedAt": "2026-11-24T17:05:00.000Z",
        **attributes,
    }


class StreamTable(MeetingsTable):
    """The meetings table, with one transcript segment for each meeting given."""

    def __init__(self, items):
        meetings = [dict(item) for item in items]
        segments = [
            {"PK": f"trs#{item['PK'][2:]}", "SK": "s#00000"}
            for item in meetings
            if item["PK"] == item["SK"]
        ]
        super().__init__(meetings + segments)


def _cancelled():
    from botocore.exceptions import ClientError

    return ClientError(
        {
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "ConditionalCheckFailed"}, {"Code": "None"}],
        },
        "TransactWriteItems",
    )


@pytest.fixture
def stream(monkeypatch):
    """The handler's writes: the transactions, the list each fan-out pass gives, and who is told."""
    seen = {"transactions": [], "items": [], "unshared": [], "fail": set(), "cancel": set()}

    def give_items(_pool, keys, recipients):
        call_id = keys[0]["PK"].split("#", 1)[1]
        if keys[0]["PK"].startswith("trs#"):
            seen["items"].append((call_id, list(recipients)))
        for key in keys:
            index._give_item(key, recipients)

    monkeypatch.setattr(index, "_give_items", give_items)
    monkeypatch.setattr(
        index,
        "_notify_unshared",
        lambda call_id, removed: seen["unshared"].append((call_id, list(removed))),
    )
    monkeypatch.setattr(index, "_auto_share_enabled", lambda: True)
    monkeypatch.setattr(index, "account_username", lambda address: address)

    def use(table):
        def transact(writes):
            call_id = writes[0]["Update"]["Key"]["PK"][2:]
            if call_id in seen["fail"]:
                raise RuntimeError("DynamoDB unavailable")
            if call_id in seen["cancel"]:
                raise _cancelled()
            table.transact(writes)
            seen["transactions"].append(writes)

        monkeypatch.setattr(index, "_transact", transact)
        monkeypatch.setattr(index, "ddbTable", table)
        return table

    seen["use"] = use
    return seen


def test_the_handler_shares_a_meeting_from_its_record_in_one_conditional_write(stream) -> None:
    item = _meeting(Participants=_people(ANA, BEN), SharedWith=[CARL])
    stream["use"](StreamTable([item]))
    result = index.lambda_handler({"Records": [_record(item)]}, None)
    assert result == {"batchItemFailures": []}
    (writes,) = stream["transactions"]
    meeting, list_row = (w["Update"] for w in writes)
    assert meeting["Key"] == {"PK": "c#m1", "SK": "c#m1"}
    assert meeting["ExpressionAttributeValues"][":sw"] == [CARL, ANA, BEN]
    assert meeting["ExpressionAttributeValues"][":auto"] == [ANA, BEN]
    # Only if the meeting's SharedWith is still the one the plan was made from.
    assert meeting["ConditionExpression"] == (
        "attribute_exists(PK) AND #sw = :seen AND attribute_not_exists(#fan)"
    )
    # The marker that the items have still to be given the list, cleared once they are.
    assert set(meeting["ExpressionAttributeValues"][":fan"]) == {"Token"}
    assert index.FANOUT_ATTRIBUTE not in index.ddbTable.meeting()
    assert meeting["ExpressionAttributeValues"][":seen"] == [CARL]
    assert list_row["Key"] == {
        "PK": "cls#2026-11-24#s#04",
        "SK": "ts#2026-11-24T17:05:00.000Z#id#m1",
    }
    assert list_row["ExpressionAttributeValues"] == {":sw": [CARL, ANA, BEN]}
    # The transcript, key frames and chat attachments are given the list, once.
    assert stream["items"] == [("m1", [CARL, ANA, BEN])]
    assert stream["unshared"] == []


def test_a_meeting_shared_with_nobody_is_written_on_condition_that_it_still_is(stream) -> None:
    item = _meeting(Participants=_people(ANA))
    stream["use"](StreamTable([item]))
    index.lambda_handler({"Records": [_record(item)]}, None)
    meeting = stream["transactions"][0][0]["Update"]
    assert meeting["ConditionExpression"] == (
        "attribute_exists(PK) AND attribute_not_exists(#sw) AND attribute_not_exists(#fan)"
    )


def test_a_share_made_meanwhile_is_not_overwritten_and_the_record_is_retried(stream) -> None:
    item = _meeting(Participants=_people(ANA))
    stream["use"](StreamTable([item]))
    stream["cancel"].add("m1")
    result = index.lambda_handler({"Records": [_record(item, "5")]}, None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "5"}]}
    assert stream["items"] == []


def test_a_meeting_deleted_before_its_shares_are_recorded_is_not_retried(stream) -> None:
    item = _meeting(Participants=_people(ANA))
    table = stream["use"](StreamTable([item]))
    stream["cancel"].add("m1")
    original = table.get_item
    reads = []

    def gone_on_second_read(Key, ConsistentRead=False):  # noqa: N803
        reads.append(Key)
        return original(Key, ConsistentRead) if len(reads) == 1 else {}

    table.get_item = gone_on_second_read
    assert index.lambda_handler({"Records": [_record(item)]}, None) == {"batchItemFailures": []}


def test_the_items_follow_a_share_that_lands_while_they_are_written(stream) -> None:
    item = _meeting(Participants=_people(ANA))
    table = stream["use"](StreamTable([item]))

    def owner_shares(t):
        t.on_chunk_check = None
        row = t.meeting()
        row["SharedWith"] = [ANA, CARL]
        row[index.FANOUT_ATTRIBUTE] = {"Token": "from-the-dialog"}

    table.on_chunk_check = owner_shares
    index.lambda_handler({"Records": [_record(item)]}, None)
    assert stream["items"] == [("m1", [ANA]), ("m1", [ANA, CARL])]
    assert table.items[("trs#m1", "s#00000")]["SharedWith"] == [ANA, CARL]


def test_a_record_with_nothing_to_change_is_not_read_again(stream, monkeypatch) -> None:
    item = _meeting(Participants=_people(ANA), SharedWith=[ANA], AutoSharedWith=[ANA])
    table = stream["use"](StreamTable([item]))
    enabled_reads = []
    monkeypatch.setattr(index, "_auto_share_enabled", lambda: enabled_reads.append(1) or True)
    index.lambda_handler({"Records": [_record(item)]}, None)
    assert table.reads == 0 and stream["transactions"] == [] and enabled_reads == []


def test_the_current_record_decides_not_the_one_in_the_stream(stream) -> None:
    # The stream still shows Ana unshared; the table shows auto-share already did it.
    behind = _meeting(Participants=_people(ANA))
    now = _meeting(Participants=_people(ANA), SharedWith=[ANA], AutoSharedWith=[ANA])
    table = stream["use"](StreamTable([now]))
    index.lambda_handler({"Records": [_record(behind)]}, None)
    assert table.reads == 1 and stream["transactions"] == []


def test_each_meeting_is_handled_once_per_batch_and_other_items_are_skipped(stream) -> None:
    first = _meeting(Participants=_people(ANA))
    second = _meeting(Participants=_people(ANA, BEN))
    segment = {"PK": "c#m1", "SK": "ts#2026", "Participants": _people(CARL)}
    stream["use"](StreamTable([second]))
    records = [_record(first, "1"), _record(second, "2"), _record(segment, "3")]
    records.append(_record(_meeting(Participants=_people(CARL)), "4", event_name="REMOVE"))
    index.lambda_handler({"Records": records}, None)
    assert stream["items"] == [("m1", [ANA, BEN])]


def test_auto_share_turned_off_changes_nothing(stream, monkeypatch) -> None:
    item = _meeting(Participants=_people(ANA))
    table = stream["use"](StreamTable([item]))
    monkeypatch.setattr(index, "_auto_share_enabled", lambda: False)
    index.lambda_handler({"Records": [_record(item)]}, None)
    assert stream["transactions"] == [] and table.reads == 0


def test_a_meeting_whose_share_fails_is_reported_for_retry_and_the_rest_go_on(stream) -> None:
    bad = _meeting("bad", Participants=_people(ANA))
    good = _meeting("good", Participants=_people(BEN))
    stream["use"](StreamTable([bad, good]))
    stream["fail"].add("bad")
    result = index.lambda_handler({"Records": [_record(bad, "7"), _record(good, "8")]}, None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "7"}]}
    assert stream["items"] == [("good", [BEN])]


def test_taking_someone_off_the_list_unshares_them_and_tells_them(stream) -> None:
    item = _meeting(Participants=[], SharedWith=[ANA, CARL], AutoSharedWith=[ANA])
    stream["use"](StreamTable([item]))
    index.lambda_handler({"Records": [_record(item)]}, None)
    meeting = stream["transactions"][0][0]["Update"]
    assert meeting["ExpressionAttributeValues"][":sw"] == [CARL]
    assert "REMOVE #auto" in meeting["UpdateExpression"]
    assert stream["unshared"] == [("m1", [ANA])]


def test_only_the_record_of_auto_shares_is_written_when_sharing_does_not_change(stream) -> None:
    # Ana was auto-shared and is off the list, and the owner had already unshared her.
    item = _meeting(Participants=[], SharedWith=[CARL], AutoSharedWith=[ANA])
    stream["use"](StreamTable([item]))
    index.lambda_handler({"Records": [_record(item)]}, None)
    (writes,) = stream["transactions"]
    assert len(writes) == 1
    assert writes[0]["Update"]["UpdateExpression"] == "REMOVE #auto"
    assert stream["items"] == [] and stream["unshared"] == []


def _real_record(**attributes):
    """A meeting record as the boto3 resource returns it from the table: Decimal, bool, maps."""
    from decimal import Decimal

    return {
        **_meeting(
            Participants=[
                {"name": "Integ Owner", "email": OWNER},
                {"name": "Integ Listed", "email": ANA},
            ],
            ParticipantsUpdatedBy=OWNER,
            ParticipantsUpdatedAt="2026-11-24T17:05:00.000Z",
            AgentId=OWNER,
            Status="STARTED",
            ExpiresAfter=Decimal("1900000000"),
            GuidanceEnabled=False,
            WhiteboardsEnabled=False,
            Labels=[{"Key": "engagement", "Value": "integ"}],
            Sentiment={"OverallSentiment": {"REMOTE": Decimal("0")}},
            TotalConversationDurationMillis=Decimal("1000"),
        ),
        **attributes,
    }


def _stubbed_client(monkeypatch):
    """The function's own resource client, answering from a Stubber (no AWS)."""
    from botocore.stub import Stubber

    stubber = Stubber(index.ddb.meta.client)
    stubber.activate()
    monkeypatch.setattr(index, "account_username", lambda address: address)
    return stubber


class _Sent(Exception):
    pass


def test_the_transaction_reaches_dynamodb_in_its_typed_form(monkeypatch) -> None:
    """Through the function's own resource client, which types the values itself.

    The request is read as it is sent, after the client's conversion, and stopped
    there: each value is typed once. A meeting record with the types the resource
    returns (Decimal, bool, lists of maps) is planned and written.
    """
    import json

    monkeypatch.setattr(index, "account_username", lambda address: address)
    monkeypatch.setattr(index.uuid, "uuid4", lambda: type("U", (), {"hex": "tok1"})())
    sent = []

    def capture(request, **_kwargs):
        sent.append(json.loads(request.body))
        raise _Sent()

    events = index.ddb.meta.client.meta.events
    events.register_first("before-send.dynamodb.TransactWriteItems", capture)
    item = _real_record()
    try:
        with pytest.raises(_Sent):
            index.apply_auto_share("m1", item, index._auto_share_plan(item))
    finally:
        events.unregister("before-send.dynamodb.TransactWriteItems", capture)
    meeting, list_row = (entry["Update"] for entry in sent[0]["TransactItems"])
    assert meeting["Key"] == {"PK": {"S": "c#m1"}, "SK": {"S": "c#m1"}}
    assert meeting["ExpressionAttributeValues"] == {
        ":sw": {"L": [{"S": ANA}]},
        ":auto": {"L": [{"S": ANA}]},
        ":fan": {"M": {"Token": {"S": "tok1"}}},
    }
    assert meeting["ConditionExpression"] == (
        "attribute_exists(PK) AND attribute_not_exists(#sw) AND attribute_not_exists(#fan)"
    )
    assert list_row["Key"] == {
        "PK": {"S": "cls#2026-11-24#s#04"},
        "SK": {"S": "ts#2026-11-24T17:05:00.000Z#id#m1"},
    }
    assert list_row["ExpressionAttributeValues"] == {":sw": {"L": [{"S": ANA}]}}

    # And a share of a meeting already shared, whose SharedWith the condition repeats.
    sent.clear()
    shared = _real_record(SharedWith=[CARL], AutoSharedWith=[], SharingFanout={"Token": "t0"})
    events.register_first("before-send.dynamodb.TransactWriteItems", capture)
    try:
        with pytest.raises(_Sent):
            index.apply_auto_share("m1", shared, index._auto_share_plan(shared))
    finally:
        events.unregister("before-send.dynamodb.TransactWriteItems", capture)
    values = sent[0]["TransactItems"][0]["Update"]["ExpressionAttributeValues"]
    assert values[":seen"] == {"L": [{"S": CARL}]}
    assert values[":seentok"] == {"S": "t0"}
    assert values[":sw"] == {"L": [{"S": CARL}, {"S": ANA}]}


def test_a_refused_write_that_is_not_a_change_is_raised_not_retried_as_one(monkeypatch) -> None:
    """A ValidationError cancellation is an error of the request, so it is raised as itself."""
    from botocore.exceptions import ClientError

    stubber = _stubbed_client(monkeypatch)
    item = _real_record()
    stubber.add_client_error(
        "transact_write_items",
        service_error_code="TransactionCanceledException",
        service_message="Transaction cancelled",
        modeled_fields={
            "CancellationReasons": [
                {"Code": "ValidationError", "Message": "The provided key element does not match"},
                {"Code": "None"},
            ]
        },
    )
    try:
        with pytest.raises(ClientError) as raised:
            index.apply_auto_share("m1", item, index._auto_share_plan(item))
    finally:
        stubber.deactivate()
    assert not isinstance(raised.value, index.SharingChanged)
    reasons = raised.value.response["CancellationReasons"]
    assert reasons[0]["Code"] == "ValidationError"


def test_only_a_failed_condition_or_a_conflict_counts_as_a_change() -> None:
    from botocore.exceptions import ClientError

    def cancelled(*codes):
        return ClientError(
            {
                "Error": {"Code": "TransactionCanceledException"},
                "CancellationReasons": [{"Code": c} for c in codes],
            },
            "TransactWriteItems",
        )

    assert index._cancelled_by_a_change(cancelled("ConditionalCheckFailed", "None"))
    assert index._cancelled_by_a_change(cancelled("None", "TransactionConflict"))
    assert not index._cancelled_by_a_change(cancelled("ValidationError", "None"))
    assert not index._cancelled_by_a_change(cancelled("ConditionalCheckFailed", "ValidationError"))
    assert not index._cancelled_by_a_change(cancelled("None", "None"))
    assert not index._cancelled_by_a_change(
        ClientError({"Error": {"Code": "ValidationException"}}, "TransactWriteItems")
    )


@pytest.mark.parametrize("arguments", [{"input": {}}, {"input": {"Calls": []}}, {"input": None}])
def test_a_request_that_names_no_meeting_is_answered(monkeypatch, arguments) -> None:
    def no_read(_event):
        raise AssertionError("nothing to check")

    monkeypatch.setattr(index, "verify_permissions", no_read)
    for field in ("shareMeetings", "deleteMeetings"):
        event = {
            "identity": {"username": OWNER},
            "info": {"fieldName": field},
            "arguments": arguments,
        }
        assert index.lambda_handler(event, None) == {
            "Calls": [],
            "Result": "No meetings were given",
        }


# ── the account a listed address belongs to ─────────────────────────────────


def test_a_listed_address_is_shared_under_its_accounts_own_username(stream, monkeypatch) -> None:
    item = _meeting(Participants=[{"name": "Jane", "email": "Jane.Doe@Example.com"}])
    stream["use"](StreamTable([item]))
    monkeypatch.setattr(
        index, "account_username", lambda address: address.lower() if "Jane" in address else address
    )
    index.lambda_handler({"Records": [_record(item)]}, None)
    meeting = stream["transactions"][0][0]["Update"]
    assert meeting["ExpressionAttributeValues"][":sw"] == ["jane.doe@example.com"]
    assert meeting["ExpressionAttributeValues"][":auto"] == ["jane.doe@example.com"]
    # The next record of the same meeting finds nothing to do.
    again = _meeting(
        Participants=[{"name": "Jane", "email": "Jane.Doe@Example.com"}],
        SharedWith=["jane.doe@example.com"],
        AutoSharedWith=["jane.doe@example.com"],
    )
    assert not index._auto_share_plan(again).changes_anything


def test_the_account_lookup_answers_the_pools_username_or_the_address(monkeypatch) -> None:
    class NotFound(Exception):
        pass

    class Cognito:
        exceptions = type("E", (), {"UserNotFoundException": NotFound})

        def admin_get_user(self, UserPoolId, Username):  # noqa: N803
            assert UserPoolId == "pool-1"
            if Username.lower() == "jane.doe@example.com":
                return {"Username": "jane.doe@example.com"}
            raise NotFound()

    monkeypatch.setattr(index, "USER_POOL_ID", "pool-1")
    monkeypatch.setattr(index, "_cognito", Cognito())
    assert index.account_username("Jane.Doe@Example.com") == "jane.doe@example.com"
    assert index.account_username("Nobody@Example.com") == "Nobody@Example.com"


# ── the setting is read, not assumed ────────────────────────────────────────


def _with_section(monkeypatch, values=None, error=None):
    import sys
    import types
    from pathlib import Path

    layer = Path(__file__).resolve().parents[2] / "lambda_layers" / "configuration_layer"
    if str(layer) not in sys.path:
        sys.path.insert(0, str(layer))
    import lma_config  # noqa: F401 -- the configuration layer

    class Store:
        def get_section(self, name):
            assert name == "meeting_sharing"
            if error:
                raise error
            return types.SimpleNamespace(values=values)

    module = sys.modules["lma_config"]
    monkeypatch.setattr(module, "ConfigurationStore", Store)
    monkeypatch.setattr(index, "_CONFIGURATION_STORE", None)


def test_the_setting_saved_off_turns_sharing_off_and_unset_is_on(monkeypatch) -> None:
    _with_section(monkeypatch, {"shareWithListedParticipants": False})
    assert index._auto_share_enabled() is False
    _with_section(monkeypatch, {})
    assert index._auto_share_enabled() is True


def test_a_setting_that_cannot_be_read_fails_the_record_rather_than_sharing(monkeypatch) -> None:
    from botocore.exceptions import ClientError

    _with_section(monkeypatch, error=ClientError({"Error": {"Code": "Throttling"}}, "GetItem"))
    with pytest.raises(ClientError):
        index._auto_share_enabled()
    item = _meeting(Participants=_people(ANA))
    monkeypatch.setattr(index, "ddbTable", StreamTable([item]))
    result = index.lambda_handler({"Records": [_record(item, "9")]}, None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "9"}]}
