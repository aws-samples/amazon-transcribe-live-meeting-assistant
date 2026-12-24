#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Publishing meeting summaries to AWS Context: who may read each one, and when it changes."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import botocore.session
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("aws_context_publisher_index", HERE / "index.py")
index = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = index
_spec.loader.exec_module(index)

OWNER = "owner@example.com"
SHARED = "shared@example.com"
GUEST = "guest@example.com"
ADMIN = "admin@example.com"

ACCOUNTS = {
    OWNER: index.Account(OWNER, OWNER, "User"),
    SHARED: index.Account(SHARED, SHARED, "User"),
    GUEST: index.Account(GUEST, GUEST, "Participant"),
    ADMIN: index.Account(ADMIN, ADMIN, "Admin"),
}


def account_of(entry):
    return ACCOUNTS.get(entry)


def meeting(**fields):
    record = {
        "PK": "c#Weekly sync 2026-12-24",
        "SK": "c#Weekly sync 2026-12-24",
        "CallId": "Weekly sync 2026-12-24",
        "Owner": OWNER,
        "CreatedAt": "2026-12-24T10:00:00Z",
        "CallSummaryText": json.dumps(
            {"Summary": "We agreed the launch date.", "Action Items": "Ship it."}
        ),
    }
    record.update(fields)
    return record


# ── readers ─────────────────────────────────────────────────────────────────


def test_the_owner_and_the_users_it_is_shared_with_read_the_meeting() -> None:
    readers = index.meeting_readers(meeting(SharedWith=f"{SHARED}, {ADMIN}"), account_of)
    assert readers == [OWNER, SHARED, ADMIN]


def test_participants_are_left_out_unless_included() -> None:
    record = meeting(SharedWith=[SHARED, GUEST])
    assert index.meeting_readers(record, account_of) == [OWNER, SHARED]
    assert index.meeting_readers(record, account_of, include_participants=True) == [
        OWNER,
        SHARED,
        GUEST,
    ]


def test_a_sharing_entry_is_kept_only_when_it_is_exactly_an_account() -> None:
    # Another case, an address with no account, and an entry the shared rule
    # cannot read as one address are not readers.
    record = meeting(SharedWith=["Shared@Example.com", "nobody@example.com", "a@x.com,[b@x.com]"])
    assert index.meeting_readers(record, account_of) == [OWNER]


def test_sharing_entries_are_read_in_canonical_form() -> None:
    record = meeting(SharedWith=f"\u200b{SHARED}\u00a0,[{ADMIN}]")
    assert index.meeting_readers(record, account_of) == [OWNER, SHARED, ADMIN]


@pytest.mark.parametrize(
    "owner", ["system@lma.aws", "SYSTEM@lma.aws", "", None, "nobody@example.com", GUEST]
)
def test_a_meeting_without_an_owner_account_has_no_readers(owner) -> None:
    assert index.meeting_readers(meeting(Owner=owner, SharedWith=SHARED), account_of) == []


def test_each_reader_is_named_once() -> None:
    record = meeting(SharedWith=[OWNER, SHARED, SHARED])
    assert index.meeting_readers(record, account_of) == [OWNER, SHARED]


def test_too_many_readers_are_refused() -> None:
    many = {
        f"u{i}@example.com": index.Account(f"u{i}@example.com", f"u{i}@example.com", "User")
        for i in range(120)
    }
    lookup = {**ACCOUNTS, **many}.get
    with pytest.raises(index.TooManyReaders):
        index.meeting_readers(meeting(SharedWith=list(many)), lookup)


# ── what is published ───────────────────────────────────────────────────────


def test_a_new_summary_is_ingested_with_its_readers() -> None:
    plan = index.plan(meeting(SharedWith=SHARED), "", account_of)
    assert plan.kind == "ingest" and plan.readers == [OWNER, SHARED]
    assert "## Summary\n\nWe agreed the launch date." in plan.text
    assert plan.text.startswith(
        "LMA meeting: Weekly sync 2026-12-24\nStarted: 2026-12-24T10:00:00Z"
    )


def test_an_unchanged_summary_is_not_ingested_again() -> None:
    first = index.plan(meeting(SharedWith=SHARED), "", account_of)
    again = index.plan(meeting(SharedWith=f"{SHARED}"), first.digest, account_of)
    assert again.kind == "none"


def test_a_sharing_change_or_a_new_summary_is_ingested_again() -> None:
    first = index.plan(meeting(), "", account_of)
    assert index.plan(meeting(SharedWith=SHARED), first.digest, account_of).kind == "ingest"
    assert (
        index.plan(meeting(CallSummaryText="Rewritten."), first.digest, account_of).kind == "ingest"
    )


@pytest.mark.parametrize(
    "record",
    [
        meeting(CallSummaryText=""),
        meeting(CallSummaryText=None),
        meeting(Owner="system@lma.aws"),
    ],
)
def test_a_published_summary_is_deleted_when_it_may_no_longer_be_published(record) -> None:
    assert index.plan(record, "digest", account_of).kind == "delete"
    assert index.plan(record, "", account_of).kind == "none"


