#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Publish LMA meeting summaries to the AWS Context knowledge base.

Created only when the stack is deployed with ``EnableAwsContext`` (see
docs/aws-context.md). Reads the meeting table's stream: a meeting record that
holds a summary, a meeting record removed (deleted, or expired by its time to
live), and an ended meeting record without a summary. For each meeting in a
batch it reads the record as it is now and decides, from it and from what it
last published (``STATE_TABLE``), whether to ingest the summary, delete it, or
do nothing.

Who may read a published summary is the meeting's own reader set, as LMA
decides it, turned into the document's access control list (one ``USER``
``ALLOW`` entry per reader, by verified email):

* the meeting's ``Owner``, when it names an account that is not a Participant;
  the fallback owner ``system@lma.aws`` names no one, and a meeting with no
  owner is not published (and is removed if it was);
* each ``SharedWith`` entry, read with the shared ``shared_with_entries`` rule,
  kept only when it is exactly an account's username, as LMA's own comparison
  is, and, unless ``INCLUDE_PARTICIPANTS`` is ``true``, only when that account
  is not a Participant;
* never the Admin group: an Admin's standing to read every meeting stays inside
  LMA.

A document is ingested again only when its readers or its text changed, which
the digest kept in ``STATE_TABLE`` tells.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote

import boto3
from botocore.exceptions import ClientError

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

#: The Owner a meeting is given when its start names nobody
#: (call_event_processor/pure.py): no account, so no reader.
SYSTEM_OWNER = "system@lma.aws"
ADMIN = "Admin"
PARTICIPANT = "Participant"
#: The most readers one document is published with. A meeting with more is not
#: published (and is removed if it was), rather than published to some of them.
MAX_READERS = 100
#: The most characters of summary text one document holds.
MAX_TEXT_CHARS = 50000
MEETING_PREFIX = "c#"
#: How long the record of a published document outlives its meeting record.
STATE_GRACE_SECONDS = 7 * 24 * 3600

# BEGIN shared_with_entries -- one text in every Lambda that reads SharedWith;
# lma-ai-stack/test/test_shared_with_access.py holds the copies to it.
# The entries of a SharedWith value, read as the AppSync resolvers read them
# (the "SharedWith entries" VTL block and sharedWithEntries in the JS
# resolvers): a list, tuple or set holds one entry per string element, and a
# string -- comma-separated or "[a, b]" -- is split at every "[", "]" and ",".
# Those three characters only ever separate entries, so a list element that
# contains one is not an entry. Each entry is put in its canonical form
# (canonical_recipient) and empty ones dropped; membership is then a
# comparison of whole canonical entries.
#: The Unicode categories canonical_recipient removes from both ends of an
#: entry: separators (Zs, Zl, Zp), control (Cc) and format (Cf) characters, the
#: classes the templates' [\p{Z}\p{Cc}\p{Cf}] names.
RECIPIENT_LAYOUT_CATEGORIES = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})


def canonical_recipient(text: str) -> str:
    """``text`` without separator, control or format characters at either end."""
    import unicodedata

    start, end = 0, len(text)
    while start < end and unicodedata.category(text[start]) in RECIPIENT_LAYOUT_CATEGORIES:
        start += 1
    while end > start and unicodedata.category(text[end - 1]) in RECIPIENT_LAYOUT_CATEGORIES:
        end -= 1
    return text[start:end]


def shared_with_entries(value: object) -> list:
    """The canonical, non-empty entries of a SharedWith value."""
    if isinstance(value, str):
        parts = value.replace("[", ",").replace("]", ",").split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = [
            part
            for part in value
            if isinstance(part, str) and not any(separator in part for separator in "[],")
        ]
    else:
        return []
    entries = [canonical_recipient(part) for part in parts]
    return [entry for entry in entries if entry]


# END shared_with_entries


class TooManyReaders(ValueError):
    """The meeting has more readers than one document is published with."""


@dataclass(frozen=True)
class Account:
    """One user pool account, as the publisher needs it."""

    username: str
    email: str
    role: str


