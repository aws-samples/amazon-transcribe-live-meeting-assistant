# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A meeting's consent evidence images are kept exactly as long as its record.

Deleting a meeting deletes them, and so does the record's expiry by its time to
live, which reaches the meeting controls function through the meetings table's
stream as a REMOVE record that DynamoDB itself made.

Same setup as test_keyframes.py: no AWS, the AppSync client and the GraphQL DSL
replaced before import; S3 is a fake versioned bucket.
"""

from __future__ import annotations

import pytest
from test_delete_metering_records import index

TTL_IDENTITY = {"type": "Service", "principalId": "dynamodb.amazonaws.com"}


def removal(call_id, sequence="1", identity=TTL_IDENTITY, sk=None):
    """A stream record of the meeting record's removal (NEW_IMAGE: keys only)."""
    pk = f"c#{call_id}"
    record = {
        "eventName": "REMOVE",
        "dynamodb": {
            "Keys": {"PK": {"S": pk}, "SK": {"S": sk if sk is not None else pk}},
            "SequenceNumber": sequence,
        },
    }
    if identity is not None:
        record["userIdentity"] = identity
    return record


class FakeVersionedBucket:
    """list_object_versions and delete_objects over a set of (key, version) pairs."""

    def __init__(self, versions, markers=(), fail_keys=()):
        self.versions = set(versions)
        self.markers = set(markers)
        self.fail_keys = set(fail_keys)

    def get_paginator(self, name):
        assert name == "list_object_versions"
        bucket = self

        class Paginator:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                yield {
                    "Versions": [
                        {"Key": k, "VersionId": v}
                        for k, v in sorted(bucket.versions)
                        if k.startswith(Prefix)
                    ],
                    "DeleteMarkers": [
                        {"Key": k, "VersionId": v}
                        for k, v in sorted(bucket.markers)
                        if k.startswith(Prefix)
                    ],
                }

        return Paginator()

    def delete_objects(self, Bucket, Delete):  # noqa: N803
        errors = []
        for entry in Delete["Objects"]:
            pair = (entry["Key"], entry["VersionId"])
            if entry["Key"] in self.fail_keys:
                errors.append({"Key": entry["Key"], "Code": "AccessDenied"})
                continue
            self.versions.discard(pair)
            self.markers.discard(pair)
        return {"Errors": errors} if errors else {}


@pytest.fixture
def bucket(monkeypatch):
    fake = FakeVersionedBucket(
        versions={
            ("lma-consent-evidence/m_1/chat.jpg", "v1"),
            ("lma-consent-evidence/m_1/chat.jpg", "v2"),
            ("lma-consent-evidence/m_10/chat.jpg", "v1"),
            ("lma-video-keyframes/m_1/k.png", "v1"),
        },
        markers={("lma-consent-evidence/m_1/old.jpg", "d1")},
    )
    monkeypatch.setattr(index, "s3_client", fake)
    # The meeting record is gone, as it is once its time to live removed it.
    monkeypatch.setattr(index, "_read_meeting", lambda call_id: None)
    fake.consents_removed = []
    monkeypatch.setattr(
        index,
        "delete_meeting_consents",
        lambda call_id, expired=False, lookups=None: (
            fake.consents_removed.append((call_id, expired)) or {}
        ),
    )
    return fake


def test_deleting_a_meeting_deletes_its_evidence_folder(monkeypatch) -> None:
    prefixes = []
    monkeypatch.setattr(
        index, "_batch_delete_prefix", lambda bucket, prefix: prefixes.append(prefix) or 2
    )
    assert index.delete_consent_evidence("m 1") == 2
    # The folder the consent resolver accepts evidence from, with a trailing
    # slash so that meeting "m 1" does not take "m 10"'s images with it.
    assert prefixes == ["lma-consent-evidence/m_1/"]


def test_a_meeting_without_evidence_deletes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(index, "_batch_delete_prefix", lambda bucket, prefix: 0)
    assert index.delete_consent_evidence("m-2") == 0


def test_an_expired_meeting_record_deletes_every_version_of_its_evidence(bucket) -> None:
    result = index.handle_meeting_stream({"Records": [removal("m 1")]})
    assert result == {"batchItemFailures": []}
    # Every version and delete marker of the meeting's folder, and nothing else:
    # not meeting "m 10"'s images, not the meeting's key frames.
    assert bucket.versions == {
        ("lma-consent-evidence/m_10/chat.jpg", "v1"),
        ("lma-video-keyframes/m_1/k.png", "v1"),
    }
    assert bucket.markers == set()


def test_an_expired_meeting_record_has_its_consents_given_in_advance_removed(bucket) -> None:
    index.handle_meeting_stream({"Records": [removal("m 1")]})
    # Without the participant list, which went with the record.
    assert bucket.consents_removed == [("m 1", True)]


def test_a_meeting_written_again_keeps_its_consents_given_in_advance(bucket, monkeypatch) -> None:
    monkeypatch.setattr(index, "_read_meeting", lambda call_id: {"PK": f"c#{call_id}"})
    index.handle_meeting_stream({"Records": [removal("m 1")]})
    assert bucket.consents_removed == []


def test_a_removal_by_a_caller_leaves_the_evidence_to_the_meetings_deletion(bucket) -> None:
    # deleteMeetings deletes the images before it deletes the record; a removal
    # DynamoDB did not make is not an expiry.
    before = set(bucket.versions)
    for identity in (None, {"type": "Service", "principalId": "other.amazonaws.com"}):
        index.handle_meeting_stream({"Records": [removal("m 1", identity=identity)]})
    assert bucket.versions == before


def test_an_expired_item_that_is_not_a_meeting_record_deletes_no_evidence(bucket) -> None:
    before = set(bucket.versions)
    index.handle_meeting_stream({"Records": [removal("m 1", sk="2026-11-02T10:00:00Z")]})
    assert bucket.versions == before


def test_a_meeting_written_again_under_the_same_id_keeps_its_evidence(bucket, monkeypatch) -> None:
    monkeypatch.setattr(index, "_read_meeting", lambda call_id: {"PK": f"c#{call_id}"})
    before = set(bucket.versions)
    assert index.handle_meeting_stream({"Records": [removal("m 1")]}) == {"batchItemFailures": []}
    assert bucket.versions == before


def test_evidence_that_could_not_be_deleted_is_reported_for_retry(bucket) -> None:
    bucket.fail_keys = {"lma-consent-evidence/m_1/chat.jpg"}
    result = index.handle_meeting_stream({"Records": [removal("m 1", "7"), removal("m 10", "8")]})
    # The failing meeting is retried; the next one in the batch is still done.
    assert result == {"batchItemFailures": [{"itemIdentifier": "7"}]}
    assert ("lma-consent-evidence/m_10/chat.jpg", "v1") not in bucket.versions


def test_expired_meetings_reached_after_the_deadline_are_reported_for_retry(bucket) -> None:
    before = set(bucket.versions)
    failures = index.handle_expired_meetings([removal("m 1", "3")], deadline=0.0)
    assert failures == [{"itemIdentifier": "3"}]
    assert bucket.versions == before