def test_the_ingest_request_carries_the_access_list_and_the_meeting_link() -> None:
    record = meeting()
    request = index.ingest_request(
        knowledge_base_id="KB12345678",
        data_source_id="DS12345678",
        record=record,
        text="text",
        readers=[OWNER, SHARED],
        web_app_url="https://lma.example.com/",
        deployment="LMA-Test",
    )
    document = request["documents"][0]
    assert document["metadata"]["accessControlList"] == [
        {"name": OWNER, "type": "USER", "access": "ALLOW"},
        {"name": SHARED, "type": "USER", "access": "ALLOW"},
    ]
    attributes = {
        a["key"]: a["value"]["stringValue"] for a in document["metadata"]["inlineAttributes"]
    }
    assert attributes["MeetingUrl"] == "https://lma.example.com/#/calls/Weekly%20sync%202026-12-24"
    assert attributes["CallId"] == record["CallId"] and attributes["LmaDeployment"] == "LMA-Test"
    assert document["content"]["custom"]["customDocumentIdentifier"]["id"] == index.document_id(
        record["CallId"]
    )
    _validate("IngestKnowledgeBaseDocuments", request)


def test_the_delete_request_names_the_meetings_document() -> None:
    request = index.delete_request(
        knowledge_base_id="KB12345678", data_source_id="DS12345678", call_id="x y"
    )
    assert request["documentIdentifiers"][0]["custom"]["id"] == index.document_id("x y")
    _validate("DeleteKnowledgeBaseDocuments", request)


def _validate(operation: str, params: dict) -> None:
    """The request is one the SDK's own model accepts."""
    client = botocore.session.get_session().create_client(
        "bedrock-agent", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"
    )
    stubber = Stubber(client)
    method = {
        "IngestKnowledgeBaseDocuments": "ingest_knowledge_base_documents",
        "DeleteKnowledgeBaseDocuments": "delete_knowledge_base_documents",
    }[operation]
    stubber.add_response(method, {"documentDetails": []}, params)
    with stubber:
        getattr(client, method)(**params)


# ── the stream ──────────────────────────────────────────────────────────────


def _record(pk, sk=None, seq="1", name="MODIFY"):
    return {
        "eventName": name,
        "dynamodb": {"Keys": {"PK": {"S": pk}, "SK": {"S": sk or pk}}, "SequenceNumber": seq},
    }


def test_only_meeting_records_are_read() -> None:
    assert index.meeting_call_id(_record("c#abc")) == "abc"
    assert index.meeting_call_id(_record("c#abc", "ts#1")) is None
    assert index.meeting_call_id(_record("mtr#abc")) is None
    assert index.meeting_call_id(_record("c#")) is None


class FakeTable:
    def __init__(self, items=None):
        self.items = dict(items or {})
        self.writes = []

    def get_item(self, Key, ConsistentRead=False):  # noqa: N803 - boto3's names
        found = self.items.get(json.dumps(Key, sort_keys=True))
        return {"Item": found} if found else {}

    def put_item(self, Item):  # noqa: N803
        self.writes.append(("put", Item))
        self.items[json.dumps({"CallId": Item["CallId"]}, sort_keys=True)] = Item

    def delete_item(self, Key):  # noqa: N803
        self.writes.append(("delete", Key))
        self.items.pop(json.dumps(Key, sort_keys=True), None)


class FakeBedrock:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def ingest_knowledge_base_documents(self, **request):
        self.calls.append(("ingest", request))
        if self.fail:
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Ingest"
            )
        return {"documentDetails": [{"status": "IN_PROGRESS"}]}

    def delete_knowledge_base_documents(self, **request):
        self.calls.append(("delete", request))
        return {"documentDetails": [{"status": "DELETING"}]}


class FakeDirectory:
    def account(self, entry):
        return account_of(entry)


def _publisher(meetings, state=None, bedrock=None):
    return index.Publisher(
        bedrock=bedrock or FakeBedrock(),
        meetings=FakeTable(
            {json.dumps({"PK": m["PK"], "SK": m["SK"]}, sort_keys=True): m for m in meetings}
        ),
        state=state or FakeTable(),
        directory=FakeDirectory(),
        knowledge_base_id="KB12345678",
        data_source_id="DS12345678",
        web_app_url="https://lma.example.com",
        deployment="LMA-Test",
        include_participants=False,
        clock=lambda: 1000.0,
    )


def test_a_batch_publishes_each_meeting_once_and_records_it() -> None:
    record = meeting(SharedWith=SHARED, ExpiresAfter=5000)
    publisher = _publisher([record])
    result = index.process(
        [_record(record["PK"], seq="1"), _record(record["PK"], seq="2")], publisher
    )
    assert result == {"batchItemFailures": []}
    assert [c[0] for c in publisher.bedrock.calls] == ["ingest"]
    stored = publisher.state.writes[0][1]
    assert (
        stored["CallId"] == record["CallId"]
        and stored["Readers"] == 2
        and stored["ExpiresAfter"] == 5000 + index.STATE_GRACE_SECONDS
    )
    # The same record again publishes nothing.
    index.process([_record(record["PK"], seq="3")], publisher)
    assert len(publisher.bedrock.calls) == 1


