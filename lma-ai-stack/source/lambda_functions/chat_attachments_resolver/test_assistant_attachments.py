# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the files attached to a meeting assistant conversation (no AWS calls).

Asserted here: an upload link is signed only for an Admin or a User who may read
the meeting, never for a Participant or a backend role; only for the types and
sizes the assistant reads, with the type and the exact size signed into it; under
a key built from the meeting, a hash of the caller's username, the conversation
and a new id. The read is answered to backend roles only, looks a file up under
the named requester's own folder only, and does not answer a file older than the
attachment lifetime.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["EVENT_SOURCING_TABLE"] = "calls"
os.environ["RECORDINGS_BUCKET"] = "rec-bucket"
# Signing needs credentials of some kind; nothing is sent anywhere.
os.environ.setdefault("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "example")

_SPEC = importlib.util.spec_from_file_location(
    "chat_attachments_resolver_assistant", HERE / "index.py"
)
index = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(index)

CALL = "Weekly sync - 2026-11-01"
FOLDER = "lma-assistant-attachments/Weekly_sync___2026_11_01/"
CONVERSATION = "3f2c9a4e-1b7d-4c55-9a0e-6b1f2d3c4e5f"
ADMIN = {"claims": {"cognito:groups": ["Admin"], "sub": "a"}, "username": "admin@example.com"}
OWNER = {"claims": {"sub": "o"}, "username": "owner@example.com"}
FRIEND = {"claims": {"sub": "f"}, "username": "friend@example.com"}
STRANGER = {"claims": {"sub": "x"}, "username": "x@example.com"}
LISTED_PARTICIPANT = {
    "claims": {"cognito:groups": ["Participant"], "sub": "p"},
    "username": "friend@example.com",
}
BACKEND = {"userArn": "arn:aws:sts::123456789012:assumed-role/role/session", "username": "AROA"}
NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def person(username: str) -> str:
    return hashlib.sha256(username.encode()).hexdigest()[:32]


class FakeDynamo:
    """The meeting row only: owned by owner@, shared with friend@."""

    def __init__(self, transcript_deleted: bool = False, scope: Optional[str] = None) -> None:
        self.transcript_deleted = transcript_deleted
        self.scope = scope

    def get_item(self, **kwargs):
        assert kwargs["Key"]["PK"]["S"] == f"c#{CALL}"
        item = {
            "Owner": {"S": "owner@example.com"},
            "SharedWith": {"S": "[friend@example.com]"},
        }
        if self.transcript_deleted:
            item["TranscriptDeletedAt"] = {"S": "2026-11-01T11:00:00Z"}
            if self.scope:
                item["TranscriptDeletionScope"] = {"S": self.scope}
        return {"Item": item}


class FakeS3Head:
    """head_object over a dict of key -> (LastModified, ContentType, ContentLength)."""

    def __init__(self, objects: Dict[str, tuple]) -> None:
        self.objects = objects
        self.asked: List[str] = []

    def __call__(self, Bucket: str, Key: str):  # noqa: N803 - boto3's argument names
        assert Bucket == "rec-bucket"
        self.asked.append(Key)
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        modified, content_type, length = self.objects[Key]
        return {"LastModified": modified, "ContentType": content_type, "ContentLength": length}


@pytest.fixture(autouse=True)
def tables(monkeypatch):
    monkeypatch.setattr(index, "DYNAMODB", FakeDynamo())
    monkeypatch.setattr(index, "RECORDINGS_BUCKET", "rec-bucket")


def upload(identity, **overrides):
    data = {
        "CallId": CALL,
        "ConversationId": CONVERSATION,
        "ContentType": "application/pdf",
        "Size": 1234,
        **overrides,
    }
    return index.handler(
        {
            "info": {"fieldName": "createAssistantAttachmentUpload"},
            "identity": identity,
            "arguments": {"input": data},
        },
        None,
    )


def read(identity, requester="owner@example.com", attachment_id="abcDEF123_-xyz", **overrides):
    arguments = {
        "callId": CALL,
        "conversationId": CONVERSATION,
        "attachmentId": attachment_id,
        "requester": requester,
        **overrides,
    }
    return index.handler(
        {
            "info": {"fieldName": "getAssistantAttachment"},
            "identity": identity,
            "arguments": arguments,
        },
        None,
    )


# ── the upload ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("identity", [ADMIN, OWNER, FRIEND], ids=["admin", "owner", "shared-with"])
def test_an_admin_or_user_who_may_read_the_meeting_gets_an_upload_link(identity):
    answer = upload(identity)
    url = urlparse(answer["UploadUrl"])
    key = url.path.lstrip("/")
    assert key == f"{FOLDER}{person(identity['username'])}/{CONVERSATION}/{answer['AttachmentId']}"
    assert url.hostname == f"rec-bucket.s3.{index.REGION}.amazonaws.com"
    query = parse_qs(url.query)
    assert query["X-Amz-SignedHeaders"] == ["content-length;content-type;host"]
    assert query["X-Amz-Expires"] == [str(index.UPLOAD_LINK_SECONDS)]
    assert answer["ContentType"] == "application/pdf" and answer["Size"] == 1234
    assert answer["ConversationId"] == CONVERSATION
    assert index.ATTACHMENT_ID.match(answer["AttachmentId"])


def test_the_key_holds_no_username():
    answer = upload(OWNER)
    assert "owner" not in urlparse(answer["UploadUrl"]).path


def test_each_upload_gets_its_own_id():
    assert upload(OWNER)["AttachmentId"] != upload(OWNER)["AttachmentId"]


def test_the_upload_expires_a_day_after_it_is_signed():
    answer = index.create_assistant_attachment_upload(
        {
            "input": {
                "CallId": CALL,
                "ConversationId": CONVERSATION,
                "ContentType": "image/png",
                "Size": 5,
            }
        },
        index.caller_of({"identity": OWNER}),
        now=NOW,
    )
    assert answer["ExpiresAt"] == "2026-11-02T12:00:00.000Z"


@pytest.mark.parametrize("scope", [None, "everything", "raw_content"])
def test_no_file_is_taken_once_the_meetings_transcript_is_deleted(monkeypatch, scope):
    monkeypatch.setattr(index, "DYNAMODB", FakeDynamo(transcript_deleted=True, scope=scope))
    with pytest.raises(index.ForbiddenError, match="transcript has been deleted"):
        upload(OWNER)


def test_a_user_who_may_not_read_the_meeting_is_refused():
    with pytest.raises(index.ForbiddenError):
        upload(STRANGER)


def test_a_participant_is_refused_even_for_a_meeting_shared_with_them():
    with pytest.raises(index.ForbiddenError):
        upload(LISTED_PARTICIPANT)


def test_a_backend_role_gets_no_upload_link():
    with pytest.raises(index.ForbiddenError):
        upload(BACKEND)


@pytest.mark.parametrize(
    "content_type",
    [
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.ms-powerpoint",
        "image/svg+xml",
        "text/html",
        "application/octet-stream",
        "",
        None,
    ],
)
def test_a_type_the_assistant_does_not_read_is_refused(content_type):
    with pytest.raises(index.BadRequestError):
        upload(OWNER, ContentType=content_type)


@pytest.mark.parametrize(
    "content_type, size",
    [
        ("image/png", 3_750_001),
        ("image/webp", 4_000_000),
        ("application/pdf", 4_500_001),
        ("text/csv", 9_000_000),
    ],
)
def test_a_file_larger_than_its_types_limit_is_refused(content_type, size):
    with pytest.raises(index.BadRequestError):
        upload(OWNER, ContentType=content_type, Size=size)


@pytest.mark.parametrize(
    "content_type, size", [("image/jpeg", 3_750_000), ("text/markdown", 4_500_000)]
)
def test_a_file_at_its_types_limit_is_signed(content_type, size):
    assert upload(OWNER, ContentType=content_type, Size=size)["Size"] == size


@pytest.mark.parametrize("size", [0, -1, True, 1.5, "10", None])
def test_a_size_that_is_not_a_positive_number_of_bytes_is_refused(size):
    with pytest.raises(index.BadRequestError):
        upload(OWNER, Size=size)


@pytest.mark.parametrize(
    "conversation", ["short", "../x/../y", "a" * 65, "has space here", "", None]
)
def test_a_conversation_id_that_is_not_one_is_refused(conversation):
    with pytest.raises(index.BadRequestError):
        upload(OWNER, ConversationId=conversation)


# ── the read, for the meeting assistant ─────────────────────────────────────


def stored(username="owner@example.com", attachment_id="abcDEF123_-xyz"):
    return f"{FOLDER}{person(username)}/{CONVERSATION}/{attachment_id}"


def test_the_backend_reads_the_requesters_own_file_with_a_signed_link(monkeypatch):
    head = FakeS3Head({stored(): (NOW - timedelta(hours=1), "application/pdf", 1234)})
    monkeypatch.setattr(index.S3, "head_object", head)
    answer = index.get_assistant_attachment(
        {
            "callId": CALL,
            "conversationId": CONVERSATION,
            "attachmentId": "abcDEF123_-xyz",
            "requester": "owner@example.com",
        },
        index.caller_of({"identity": BACKEND}),
        now=NOW,
    )
    assert head.asked == [stored()]
    assert answer["ContentType"] == "application/pdf" and answer["Size"] == 1234
    assert answer["ExpiresAt"] == "2026-11-02T11:00:00.000Z"
    assert urlparse(answer["DownloadUrl"]).path.lstrip("/") == stored()


@pytest.mark.parametrize("scope", [None, "everything"])
def test_no_file_is_answered_once_the_meetings_transcript_is_deleted(monkeypatch, scope):
    head = FakeS3Head({stored(): (NOW, "application/pdf", 1234)})
    monkeypatch.setattr(index.S3, "head_object", head)
    monkeypatch.setattr(index, "DYNAMODB", FakeDynamo(transcript_deleted=True, scope=scope))
    assert read(BACKEND) is None
    assert head.asked == []


def test_a_file_kept_by_a_deletion_of_the_transcript_alone_is_still_answered(monkeypatch):
    head = FakeS3Head({stored(): (NOW, "application/pdf", 1234)})
    monkeypatch.setattr(index.S3, "head_object", head)
    monkeypatch.setattr(index, "DYNAMODB", FakeDynamo(transcript_deleted=True, scope="raw_content"))
    answer = index.get_assistant_attachment(
        {
            "callId": CALL,
            "conversationId": CONVERSATION,
            "attachmentId": "abcDEF123_-xyz",
            "requester": "owner@example.com",
        },
        index.caller_of({"identity": BACKEND}),
        now=NOW,
    )
    assert answer["Size"] == 1234 and answer["DownloadUrl"]


def test_another_persons_file_is_never_found(monkeypatch):
    head = FakeS3Head({stored("owner@example.com"): (NOW, "application/pdf", 1234)})
    monkeypatch.setattr(index.S3, "head_object", head)
    assert read(BACKEND, requester="friend@example.com") is None
    assert head.asked == [stored("friend@example.com")]


def test_a_file_older_than_the_lifetime_is_not_answered(monkeypatch):
    head = FakeS3Head({stored(): (NOW - timedelta(hours=24), "application/pdf", 1234)})
    monkeypatch.setattr(index.S3, "head_object", head)
    arguments = {
        "callId": CALL,
        "conversationId": CONVERSATION,
        "attachmentId": "abcDEF123_-xyz",
        "requester": "owner@example.com",
    }
    caller = index.caller_of({"identity": BACKEND})
    assert index.get_assistant_attachment(arguments, caller, now=NOW) is None
    assert (
        index.get_assistant_attachment(arguments, caller, now=NOW - timedelta(seconds=1))
        is not None
    )


def test_a_stored_file_of_a_type_or_size_not_read_gets_no_link(monkeypatch):
    head = FakeS3Head(
        {
            stored(attachment_id="big"): (NOW, "image/png", 3_750_001),
            stored(attachment_id="html"): (NOW, "text/html", 10),
        }
    )
    monkeypatch.setattr(index.S3, "head_object", head)
    for attachment_id in ("big", "html"):
        answer = index.get_assistant_attachment(
            {
                "callId": CALL,
                "conversationId": CONVERSATION,
                "attachmentId": attachment_id,
                "requester": "owner@example.com",
            },
            index.caller_of({"identity": BACKEND}),
            now=NOW,
        )
        assert answer["DownloadUrl"] is None, attachment_id


@pytest.mark.parametrize(
    "identity", [ADMIN, OWNER, LISTED_PARTICIPANT], ids=["admin", "owner", "participant"]
)
def test_a_signed_in_caller_is_refused_the_read(monkeypatch, identity):
    monkeypatch.setattr(
        index.S3, "head_object", FakeS3Head({stored(): (NOW, "application/pdf", 1)})
    )
    with pytest.raises(index.ForbiddenError):
        read(identity, requester=identity["username"])


@pytest.mark.parametrize(
    "overrides",
    [
        {"requester": ""},
        {"requester": None},
        {"attachmentId": "../other"},
        {"conversationId": "x/../../y"},
    ],
)
def test_the_read_refuses_arguments_that_name_no_file(monkeypatch, overrides):
    head = FakeS3Head({})
    monkeypatch.setattr(index.S3, "head_object", head)
    arguments = {"requester": "owner@example.com", **overrides}
    with pytest.raises(index.BadRequestError):
        read(BACKEND, **arguments)
    assert head.asked == []


def test_an_error_other_than_absence_is_raised(monkeypatch):
    def failing(**_kwargs: Any):
        raise ClientError({"Error": {"Code": "SlowDown", "Message": "x"}}, "HeadObject")

    monkeypatch.setattr(index.S3, "head_object", failing)
    with pytest.raises(ClientError):
        read(BACKEND)


def test_another_field_is_still_refused():
    with pytest.raises(index.BadRequestError):
        index.handler(
            {"info": {"fieldName": "deleteCall"}, "identity": ADMIN, "arguments": {}}, None
        )
