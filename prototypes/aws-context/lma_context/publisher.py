"""Publish LMA meetings to a Bedrock Managed Knowledge Base that AWS Context reads.

A Managed Knowledge Base *custom* data source with ``aclEnabled`` takes each
document and its ACL in one ``IngestKnowledgeBaseDocuments`` call and needs no
sync. An AWS Context ``BEDROCK_KNOWLEDGE_BASE`` connection reads it, copies each
document's ACL onto the graph nodes extracted from it, and confirms with the
knowledge base, per result, that the requesting user may read the document.

LMA calls the publisher at the points where a meeting's published content or
its reader set changes:

* the summary is written (``bedrock_summary_lambda.write_to_s3``);
* the meeting is shared or unshared (the share resolvers);
* the meeting, or its transcript, is deleted, or reaches its retention period.

``plan`` decides what to do from the meeting record and the digest of the ACL
last published, so a sharing change re-publishes only when the reader set
actually changed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field

from .acl import acl_digest, inline_acl, meeting_readers

# IngestKnowledgeBaseDocuments and DeleteKnowledgeBaseDocuments take 1-10 documents.
MAX_DOCUMENTS_PER_CALL = 10


def document_id(call_id: str, part: str = "summary") -> str:
    """The custom document id for one part of a meeting.

    CallIds contain spaces and punctuation, so the id is derived; the CallId is
    carried as an attribute for citation.
    """
    digest = hashlib.sha256(call_id.encode()).hexdigest()[:40]
    return f"lma-{part}-{digest}"


@dataclass
class Action:
    kind: str  # "ingest" | "delete" | "none"
    readers: list[str] = field(default_factory=list)
    digest: str = ""
    reason: str = ""


def plan(
    record: dict | None,
    *,
    has_summary: bool,
    published_digest: str = "",
    include_participants: bool = False,
    role_of: Callable[[str], str] | None = None,
) -> Action:
    """What to do for a meeting, given its record and the ACL digest last published."""
    if not record:
        return Action("delete" if published_digest else "none", reason="meeting deleted")
    readers = meeting_readers(record, include_participants=include_participants, role_of=role_of)
    if not readers or not has_summary:
        why = "no owner to grant" if not readers else "no summary to publish"
        return Action("delete" if published_digest else "none", reason=why)
    digest = acl_digest(readers)
    if digest == published_digest:
        return Action("none", readers, digest, "already current")
    return Action("ingest", readers, digest, "new" if not published_digest else "readers changed")


def ingest_request(
    *,
    knowledge_base_id: str,
    data_source_id: str,
    record: dict,
    summary_text: str,
    readers: list[str],
    meeting_url: str,
    deployment: str,
) -> dict:
    """The IngestKnowledgeBaseDocuments parameters for a meeting's summary."""
    call_id = record["CallId"]
    attributes = [
        ("CallId", call_id),
        ("CreatedAt", str(record.get("CreatedAt", ""))),
        ("LmaDeployment", deployment),
        ("MeetingUrl", meeting_url),
    ]
    return {
        "knowledgeBaseId": knowledge_base_id,
        "dataSourceId": data_source_id,
        "documents": [
            {
                "content": {
                    "dataSourceType": "CUSTOM",
                    "custom": {
                        "customDocumentIdentifier": {"id": document_id(call_id)},
                        "sourceType": "IN_LINE",
                        "inlineContent": {"type": "TEXT", "textContent": {"data": summary_text}},
                    },
                },
                "metadata": {
                    "type": "IN_LINE_ATTRIBUTE",
                    "inlineAttributes": [
                        {"key": key, "value": {"type": "STRING", "stringValue": value}}
                        for key, value in attributes
                        if value
                    ],
                    "accessControlList": inline_acl(readers),
                },
            }
        ],
    }


def delete_request(*, knowledge_base_id: str, data_source_id: str, call_ids: list[str]) -> dict:
    """The DeleteKnowledgeBaseDocuments parameters for up to ten meetings."""
    if not 1 <= len(call_ids) <= MAX_DOCUMENTS_PER_CALL:
        raise ValueError(f"1 to {MAX_DOCUMENTS_PER_CALL} meetings per call")
    return {
        "knowledgeBaseId": knowledge_base_id,
        "dataSourceId": data_source_id,
        "documentIdentifiers": [
            {"dataSourceType": "CUSTOM", "custom": {"id": document_id(call_id)}} for call_id in call_ids
        ],
    }