def test_a_removed_meeting_is_deleted_from_the_knowledge_base() -> None:
    state = FakeTable(
        {json.dumps({"CallId": "gone"}, sort_keys=True): {"CallId": "gone", "Digest": "d"}}
    )
    publisher = _publisher([], state=state)
    index.process([_record("c#gone", name="REMOVE")], publisher)
    assert publisher.bedrock.calls[0][0] == "delete"
    assert state.writes == [("delete", {"CallId": "gone"})]


def test_a_failure_is_retried_from_that_meetings_first_record() -> None:
    first, second = meeting(), meeting(PK="c#other", SK="c#other", CallId="other")
    publisher = _publisher([first, second], bedrock=FakeBedrock(fail=True))
    paused = []
    result = index.process(
        [_record(first["PK"], seq="7"), _record(second["PK"], seq="8")],
        publisher,
        sleep=paused.append,
    )
    assert result == {"batchItemFailures": [{"itemIdentifier": "7"}]}
    assert publisher.state.writes == []
    # The retry is paced, so a passing error does not spend every retry at once.
    assert paused == [index.RETRY_PAUSE_SECONDS]


# ── the directory ───────────────────────────────────────────────────────────


class FakeCognito:
    def __init__(self, users):
        self.users = users
        self.lookups = 0

    def admin_get_user(self, UserPoolId, Username):  # noqa: N803
        self.lookups += 1
        for name, (email, verified, groups, enabled) in self.users.items():
            if name.lower() == Username.lower():
                return {
                    "Username": name,
                    "Enabled": enabled,
                    "UserAttributes": [
                        {"Name": "email", "Value": email},
                        {"Name": "email_verified", "Value": verified},
                    ],
                }
        raise ClientError(
            {"Error": {"Code": "UserNotFoundException", "Message": "no"}}, "AdminGetUser"
        )

    def admin_list_groups_for_user(self, UserPoolId, Username, Limit):  # noqa: N803
        return {"Groups": [{"GroupName": g} for g in self.users[Username][2]]}


def test_the_directory_names_accounts_by_exact_username_with_a_verified_email() -> None:
    cognito = FakeCognito(
        {
            "user@example.com": ("user@example.com", "true", ["User"], True),
            "guest@example.com": ("guest@example.com", "true", ["Participant"], True),
            "unverified@example.com": ("unverified@example.com", "false", ["User"], True),
            "off@example.com": ("off@example.com", "true", ["User"], False),
            "boss@example.com": ("boss@example.com", "true", ["Admin", "User"], True),
        }
    )
    directory = index.Directory(cognito, "pool")
    assert directory.account("user@example.com") == index.Account(
        "user@example.com", "user@example.com", "User"
    )
    assert directory.account("User@Example.com") is None  # the pool matches it; LMA does not
    assert directory.account("guest@example.com").role == "Participant"
    assert directory.account("boss@example.com").role == "Admin"
    assert directory.account("unverified@example.com") is None
    assert directory.account("off@example.com") is None
    assert directory.account("missing@example.com") is None
    before = cognito.lookups
    directory.account("user@example.com")
    assert cognito.lookups == before


def test_a_removed_meeting_is_deleted_even_without_a_record_of_publishing() -> None:
    # The record of what was published can expire before the meeting's removal is read.
    assert index.plan(None, "", account_of).kind == "delete"
    assert index.plan(None, "digest", account_of).kind == "delete"


def test_one_failing_meeting_does_not_hold_up_the_others() -> None:
    good = meeting(PK="c#good", SK="c#good", CallId="good")
    bad = meeting(PK="c#bad", SK="c#bad", CallId="bad")

    class Picky(FakeBedrock):
        def ingest_knowledge_base_documents(self, **request):
            custom = request["documents"][0]["content"]["custom"]
            if custom["customDocumentIdentifier"]["id"] == index.document_id("bad"):
                raise ClientError(
                    {"Error": {"Code": "ValidationException", "Message": "no"}}, "Ingest"
                )
            return super().ingest_knowledge_base_documents(**request)

    publisher = _publisher([good, bad], bedrock=Picky())
    paused = []
    result = index.process(
        [_record("c#bad", seq="1"), _record("c#good", seq="2")], publisher, sleep=paused.append
    )
    assert result == {"batchItemFailures": [{"itemIdentifier": "1"}]}
    assert [w[1]["CallId"] for w in publisher.state.writes] == ["good"]
    assert paused == [index.RETRY_PAUSE_SECONDS]


def test_deleting_a_document_that_was_never_published_is_not_a_failure() -> None:
    class Absent(FakeBedrock):
        def delete_knowledge_base_documents(self, **request):
            self.calls.append(("delete", request))
            return {
                "documentDetails": [
                    {"status": "FAILED", "statusReason": "The document is not found."}
                ]
            }

    publisher = _publisher([], bedrock=Absent())
    assert index.process([_record("c#never", name="REMOVE")], publisher) == {
        "batchItemFailures": []
    }
    assert index._failed([{"status": "FAILED", "statusReason": "The document is not found."}]) == [
        "The document is not found."
    ]