class Directory:
    """The user pool's accounts, looked up by the exact username an entry names.

    ``account`` returns None for an entry that is not exactly an account's
    username (LMA compares owner and sharing entries exactly), for a disabled
    account and for one without a verified email. Answers are kept for the
    life of one batch.
    """

    def __init__(self, cognito: Any, user_pool_id: str) -> None:
        self._cognito = cognito
        self._pool = user_pool_id
        self._known: Dict[str, Optional[Account]] = {}

    def account(self, entry: str) -> Optional[Account]:
        if entry not in self._known:
            self._known[entry] = self._look_up(entry)
        return self._known[entry]

    def _look_up(self, entry: str) -> Optional[Account]:
        try:
            user = self._cognito.admin_get_user(UserPoolId=self._pool, Username=entry)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "UserNotFoundException":
                return None
            raise
        if user.get("Username") != entry or not user.get("Enabled", True):
            return None
        attributes = {a.get("Name"): a.get("Value") for a in user.get("UserAttributes") or []}
        email = attributes.get("email") or ""
        if not email or attributes.get("email_verified") != "true":
            return None
        groups = [
            g.get("GroupName")
            for g in self._cognito.admin_list_groups_for_user(
                UserPoolId=self._pool, Username=entry, Limit=60
            ).get("Groups")
            or []
        ]
        role = ADMIN if ADMIN in groups else PARTICIPANT if PARTICIPANT in groups else "User"
        return Account(username=entry, email=email, role=role)


def meeting_readers(
    record: Mapping[str, Any],
    account_of: Callable[[str], Optional[Account]],
    *,
    include_participants: bool = False,
) -> List[str]:
    """The verified emails allowed to read the meeting's published summary, owner first.

    Empty when the meeting has no owner who is an account: it is then not
    published, and removed if it was. TooManyReaders past MAX_READERS.
    """
    owner = record.get("Owner")
    owner = canonical_recipient(owner) if isinstance(owner, str) else ""
    if not owner or owner.lower() == SYSTEM_OWNER:
        return []
    owner_account = account_of(owner)
    # LMA does not give a Participant its own meetings (strands_chat_interface
    # and the resolvers check owner and role together).
    if owner_account is None or owner_account.role == PARTICIPANT:
        return []
    readers = [owner_account.email]
    seen = {owner_account.email.lower()}
    for entry in shared_with_entries(record.get("SharedWith")):
        account = account_of(entry)
        if account is None:
            continue
        if account.role == PARTICIPANT and not include_participants:
            continue
        if account.email.lower() in seen:
            continue
        seen.add(account.email.lower())
        readers.append(account.email)
    if len(readers) > MAX_READERS:
        raise TooManyReaders(
            f"{len(readers)} readers; a document is published to at most {MAX_READERS}"
        )
    return readers


def summary_text(value: Any) -> str:
    """The summary's text: each section of a JSON summary under its heading, else as written."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        parts = [
            f"## {key}\n\n{str(text).strip()}"
            for key, text in parsed.items()
            if text is not None and str(text).strip()
        ]
        return "\n\n".join(parts)
    return value.strip()


def document_text(record: Mapping[str, Any], summary: str) -> str:
    """The published document: what the meeting is, then its summary."""
    lines = [f"LMA meeting: {record.get('CallId', '')}"]
    if record.get("CreatedAt"):
        lines.append(f"Started: {record['CreatedAt']}")
    text = "\n".join(lines) + "\n\n" + summary
    return text[:MAX_TEXT_CHARS]


def document_id(call_id: str) -> str:
    """The knowledge base document id of a meeting's summary (CallIds hold spaces and punctuation)."""
    return "lma-summary-" + hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:40]


def digest(readers: Iterable[str], text: str) -> str:
    """What a published document is: its readers (in any order and case) and its text."""
    canonical = json.dumps(
        {
            "readers": sorted(r.lower() for r in readers),
            "text": hashlib.sha256(text.encode()).hexdigest(),
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def meeting_url(web_app_url: str, call_id: str) -> str:
    """The meeting's page in this deployment's web UI."""
    if not web_app_url:
        return ""
    return f"{web_app_url.rstrip('/')}/#/calls/{quote(call_id, safe='')}"


@dataclass
class Plan:
    """What to do for one meeting: ``ingest``, ``delete`` or ``none``."""

    kind: str
    readers: List[str]
    text: str = ""
    digest: str = ""
    reason: str = ""


def plan(
    record: Optional[Mapping[str, Any]],
    published_digest: str,
    account_of: Callable[[str], Optional[Account]],
    *,
    include_participants: bool = False,
) -> Plan:
    """What to do for a meeting, given its record now and the digest last published ('' for none)."""

    def remove(reason: str) -> Plan:
        return Plan("delete" if published_digest else "none", [], reason=reason)

    if not record:
        # Deleted whether or not a digest is recorded: the record of what was
        # published may already be gone (it expires after the meeting does,
        # but time-to-live deletion is not prompt), and deleting a document
        # that is not there changes nothing.
        return Plan("delete", [], reason="meeting removed")
    summary = summary_text(record.get("CallSummaryText"))
    if not summary:
        return remove("no summary")
    try:
        readers = meeting_readers(record, account_of, include_participants=include_participants)
    except TooManyReaders as error:
        return remove(str(error))
    if not readers:
        return remove("no owner to grant")
    text = document_text(record, summary)
    current = digest(readers, text)
    if current == published_digest:
        return Plan("none", readers, text, current, "already current")
    return Plan(
        "ingest", readers, text, current, "readers or text changed" if published_digest else "new"
    )


def ingest_request(
    *,
    knowledge_base_id: str,
    data_source_id: str,
    record: Mapping[str, Any],
    text: str,
    readers: List[str],
    web_app_url: str,
    deployment: str,
) -> Dict[str, Any]:
    """The IngestKnowledgeBaseDocuments parameters for one meeting's summary."""
    call_id = str(record["CallId"])
    attributes = [
        ("CallId", call_id),
        ("CreatedAt", str(record.get("CreatedAt") or "")),
        ("LmaDeployment", deployment),
        ("MeetingUrl", meeting_url(web_app_url, call_id)),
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
                        "inlineContent": {"type": "TEXT", "textContent": {"data": text}},
                    },
                },
                "metadata": {
                    "type": "IN_LINE_ATTRIBUTE",
                    "inlineAttributes": [
                        {"key": key, "value": {"type": "STRING", "stringValue": value}}
                        for key, value in attributes
                        if value
                    ],
                    "accessControlList": [
                        {"name": email, "type": "USER", "access": "ALLOW"} for email in readers
                    ],
                },
            }
        ],
    }


def delete_request(*, knowledge_base_id: str, data_source_id: str, call_id: str) -> Dict[str, Any]:
    """The DeleteKnowledgeBaseDocuments parameters for one meeting's summary."""
    return {
        "knowledgeBaseId": knowledge_base_id,
        "dataSourceId": data_source_id,
        "documentIdentifiers": [
            {"dataSourceType": "CUSTOM", "custom": {"id": document_id(call_id)}}
        ],
    }


class PublishFailed(RuntimeError):
    """The knowledge base did not accept a document change."""


def _failed(details: Any, *, deleting: bool = False) -> List[str]:
    """The reasons of the documents the knowledge base refused.

    Deleting a document that is not there is not a refusal: a removed meeting's
    document is deleted whether or not it was ever published, and the knowledge
    base answers FAILED, "The document is not found.", for one that was not
    (measured).
    """
    reasons = []
    for detail in details or []:
        if str(detail.get("status") or "").upper() != "FAILED":
            continue
        reason = str(detail.get("statusReason") or detail.get("status"))
        if deleting and "not found" in reason.lower():
            continue
        reasons.append(reason)
    return reasons


class Publisher:
    """Applies plans to the knowledge base and records what was published."""

    def __init__(
        self,
        *,
        bedrock: Any,
        meetings: Any,
        state: Any,
        directory: Directory,
        knowledge_base_id: str,
        data_source_id: str,
        web_app_url: str,
        deployment: str,
        include_participants: bool,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.bedrock = bedrock
        self.meetings = meetings
        self.state = state
        self.directory = directory
        self.kb = knowledge_base_id
        self.ds = data_source_id
        self.web_app_url = web_app_url
        self.deployment = deployment
        self.include_participants = include_participants
        self.clock = clock

    def meeting(self, call_id: str) -> Optional[Dict[str, Any]]:
        key = f"{MEETING_PREFIX}{call_id}"
        return self.meetings.get_item(Key={"PK": key, "SK": key}, ConsistentRead=True).get("Item")

    def published(self, call_id: str) -> str:
        item = self.state.get_item(Key={"CallId": call_id}, ConsistentRead=True).get("Item") or {}
        return str(item.get("Digest") or "")

    def sync(self, call_id: str) -> Plan:
        """Bring one meeting's published summary in line with its record."""
        record = self.meeting(call_id)
        current = plan(
            record,
            self.published(call_id),
            self.directory.account,
            include_participants=self.include_participants,
        )
        if current.kind == "ingest":
            response = self.bedrock.ingest_knowledge_base_documents(
                **ingest_request(
                    knowledge_base_id=self.kb,
                    data_source_id=self.ds,
                    record=record,
                    text=current.text,
                    readers=current.readers,
                    web_app_url=self.web_app_url,
                    deployment=self.deployment,
                )
            )
            failed = _failed(response.get("documentDetails"))
            if failed:
                raise PublishFailed(f"ingest refused: {failed[0]}")
            item = {
                "CallId": call_id,
                "Digest": current.digest,
                "DocumentId": document_id(call_id),
                "Readers": len(current.readers),
                "PublishedAt": int(self.clock()),
            }
            expires = record.get("ExpiresAfter")
            if expires is not None:
                # After the meeting record, so the record of what was published
                # is still there when the meeting's removal is read.
                item["ExpiresAfter"] = int(expires) + STATE_GRACE_SECONDS
            self.state.put_item(Item=item)
        elif current.kind == "delete":
            try:
                response = self.bedrock.delete_knowledge_base_documents(
                    **delete_request(
                        knowledge_base_id=self.kb, data_source_id=self.ds, call_id=call_id
                    )
                )
                failed = _failed(response.get("documentDetails"), deleting=True)
                if failed:
                    raise PublishFailed(f"delete refused: {failed[0]}")
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
                    raise
            self.state.delete_item(Key={"CallId": call_id})
        LOGGER.info(
            "AWS Context: %s (%s, %d readers)", current.kind, current.reason, len(current.readers)
        )
        return current


def meeting_call_id(record: Mapping[str, Any]) -> Optional[str]:
    """The CallId of a stream record about a meeting record (PK = SK = c#<CallId>), else None."""
    keys = (record.get("dynamodb") or {}).get("Keys") or {}
    pk = (keys.get("PK") or {}).get("S") or ""
    sk = (keys.get("SK") or {}).get("S") or ""
    if not pk.startswith(MEETING_PREFIX) or pk != sk or len(pk) == len(MEETING_PREFIX):
        return None
    return pk[len(MEETING_PREFIX) :]


#: How long a failed batch waits before it is reported. The event source mapping
#: retries a stream batch at once, and without a pause its retries
#: (MaximumRetryAttempts) would all be spent within seconds (measured while a
#: role policy was still propagating). With it they span a few minutes.
RETRY_PAUSE_SECONDS = 15


def process(
    records: List[Mapping[str, Any]],
    publisher: Publisher,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Sync each meeting the batch names once, in stream order.

    Every meeting is tried, so one that fails does not hold up the others. The
    batch is reported as failed from the first record of the first meeting that
    failed; the meetings after it that succeeded are then found current again.
    """
    first: Dict[str, str] = {}
    for record in records:
        call_id = meeting_call_id(record)
        if call_id is not None and call_id not in first:
            first[call_id] = str((record.get("dynamodb") or {}).get("SequenceNumber") or "")
    failed: List[str] = []
    for call_id, sequence in first.items():
        try:
            publisher.sync(call_id)
        except Exception:  # pylint: disable=broad-except
            LOGGER.exception("AWS Context: publishing a meeting failed")
            failed.append(sequence)
    if not failed:
        return {"batchItemFailures": []}
    sleep(RETRY_PAUSE_SECONDS)
    return {"batchItemFailures": [{"itemIdentifier": failed[0]}]}


_PUBLISHER: Optional[Publisher] = None
_COGNITO: Any = None


def _publisher() -> Publisher:
    global _PUBLISHER, _COGNITO  # pylint: disable=global-statement
    if _PUBLISHER is None:
        dynamodb = boto3.resource("dynamodb")
        _COGNITO = boto3.client("cognito-idp")
        _PUBLISHER = Publisher(
            bedrock=boto3.client("bedrock-agent"),
            meetings=dynamodb.Table(os.environ["EVENT_SOURCING_TABLE"]),
            state=dynamodb.Table(os.environ["STATE_TABLE"]),
            directory=Directory(_COGNITO, os.environ["USER_POOL_ID"]),
            knowledge_base_id=os.environ["KNOWLEDGE_BASE_ID"],
            data_source_id=os.environ["DATA_SOURCE_ID"],
            web_app_url=os.environ.get("WEB_APP_URL", ""),
            deployment=os.environ.get("DEPLOYMENT_NAME", ""),
            include_participants=os.environ.get("INCLUDE_PARTICIPANTS", "false") == "true",
        )
    else:
        # A fresh directory per batch: an account's role or email can change.
        _PUBLISHER.directory = Directory(_COGNITO, os.environ["USER_POOL_ID"])
    return _PUBLISHER


def handler(event: Mapping[str, Any], _context: Any) -> Dict[str, Any]:
    """The meeting table's stream (filtered to meeting records by the event source mapping)."""
    return process(list(event.get("Records") or []), _publisher())
