#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""A meeting's files as one ZIP archive, built in the background.

Four entry points share this function:

* ``Mutation.prepareMeetingArchive(CallId, Contents)`` -- the AppSync resolver.
  It answers the callers ``getCall`` answers (an Admin, the meeting's owner,
  somebody it is shared with, or a backend role signing with IAM), records the
  request as a status object, invokes this function again asynchronously to
  build the archive, and returns at once: an AppSync resolver has 30 seconds.
* ``Query.getMeetingArchive(CallId, ArchiveId)`` -- the same access rule, plus
  the archive must be one the caller asked for (an Admin may read any). Returns
  the status, and once the archive is ready a GET link signed for
  :data:`LINK_SECONDS`.
* ``{"Trigger": "build", "CallId", "ArchiveId"}`` with no identity -- the
  second leg, invoked only by this function, which builds the archive.
* ``{"Trigger": "export", "CallId", "Include", "identity"}`` -- the MCP server's
  get_meeting_export, invoked with the MCP caller's identity, to which the
  ``getCall`` rule is applied as to an AppSync caller. Answers with the meeting
  export itself, or, when that is larger than :data:`EXPORT_INLINE_BYTES` as
  the MCP server encodes it, with a GET link to it signed for
  :data:`EXPORT_LINK_SECONDS`.

``Contents`` is EVERYTHING (the summary as HTML and Markdown, the transcript as
text and HTML unless it was deleted under the Retention settings, every audio
and video recording, the key frames, the chat attachments, the meeting's
details as JSON, the consent record and its evidence for the meeting's owner
or an Admin, and README.md listing every file and anything left out and why),
KEY_FRAMES or CHAT_ATTACHMENTS (those files and README.md), or EXPORT: the
meeting export alone, one JSON file (export.py, docs/meeting-export.md), which
EVERYTHING also holds as ``meeting-export.json``.

The archive is streamed: each object is read from S3 in chunks of
:data:`READ_CHUNK_BYTES` into :mod:`zipfile`, which writes to
:class:`MultipartWriter`, an S3 multipart upload holding at most one part
(:data:`PART_BYTES`) in memory. ``zipfile`` writes a non-seekable stream with
data descriptors and, for the recordings, ZIP64 records, so neither the
archive nor any file in it is ever held whole in memory or on disk. An archive
whose files come to more than :data:`MAX_ARCHIVE_BYTES` is refused with a
message saying so.

Archives and their status objects are written under :data:`ARCHIVE_PREFIX`,
which the recordings bucket's lifecycle rule deletes after a day. Deleting the
meeting, or its transcript under the Retention settings, deletes the meeting's
folder there; a build that the deletion overtakes finds it when it reads the
meeting again after writing the archive, and removes the archive and its status
object itself (outlived_by, discard). Every object
read is the meeting's own: recordings named by the meeting record, and key
frames, attachments and consent evidence inside the meeting's folders. See
docs/web-ui-guide.md and docs/privacy-and-data-handling.md.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import re
import uuid
import zipfile
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Tuple
from urllib.parse import unquote, urlparse

import boto3
import export
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config as BotoCoreConfig
from botocore.exceptions import ClientError

# pylint: disable=import-error
from lma_config.transcript_deletion import drawn_content_deleted  # configuration layer
from lma_consent.summary import has_speaker_links  # configuration layer

# pylint: enable=import-error

# Stdlib logging rather than aws_lambda_powertools, which the configuration
# layer does not provide.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

CLIENT_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 3})
REGION = os.environ.get("AWS_REGION", "us-east-1")
EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
RECORDINGS_BUCKET = os.environ.get("RECORDINGS_BUCKET", "")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
ARCHIVE_PREFIX = os.environ.get("ARCHIVE_PREFIX", "lma-meeting-archives/")
AUDIO_PREFIX = os.environ.get("AUDIO_PREFIX", "lma-audio-recordings/")
VIDEO_PREFIX = os.environ.get("VIDEO_PREFIX", "lma-video-recordings/")
KEYFRAMES_PREFIX = os.environ.get("KEYFRAMES_PREFIX", "lma-video-keyframes/")
ATTACHMENTS_PREFIX = os.environ.get("ATTACHMENTS_PREFIX", "lma-chat-attachments/")
CONSENT_EVIDENCE_PREFIX = os.environ.get("CONSENT_EVIDENCE_PREFIX", "lma-consent-evidence/")
# The RecordingDeletionTrigger a meeting's deletion records (meeting_controls_resolver).
RECORDINGS_DELETED_WITH_MEETING = "meeting-deleted"
LINK_SECONDS = int(os.environ.get("LINK_SECONDS", "3600"))
#: The most an archive's files may come to (5 GiB by default).
MAX_ARCHIVE_BYTES = int(os.environ.get("MAX_ARCHIVE_BYTES", str(5 * 1024**3)))
#: The size of each multipart upload part, and so the most of the archive held in memory.
PART_BYTES = int(os.environ.get("PART_BYTES", str(16 * 1024**2)))
#: How much of an object is read from S3 at a time.
READ_CHUNK_BYTES = 1024**2
#: A build still preparing after this long has stopped (the function's timeout is 15 minutes).
STALE_SECONDS = 16 * 60

CONTENTS = ("EVERYTHING", "KEY_FRAMES", "CHAT_ATTACHMENTS", "EXPORT")
#: The release the meeting export names (its lmaVersion).
LMA_VERSION = os.environ.get("LMA_VERSION", "") or "unknown"
#: The largest meeting export the MCP server answers with itself, as it encodes
#: it: the tool result's indented JSON as a string inside the JSON-RPC answer.
#: Larger, it answers with a link; a synchronous Lambda answer holds at most 6 MB.
EXPORT_INLINE_BYTES = int(os.environ.get("EXPORT_INLINE_BYTES", "5000000"))
#: How long a link to a meeting export works.
EXPORT_LINK_SECONDS = 600
PREPARING, READY, FAILED = "PREPARING", "READY", "FAILED"
ARCHIVE_ID = re.compile(r"^[0-9a-f]{32}$")
MEDIA_EXTENSIONS = (
    ".wav",
    ".mp3",
    ".m4a",
    ".ogg",
    ".webm",
    ".mp4",
    ".mkv",
    ".jpg",
    ".jpeg",
    ".png",
)

DYNAMODB = boto3.client("dynamodb", config=CLIENT_CONFIG)
LAMBDA = boto3.client("lambda", config=CLIENT_CONFIG)
DESERIALIZER = TypeDeserializer()


def _s3_client(addressing_style: Literal["virtual", "path"]) -> Any:
    """SigV4 links on the deployment's regional endpoint, in its partition."""
    return boto3.client(
        "s3",
        region_name=REGION,
        config=BotoCoreConfig(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style, "us_east_1_regional_endpoint": "regional"},
            retries={"mode": "adaptive", "max_attempts": 3},
        ),
    )


# Virtual-hosted links, except for a bucket whose name has dots, which does not
# match S3's TLS certificate as a host name.
S3 = _s3_client("path" if "." in RECORDINGS_BUCKET else "virtual")


class ForbiddenError(Exception):
    """The caller may not see the meeting, or the archive."""


class BadRequestError(Exception):
    """An argument that cannot be used."""


class ArchiveTooLargeError(Exception):
    """The archive's files come to more than MAX_ARCHIVE_BYTES."""


def posixify_filename(filename: str) -> str:
    """The folder name producers use for a meeting; the same rule as meeting deletion."""
    name = re.sub(r"[^a-zA-Z0-9_.]", "_", filename)
    name = re.sub(r"^_+", "", name)
    return re.sub(r"_+$", "", name)


def key_in_folder(key: Any, folder: str) -> bool:
    """True when ``key`` names an object inside ``folder``, a prefix ending in "/".

    The rule is applied to the key's "/"-separated segments: every segment must
    be non-empty and neither "." nor "..". A meeting's folder name is its CallId
    made safe as a file name, which keeps dots, so a run of dots inside a
    segment is part of a name and is accepted. The same helper is copied into
    each function that checks such a key; lma-ai-stack/test/
    test_key_in_folder_copies_agree.py keeps the copies identical.
    """
    if not isinstance(key, str) or not folder.endswith("/") or not key.startswith(folder):
        return False
    return all(segment not in ("", ".", "..") for segment in key.split("/"))


def caller_of(event: Mapping[str, Any]) -> Dict[str, Any]:
    """Who is asking, from the AppSync ``identity`` block only.

    The rule ``getCall``'s resolver applies: a request signed with IAM by one of
    LMA's own roles carries an assumed-role ``userArn`` and no user-pool
    claims, and is the backend.
    """
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or identity.get("groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    user_arn = str(identity.get("userArn") or "")
    return {
        "username": str(identity.get("username") or ""),
        "subject": claims.get("sub") or identity.get("sub") or "",
        "is_admin": ADMIN_GROUP in groups,
        "is_backend": not claims and ":assumed-role/" in user_arn,
    }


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


def _plain(value: Any) -> Any:
    """A deserialized DynamoDB value with its Decimals as int or float, for JSON."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(v) for v in value)
    if isinstance(value, (bytes, bytearray)):
        return None
    return value


def _item(raw: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: _plain(DESERIALIZER.deserialize(v)) for k, v in raw.items()}


def read_meeting(call_id: str) -> Optional[Dict[str, Any]]:
    # Strongly consistent: a build reads the meeting again once its archive is
    # written, to find a deletion that has just happened (outlived_by).
    response = DYNAMODB.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
        ConsistentRead=True,
    )
    raw = response.get("Item")
    return _item(raw) if raw else None


def may_read(caller: Mapping[str, Any], meeting: Optional[Mapping[str, Any]]) -> bool:
    """The ``getCall`` rule: Admin, backend, owner, or somebody it is shared with."""
    if meeting is None:
        return False
    if caller["is_admin"] or caller["is_backend"]:
        return True
    username = caller["username"]
    owner = str(meeting.get("Owner") or "")
    return bool(username) and (
        owner == username or username in shared_with_entries(meeting.get("SharedWith"))
    )


def may_read_consent(caller: Mapping[str, Any], meeting: Mapping[str, Any]) -> bool:
    """The consent record and its evidence go only to the meeting's owner or an Admin."""
    if caller["is_admin"]:
        return True
    username = caller["username"]
    return bool(username) and str(meeting.get("Owner") or "") == username


def require_meeting(caller: Mapping[str, Any], call_id: str) -> Dict[str, Any]:
    meeting = read_meeting(call_id)
    if not may_read(caller, meeting):
        # The same answer for a meeting that does not exist as for one the
        # caller may not see, so the field cannot be used to test which exist.
        LOGGER.info("refused an archive of %s to %s", call_id, caller["subject"] or "(none)")
        raise ForbiddenError("Unauthorized: you do not have access to this meeting")
    return meeting  # type: ignore[return-value]


# --- status objects ----------------------------------------------------------


def archive_folder(call_id: str, archive_id: str) -> str:
    return f"{ARCHIVE_PREFIX}{posixify_filename(call_id)}/{archive_id}/"


def status_key(call_id: str, archive_id: str) -> str:
    return f"{archive_folder(call_id, archive_id)}status.json"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_status(status: Mapping[str, Any]) -> None:
    S3.put_object(
        Bucket=RECORDINGS_BUCKET,
        Key=status_key(status["CallId"], status["ArchiveId"]),
        Body=json.dumps(status).encode("utf-8"),
        ContentType="application/json",
    )


def read_status(call_id: str, archive_id: str) -> Optional[Dict[str, Any]]:
    """The archive's status object, or None when there is none."""
    try:
        body = S3.get_object(Bucket=RECORDINGS_BUCKET, Key=status_key(call_id, archive_id))["Body"]
    except S3.exceptions.NoSuchKey:
        return None
    except ClientError as error:
        # A missing key reads as NoSuchKey with s3:ListBucket on the prefix,
        # and as AccessDenied without it; either way there is no archive.
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "AccessDenied"):
            return None
        raise
    status = json.loads(body.read())
    # The folder is the CallId made safe as a file name, which two CallIds can
    # share ("a b" and "a_b"): a status object answers only for the meeting it
    # was written for. Every reader (prepare, getMeetingArchive, the build)
    # comes through here.
    if not isinstance(status, dict) or status.get("CallId") != call_id:
        return None
    return status


#: How long an archive already prepared is offered again instead of a new one:
#: well inside the day the lifecycle rule keeps it.
REUSE_SECONDS = 20 * 3600


def _instant(stamp: Any) -> Optional[dt.datetime]:
    """An ISO 8601 UTC time ("...Z", with or without fractions of a second), or None."""
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def built_after_last_change(found: Mapping[str, Any], meeting: Mapping[str, Any]) -> bool:
    """Whether an archive was started after the meeting record last changed, and
    after its transcript or recordings were deleted. Not every addition to a meeting changes its
    record (a new key frame or transcript segment does not), so reusable_archive
    also offers a ready archive again only once the meeting has ended."""
    started = _instant(found.get("CreatedAt"))
    if started is None:
        return False
    for attribute in ("UpdatedAt", "TranscriptDeletedAt", "RecordingsDeletedAt"):
        changed = _instant(meeting.get(attribute))
        if changed is not None and changed >= started:
            return False
    return True


def reusable_archive(
    call_id: str, status: Mapping[str, Any], meeting: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    """The caller's own archive of the same contents that is still preparing, or
    that is ready and recent, of a meeting that has ended, and was started after
    the meeting record last changed. Asking again then neither starts a second
    build nor waits, and a meeting still going on always gets a new archive of
    what it holds now."""
    folder = f"{ARCHIVE_PREFIX}{posixify_filename(call_id)}/"
    ended = meeting.get("Status") == "ENDED"
    best: Optional[Dict[str, Any]] = None
    for page in S3.get_paginator("list_objects_v2").paginate(
        Bucket=RECORDINGS_BUCKET, Prefix=folder
    ):
        for entry in page.get("Contents", []):
            parts = entry["Key"][len(folder) :].split("/")
            if len(parts) != 2 or parts[1] != "status.json" or not ARCHIVE_ID.match(parts[0]):
                continue
            found = read_status(call_id, parts[0])
            if not found or any(
                found.get(k) != status.get(k) for k in ("Contents", "RequestedBy", "IncludeConsent")
            ):
                continue
            age = _age_seconds(found.get("CreatedAt"))
            fresh = built_after_last_change(found, meeting) and (
                (found.get("Status") == PREPARING and age <= STALE_SECONDS)
                or (found.get("Status") == READY and ended and age <= REUSE_SECONDS)
            )
            if fresh and (best is None or str(found.get("CreatedAt")) > str(best.get("CreatedAt"))):
                best = found
    return best


def archive_file_name(call_id: str, contents: str) -> str:
    if contents == "EXPORT":
        return f"Meeting-{posixify_filename(call_id) or 'meeting'}-export.json"
    suffix = {
        "EVERYTHING": "",
        "KEY_FRAMES": "-key-frames",
        "CHAT_ATTACHMENTS": "-chat-attachments",
    }
    return f"Meeting-{posixify_filename(call_id) or 'meeting'}{suffix[contents]}.zip"


# --- what goes in --------------------------------------------------------------


def recording_key(url: Any, prefix: str) -> Optional[str]:
    """The key a stored recording URL names, when it is in this bucket directly under ``prefix``.

    The producers store ``https://<bucket>.s3.<region>.<suffix>/<key>``, with the
    key URL-encoded by the Virtual Participant and as-is by the transcriber, as
    meeting deletion reads it.
    """
    if not url or not isinstance(url, str) or not RECORDINGS_BUCKET:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").startswith(
        f"{RECORDINGS_BUCKET}.s3."
    ):
        return None
    key = unquote(parsed.path.lstrip("/"))
    name = key[len(prefix) :]
    if not key.startswith(prefix) or not name or "/" in name or name in (".", ".."):
        return None
    return key


def session_urls(meeting: Mapping[str, Any], single: str, many: str) -> List[str]:
    """Every session's recording URL, each once: the ``many`` list (RecordingUrls,
    VideoRecordingUrls), which a meeting the Virtual Participant joined again
    keeps and which can name one twice, then the current ``single`` one, as
    meeting deletion reads them."""
    listed = meeting.get(many)
    urls: List[str] = []
    for url in [*(listed if isinstance(listed, list) else []), meeting.get(single)]:
        if isinstance(url, str) and url and url not in urls:
            urls.append(url)
    return urls


def session_parts(meeting: Mapping[str, Any], many: str, urls: List[str]) -> List[Tuple[int, int]]:
    """(session, part) for each of ``urls`` (session_urls), in the same order.

    The session is the one stored beside the link in the ``many`` list's
    session list (RecordingUrlSessions, VideoRecordingUrlSessions). A session
    can have more than one audio file: the transcriber stores a further
    recording of a session whose stream reconnected to another task, so each
    file after a session's first is a further part of it. When any link's
    session is not known (a meeting recorded before the lists were kept, or
    a link the writer named no session for) the files are numbered in order,
    one session each, as they always were.
    """
    listed = meeting.get(many) if isinstance(meeting.get(many), list) else []
    tags = meeting.get(f"{many[:-1]}Sessions")
    tags = tags if isinstance(tags, list) and len(tags) == len(listed) else []
    known: Dict[str, int] = {}
    for url, tag in zip(listed, tags):
        if isinstance(url, str) and url not in known and isinstance(tag, int) and tag >= 1:
            known[url] = tag
    if not all(url in known for url in urls):
        return [(number, 1) for number in range(1, len(urls) + 1)]
    parts: List[Tuple[int, int]] = []
    seen: Dict[int, int] = {}
    for url in urls:
        seen[known[url]] = seen.get(known[url], 0) + 1
        parts.append((known[url], seen[known[url]]))
    return parts


def query_items(partition: str, prefix: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every item of one partition, or only those whose sort key starts with ``prefix``."""
    items: List[Dict[str, Any]] = []
    kwargs: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": {"S": partition}},
    }
    if prefix:
        kwargs["KeyConditionExpression"] = "PK = :pk AND begins_with(SK, :prefix)"
        kwargs["ExpressionAttributeValues"][":prefix"] = {"S": prefix}
    while True:
        page = DYNAMODB.query(**kwargs)
        items.extend(_item(raw) for raw in page.get("Items", []))
        if not page.get("LastEvaluatedKey"):
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def object_size(key: str) -> Optional[int]:
    """The object's size, or None when it is not there."""
    try:
        return int(S3.head_object(Bucket=RECORDINGS_BUCKET, Key=key)["ContentLength"])
    except Exception:  # noqa: BLE001 - a missing or unreadable object is left out and listed
        return None


def consent_evidence_keys(consent: Any, call_id: str) -> List[str]:
    """The evidence images the meeting's consent record names, each once: the
    S3Key of each Evidence entry whose image is still kept, inside the meeting's
    evidence folder, as meeting_consent_resolver signs them."""
    folder = f"{CONSENT_EVIDENCE_PREFIX}{posixify_filename(call_id)}/"
    keys: List[str] = []
    entries = consent.get("Evidence") if isinstance(consent, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("ImageDeletedAt"):
            continue
        key = entry.get("S3Key")
        if key_in_folder(key, folder) and key not in keys:
            keys.append(key)
    return keys


def safe_name(name: Any, fallback: str) -> str:
    """A name for a file in the archive: no folders, no control characters."""
    text = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|]+", "_", str(name or "")).strip(" .")
    return text[:120] or fallback


def extension_of(key: str, default: str = "") -> str:
    match = re.search(r"(\.[A-Za-z0-9]{1,5})$", key)
    return match.group(1).lower() if match else default


class Plan:
    """The archive's files, in order, and what was left out and why."""

    def __init__(self) -> None:
        self.files: List[Dict[str, Any]] = []
        self.left_out: List[Tuple[str, str]] = []
        self.paths: set = set()

    def _unique(self, path: str) -> str:
        if path not in self.paths:
            self.paths.add(path)
            return path
        stem, dot, ext = path.rpartition(".")
        if not dot:
            stem, ext = path, ""
        n = 2
        while True:
            candidate = f"{stem}-{n}.{ext}" if dot else f"{stem}-{n}"
            if candidate not in self.paths:
                self.paths.add(candidate)
                return candidate
            n += 1

    def add_text(self, path: str, text: str, description: str) -> None:
        data = text.encode("utf-8")
        self.files.append(
            {"path": self._unique(path), "data": data, "size": len(data), "about": description}
        )

    def add_object(self, path: str, key: str, size: int, description: str) -> str:
        unique = self._unique(path)
        self.files.append({"path": unique, "key": key, "size": size, "about": description})
        return unique

    def leave_out(self, what: str, why: str) -> None:
        self.left_out.append((what, why))

    @property
    def total(self) -> int:
        return sum(f["size"] for f in self.files)


# --- the summary and transcript, rendered here ------------------------------------

#: The order the meeting page and every summary download use (summary.js,
#: SUMMARY_SECTION_ORDER); custom sections follow in their stored order.
SECTION_ORDER = [
    ("SUMMARY", "MEETING SUMMARY", "EXECUTIVE SUMMARY"),
    ("ACTIONS", "ACTION", "ACTION ITEMS", "ACTION ITEM"),
    ("AGENDA COVERAGE", "AGENDA"),
    ("DETAILS", "DETAIL", "MEETING DETAILS", "KEY DETAILS"),
    ("CHAPTERS", "CHAPTER", "MEETING CHAPTERS"),
    (
        "SCREEN SHARE SUMMARY",
        "SCREEN SHARE",
        "SCREENSHARE SUMMARY",
        "SCREENSHARE",
        "SHARED SCREEN",
        "SHARED SCREEN SUMMARY",
        "SLIDES PRESENTED",
        "SLIDES",
    ),
    (
        "CHAT LINKS AND FILES",
        "CHAT AND SHARED LINKS",
        "CHAT SHARED LINKS",
        "CHAT AND LINKS",
        "CHAT",
        "CHAT SUMMARY",
        "SHARED LINKS",
    ),
]


def section_key(title: Any) -> str:
    text = str(title or "").upper().replace("&", " AND ")
    return re.sub(r"[^0-9A-Z]+", " ", text).strip()


SECTION_RANKS = {
    section_key(alias): rank for rank, names in enumerate(SECTION_ORDER) for alias in names
}


def summary_sections(text: Any) -> List[Tuple[str, str]]:
    """The summary's sections in reading order: [(title, markdown)]."""
    if not isinstance(text, str) or not text.strip():
        return []
    sections: List[Tuple[str, str]]
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        sections = [(str(k), str(v if v is not None else "")) for k, v in parsed.items()]
    else:
        # A summary written by hand: one section, as written.
        sections = [("Summary", text)]
    ranked = sorted(
        enumerate(sections),
        key=lambda pair: (SECTION_RANKS.get(section_key(pair[1][0]), len(SECTION_ORDER)), pair[0]),
    )
    return [section for _index, section in ranked]


KEYFRAME_REFERENCE = re.compile(r"!\[([^\]\n]*)\]\(keyframe:([A-Za-z0-9_-]{1,64})\)")
SAFE_LINK = re.compile(r"^(?:https?://|mailto:)[^\s\"'<>]+$", re.IGNORECASE)
INLINE_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\s]+)\)")
#: A file the chat section lists (bedrock_summary_lambda files_list), which the
#: meeting page opens; the archive holds the files themselves under
#: chat-attachments/, so its summary names each one by its text alone.
ATTACHMENT_LINK = re.compile(r"\[((?:\\.|[^\]\\\n])*)\]\(attachment:[A-Za-z0-9_-]{1,64}\)")


def without_attachment_links(markdown: str) -> str:
    """A section's text with each file's link written as the file's name."""
    return ATTACHMENT_LINK.sub(lambda match: match.group(1), markdown)


def summary_markdown(
    title: str, facts: List[Tuple[str, str]], sections, frames: Mapping[str, str]
) -> str:
    """The summary as Markdown; a key frame in the archive is a picture of its file."""

    def frame(match: re.Match) -> str:
        alt, frame_id = match.group(1), match.group(2)
        path = frames.get(frame_id)
        return f"![{alt}](../{path})" if path else f"({alt})"

    parts = [f"# {title}", "\n".join(f"- **{label}:** {value}" for label, value in facts)]
    if not sections:
        parts.append("## Summary\n\nNot available")
    for name, body in sections:
        text = KEYFRAME_REFERENCE.sub(frame, without_attachment_links(body)).strip()
        parts.append(f"## {name}\n\n{text}")
    return "\n\n".join(parts) + "\n"


def _inline_html(line: str, frames: Mapping[str, str]) -> str:
    """One line of Markdown as HTML: every character escaped, then bold, code,
    http(s) and mailto links, and key frames as links to their file in the archive."""
    pieces: List[str] = []
    position = 0
    pattern = re.compile(f"{KEYFRAME_REFERENCE.pattern}|{INLINE_LINK.pattern}")
    for match in pattern.finditer(line):
        pieces.append(_emphasis(html.escape(line[position : match.start()])))
        if match.group(2):
            path = frames.get(match.group(2))
            alt = html.escape(match.group(1) or "Shared screen")
            pieces.append(f'<a href="../{html.escape(path)}">{alt}</a>' if path else f"({alt})")
        else:
            label, href = match.group(3), match.group(4)
            if SAFE_LINK.match(href):
                pieces.append(
                    f'<a href="{html.escape(href, quote=True)}" rel="noopener noreferrer" target="_blank">'
                    f"{_emphasis(html.escape(label or href))}</a>"
                )
            else:
                pieces.append(_emphasis(html.escape(label or href)))
        position = match.end()
    pieces.append(_emphasis(html.escape(line[position:])))
    return "".join(pieces)


def _emphasis(escaped: str) -> str:
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)


def markdown_html(markdown: str, frames: Mapping[str, str]) -> str:
    """Markdown as escaped HTML: headings, bullet and numbered lists, paragraphs."""
    out: List[str] = []
    open_list: Optional[str] = None
    for raw in str(markdown or "").splitlines():
        line = raw.rstrip()
        bullet = re.match(r"^\s*[-*+]\s+(.*)$", line)
        number = re.match(r"^\s*\d{1,3}[.)]\s+(.*)$", line)
        kind = "ul" if bullet else "ol" if number else None
        if open_list and kind != open_list:
            out.append(f"</{open_list}>")
            open_list = None
        if kind:
            if not open_list:
                out.append(f"<{kind}>")
                open_list = kind
            out.append(f"<li>{_inline_html((bullet or number).group(1), frames)}</li>")  # type: ignore[union-attr]
            continue
        heading = re.match(r"^\s*(#{1,6})\s+(.*?)\s*#*$", line)
        if heading:
            level = min(len(heading.group(1)) + 2, 6)
            out.append(f"<h{level}>{_inline_html(heading.group(2), frames)}</h{level}>")
        elif line.strip():
            out.append(f"<p>{_inline_html(line.strip(), frames)}</p>")
    if open_list:
        out.append(f"</{open_list}>")
    return "\n".join(out)


PAGE_CSS = (
    "body{font:15px/1.55 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;max-width:52rem;margin:2rem auto;"
    "padding:0 1.5rem;color:#16191f}dl{display:grid;grid-template-columns:max-content 1fr;gap:.2rem 1rem}"
    "dt{font-weight:600}dd{margin:0}section{border-top:1px solid #ddd;padding-top:.8rem}"
    ".segment{white-space:pre-wrap;margin:0 0 .4rem}.time{color:#5f6b7a}"
)
PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def html_page(title: str, facts: List[Tuple[str, str]], body: str) -> str:
    rows = "".join(f"<dt>{html.escape(k)}</dt><dd>{html.escape(v)}</dd>" for k, v in facts)
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{PAGE_CSP}">'
        '<meta name="referrer" content="no-referrer">'
        f"<title>{html.escape(title)}</title><style>{PAGE_CSS}</style></head><body>"
        f"<h1>{html.escape(title)}</h1><dl>{rows}</dl>{body}</body></html>\n"
    )


def summary_html(title: str, facts, sections, frames: Mapping[str, str]) -> str:
    body = (
        "".join(
            f"<section><h2>{html.escape(name)}</h2>"
            f"{markdown_html(without_attachment_links(text), frames)}</section>"
            for name, text in sections
        )
        or "<section><h2>Summary</h2><p>Not available</p></section>"
    )
    return html_page(title, facts, body)


def clock(seconds: Any) -> str:
    try:
        secs = float(seconds)
    except (TypeError, ValueError):
        secs = 0.0
    secs = max(secs, 0.0)
    hours, rest = divmod(secs, 3600)
    minutes, sec = divmod(rest, 60)
    return (
        f"{int(hours)}:{int(minutes):02d}:{sec:04.1f}"
        if hours
        else f"{int(minutes):02d}:{sec:04.1f}"
    )


def transcript_rows(segments: Iterable[Mapping[str, Any]]) -> List[Tuple[str, str, str]]:
    """Final segments in time order, as (speaker, start, text)."""
    final = [
        s for s in segments if not s.get("IsPartial") and str(s.get("Transcript") or "").strip()
    ]
    final.sort(key=lambda s: (float(s.get("EndTime") or 0), float(s.get("StartTime") or 0)))
    rows = []
    for segment in final:
        channel = str(segment.get("Channel") or "")
        speaker = str(segment.get("Speaker") or channel or "Unknown").strip()
        if channel == "CHAT":
            speaker = f"{speaker} (chat)"
        elif channel in ("AGENT_ASSISTANT", "MEETING_ASSISTANT", "CHAT_ASSISTANT"):
            speaker = "MEETING ASSISTANT"
        rows.append(
            (speaker, clock(segment.get("StartTime")), str(segment.get("Transcript")).strip())
        )
    return rows


def transcript_text(rows) -> str:
    return "\n".join(f"{speaker} [{start}]: {text}" for speaker, start, text in rows) + "\n"


def transcript_html(title: str, facts, rows) -> str:
    body = "".join(
        f'<p class="segment"><strong>{html.escape(s)}</strong> <span class="time">[{html.escape(t)}]</span>: '
        f"{html.escape(x)}</p>"
        for s, t, x in rows
    )
    return html_page(title, facts, f"<section>{body}</section>")


# --- the plan ----------------------------------------------------------------------

#: The meeting record attributes meeting.json holds: each one a field of the
#: schema's Call type that getCall answers, the session lists of a meeting joined
#: again among them (lma-ai-stack/test/test_meeting_archive_template.py holds the
#: list to it). The keys, the summary (in summary/) and the consent record (in consent/, for the
#: owner and Admins) are not among them, nor is any attribute added later.
DETAILS_FIELDS = (
    "CallId",
    "CreatedAt",
    "UpdatedAt",
    "Status",
    "Owner",
    "SharedWith",
    "AgentId",
    "CustomerPhoneNumber",
    "SystemPhoneNumber",
    "TotalConversationDurationMillis",
    "RecordingUrl",
    "VideoRecordingUrl",
    "RecordingUrls",
    "VideoRecordingUrls",
    "Agenda",
    "AgendaSource",
    "AgendaUpdatedBy",
    "AgendaUpdatedAt",
    "SpeakerIdentities",
    "CaptureSource",
    "TranscriptionEngine",
    "TranscriptionLanguage",
    "SpeakerSeparation",
    "DetectedLanguages",
    "TranscriptDeletionScheduledFor",
    "TranscriptDeletedAt",
    "TranscriptDeletionScope",
    "TranscriptSegmentsDeleted",
    "TranscriptFilesDeleted",
    "RecordingDeletionScheduledFor",
    "RecordingsDeletedAt",
    "RecordingFilesDeleted",
)


def meeting_title(call_id: str) -> str:
    """The meeting's name, without the start time producers append to its CallId."""
    return re.sub(r"-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}(-\d{3})?$", "", call_id) or call_id


def plan_archive(
    call_id: str, meeting: Mapping[str, Any], contents: str, include_consent: bool
) -> Plan:
    plan = Plan()
    folder = posixify_filename(call_id)
    everything = contents == "EVERYTHING"

    # Key frames: every frame image of the meeting, in its own folder.
    frames: Dict[str, str] = {}
    frame_items: Optional[List[Dict[str, Any]]] = None
    if everything or contents == "KEY_FRAMES":
        frames_folder = f"{KEYFRAMES_PREFIX}{folder}/"
        items = frame_items = query_items(f"kf#{call_id}")
        for item in sorted(items, key=lambda i: str(i.get("SK") or "")):
            frame_id = str(item.get("SK") or "")[2:]
            key = recording_key_in_folder(item.get("ImageUrl"), frames_folder)
            size = object_size(key) if key else None
            if key is None or size is None:
                plan.leave_out(f"Key frame {frame_id}", "its picture is no longer stored")
                continue
            frames[frame_id] = plan.add_object(
                f"keyframes/{safe_name(frame_id, 'frame')}{extension_of(key, '.jpg')}",
                key,
                size,
                "Key frame",
            )
        if not items:
            plan.leave_out("Key frames", "nothing was shared on screen, or the frames were removed")
        if everything:
            plan.leave_out(
                "Slides (PDF)",
                "the slide deck is printed by the browser; use Download > Screen share > Slides on the meeting page",
            )

    if contents in ("EVERYTHING", "CHAT_ATTACHMENTS"):
        attachments_folder = f"{ATTACHMENTS_PREFIX}{folder}/"
        items = query_items(f"att#{call_id}")
        for item in items:
            name = safe_name(item.get("FileName"), "attachment")
            key = item.get("S3Key")
            if item.get("Status") != "STORED" or not key_in_folder(key, attachments_folder):
                plan.leave_out(f"Chat attachment {name}", "it was not stored")
                continue
            size = object_size(key)
            if size is None:
                plan.leave_out(f"Chat attachment {name}", "it is no longer stored")
                continue
            attachment_id = safe_name(str(item.get("SK") or "")[2:], "attachment")
            plan.add_object(
                f"chat-attachments/{attachment_id}-{name}", key, size, "Chat attachment"
            )
        if not items:
            plan.leave_out("Chat attachments", "none were captured for this meeting")

    if not everything:
        return plan

    title = meeting_title(call_id)
    segments = [] if meeting.get("TranscriptDeletedAt") else query_items(f"trs#{call_id}")
    rows = transcript_rows(segments)
    participants = sorted(
        {s for s, _t, _x in rows if not s.endswith("(chat)") and s != "MEETING ASSISTANT"}
    )
    facts = [("Meeting ID", call_id)]
    for label, attribute in (("Date", "CreatedAt"), ("Owner", "Owner")):
        if meeting.get(attribute):
            facts.append((label, str(meeting[attribute])))
    if participants:
        facts.append(("Participants", ", ".join(participants)))
    if meeting.get("TotalConversationDurationMillis"):
        facts.append(("Duration", clock(float(meeting["TotalConversationDurationMillis"]) / 1000)))

    sections = summary_sections(meeting.get("CallSummaryText"))
    plan.add_text(
        "summary/summary.html", summary_html(title, facts, sections, frames), "Summary (web page)"
    )
    plan.add_text(
        "summary/summary.md", summary_markdown(title, facts, sections, frames), "Summary (Markdown)"
    )
    plan.leave_out(
        "Summary (Word, PDF)", "built in the browser; use Download > Summary on the meeting page"
    )

    if meeting.get("TranscriptDeletedAt"):
        plan.leave_out(
            "Transcript",
            f"deleted under the Retention settings on {meeting['TranscriptDeletedAt']}",
        )
    elif rows:
        plan.add_text("transcript/transcript.txt", transcript_text(rows), "Transcript (text)")
        plan.add_text(
            "transcript/transcript.html",
            transcript_html(f"Transcript: {title}", facts, rows),
            "Transcript (web page)",
        )
    else:
        plan.leave_out("Transcript", "the meeting has no transcript")

    sessions = []
    deleted_at = meeting.get("RecordingsDeletedAt")
    # A meeting whose deletion stopped after its recordings were deleted
    # (meeting_controls_resolver record_recordings_deleted) keeps its links.
    if deleted_at and meeting.get("RecordingDeletionTrigger") == RECORDINGS_DELETED_WITH_MEETING:
        not_stored = deleted = f"deleted when the meeting was deleted on {deleted_at}"
    else:
        not_stored = (
            "the file is no longer stored (removed under the Retention settings, or never written)"
        )
        deleted = f"deleted under the Retention settings on {deleted_at}"
    # A deletion that removed no file says nothing of a recording that never
    # existed: a kind the meeting has no link for is one it has none of, as
    # the meeting page says (RecordingDeletionNotice, and recordingsDeleted and
    # recordingRetentionValue in CaptureContextPanel.jsx).
    nothing_deleted = meeting.get("RecordingFilesDeleted") == 0
    for kind, single, many, prefix in (
        ("audio", "RecordingUrl", "RecordingUrls", AUDIO_PREFIX),
        ("video", "VideoRecordingUrl", "VideoRecordingUrls", VIDEO_PREFIX),
    ):
        urls = session_urls(meeting, single, many)
        # In session order, each session's parts in the order they were
        # stored, as the meeting page's Download menu lists them.
        ordered = sorted(zip(urls, session_parts(meeting, many, urls)), key=lambda e: e[1])
        for url, (number, part) in ordered:
            key = recording_key(url, prefix)
            size = object_size(key) if key else None
            label = f"{kind.capitalize()} recording, session {number}"
            name = f"{kind}-session-{number}"
            if part > 1:
                label = f"{label}, part {part}"
                name = f"{name}-part-{part}"
            if key is None or size is None:
                plan.leave_out(label, not_stored)
                continue
            path = plan.add_object(f"recordings/{name}{extension_of(key)}", key, size, label)
            entry = {"Kind": kind, "Session": number, "File": path}
            if part > 1:
                entry["Part"] = part
            sessions.append(entry)
        if not urls and deleted_at and not nothing_deleted:
            plan.leave_out(f"{kind.capitalize()} recording", deleted)
        elif not urls:
            plan.leave_out(f"{kind.capitalize()} recording", "the meeting has none")

    # The rest of the archive does not depend on the export, so a failure to
    # build it leaves it out with a note rather than failing the archive.
    try:
        exported = export_text(
            meeting_export(call_id, meeting, segments=segments, keyframes=frame_items)
        )
    except Exception:  # noqa: BLE001 - recorded in the README
        LOGGER.exception("could not build the meeting export of %s for its archive", call_id)
        plan.leave_out("Meeting export", "it could not be prepared; download it on its own")
    else:
        plan.add_text("meeting-export.json", exported, "Meeting export (docs/meeting-export.md)")

    # Each whiteboard as it is now, one Markdown file each, diagrams as mermaid
    # code blocks. Deleted with the transcript, as they are drawn from it,
    # unless the deletion removed the transcript alone.
    if drawn_content_deleted(meeting):
        plan.leave_out("Whiteboards", "deleted with the transcript under the Retention settings")
    else:
        boards = [
            row
            for row in query_items(f"wb#{call_id}", "b#")
            if str(row.get("SK") or "").startswith("b#")
        ]
        for number, board in enumerate(export.whiteboard_rules.sort_whiteboards(boards), start=1):
            plan.add_text(
                f"whiteboards/{number}-{safe_name(board.get('Title'), 'whiteboard')}.md",
                export.whiteboard_rules.whiteboard_markdown(board),
                f"Whiteboard: {board.get('Title') or 'untitled'} (Markdown)",
            )

    details = {k: meeting[k] for k in DETAILS_FIELDS if k in meeting}
    details["Participants"] = participants
    details["Sessions"] = sessions
    plan.add_text(
        "meeting.json",
        json.dumps(details, indent=2, sort_keys=True, default=str) + "\n",
        "Meeting details",
    )

    if include_consent:
        if meeting.get("Consent") is not None:
            plan.add_text(
                "consent/consent.json",
                json.dumps(meeting.get("Consent"), indent=2, sort_keys=True, default=str) + "\n",
                "Consent record",
            )
            for key in consent_evidence_keys(meeting.get("Consent"), call_id):
                size = object_size(key)
                name = safe_name(key.rsplit("/", 1)[-1], "evidence")
                if size is None:
                    plan.leave_out(f"Consent evidence {name}", "the image is no longer stored")
                    continue
                plan.add_object(f"consent/evidence/{name}", key, size, "Consent evidence")
        else:
            plan.leave_out("Consent record", "the meeting has none")
    else:
        plan.leave_out(
            "Consent record and evidence",
            "the full record and its evidence images are included only for the meeting's owner "
            "and Admins; meeting-export.json holds the consent summary any reader of the meeting "
            "can see, without images",
        )
    return plan


def recording_key_in_folder(url: Any, folder: str) -> Optional[str]:
    """The key a stored image URL names, when it is in this bucket inside ``folder``."""
    if not isinstance(url, str) or not RECORDINGS_BUCKET:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").startswith(
        f"{RECORDINGS_BUCKET}.s3."
    ):
        return None
    key = unquote(parsed.path.lstrip("/"))
    return key if key_in_folder(key, folder) else None


def readme(call_id: str, contents: str, plan: Plan, include_consent: bool) -> str:
    lines = [
        f"# {meeting_title(call_id)}",
        "",
        f"Files from the meeting `{call_id}` in Live Meeting Assistant, prepared {now_iso()}"
        f" ({contents.replace('_', ' ').lower()}).",
        "",
        "This archive is a copy: the meeting's own files are kept, and removed, under the",
        "deployment's Retention settings. The copy LMA prepared for download is deleted after a day.",
        "",
        "## Files",
        "",
        "| File | What it is | Size (bytes) |",
        "|---|---|---|",
    ]
    lines += [f"| `{f['path']}` | {f['about']} | {f['size']} |" for f in plan.files]
    lines += ["| `README.md` | This list | - |", ""]
    if plan.left_out:
        lines += ["## Left out", ""]
        lines += [f"- **{what}**: {why}." for what, why in plan.left_out]
        lines.append("")
    if contents == "EVERYTHING":
        lines += [
            "Speaker names in the transcript are as recorded with each line; names given on the",
            "meeting page's Speakers panel are applied by the page's own downloads.",
            "",
        ]
    return "\n".join(lines)


# --- the meeting export ---------------------------------------------------------


def meeting_export(
    call_id: str,
    meeting: Mapping[str, Any],
    include: Optional[List[str]] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
    keyframes: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The meeting export (export.py), read from the meeting's own items.

    ``segments`` and ``keyframes`` are the meeting's ``trs#`` and ``kf#`` items
    when the caller has read them already, as the Everything archive has.
    """
    wanted = include if include is not None else list(export.DEFAULT_INCLUDE)
    retained = not meeting.get("TranscriptDeletedAt")
    sections = summary_sections(meeting.get("CallSummaryText"))
    if segments is None:
        segments = (
            query_items(f"trs#{call_id}")
            # The checklist evidence and the action items take their end
            # times from the segments they name, a consent event linked
            # to a speaker its speakerId, and a decision or risk the summary
            # lists its segment.
            if retained
            and (
                {"transcript", "chat", "checklist", "actionItems"} & set(wanted)
                or ("consent" in wanted and has_speaker_links(meeting.get("Consent")))
                or ("summary" in wanted and export.lists_entries(sections))
            )
            else []
        )
    if keyframes is None:
        keyframes = (
            query_items(f"kf#{call_id}") if {"keyframes", "transcript"} & set(wanted) else []
        )
    notifications = query_items(f"nt#{call_id}") if "guidance" in wanted else []
    whiteboards = (
        query_items(f"wb#{call_id}", "b#")
        if "whiteboards" in wanted and not drawn_content_deleted(meeting)
        else []
    )
    try:
        state = json.loads(meeting.get("CallSummaryState") or "{}")
    except (TypeError, ValueError):
        state = {}
    return export.build_export(
        meeting,
        segments=segments,
        keyframes=keyframes,
        notifications=notifications,
        whiteboards=whiteboards,
        include=wanted,
        sections=sections,
        state=state if isinstance(state, dict) else {},
        name=str(meeting.get("MeetingTopic") or meeting_title(call_id)),
        lma_version=LMA_VERSION,
    )


def export_text(document: Mapping[str, Any]) -> str:
    return json.dumps(document, indent=2, ensure_ascii=False, default=str) + "\n"


def export_link(key: str, file_name: str) -> str:
    return S3.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": RECORDINGS_BUCKET,
            "Key": key,
            "ResponseContentType": "application/json",
            "ResponseContentDisposition": f'attachment; filename="{file_name}"',
        },
        ExpiresIn=EXPORT_LINK_SECONDS,
    )


def mcp_encoded_size(document: Mapping[str, Any]) -> int:
    """The bytes the export takes in the MCP server's answer: its tool result is the
    document as indented JSON, carried as a string inside the JSON-RPC answer."""
    return len(json.dumps(json.dumps(document, indent=2, default=str)).encode("utf-8"))


def export_for_mcp(event: Mapping[str, Any]) -> Dict[str, Any]:
    """get_meeting_export: the export, or a link to it when it is too large to answer with."""
    call_id = str(event.get("CallId") or "")
    if not call_id:
        raise BadRequestError("CallId is required")
    try:
        include = export.parse_include(event.get("Include"))
    except ValueError as error:
        raise BadRequestError(str(error)) from error
    caller = caller_of(event)
    meeting = require_meeting(caller, call_id)
    document = meeting_export(call_id, meeting, include)
    if mcp_encoded_size(document) <= EXPORT_INLINE_BYTES:
        return {"export": document}
    # Too large for the answer: written under the archive prefix, which the
    # bucket's lifecycle rule empties after a day, and linked for ten minutes.
    # The caller's access was checked above, before anything was read.
    file_name = archive_file_name(call_id, "EXPORT")
    folder = f"{ARCHIVE_PREFIX}{posixify_filename(call_id)}/exports/{uuid.uuid4().hex}/"
    key = f"{folder}{file_name}"
    body = export_text(document).encode("utf-8")
    S3.put_object(Bucket=RECORDINGS_BUCKET, Key=key, Body=body, ContentType="application/json")
    # The meeting is read again, as a build does: a deletion of the meeting or
    # of its transcript since it was read swept the folder before this file
    # was written into it, so the file is removed and no link is given.
    reason = outlived_by(call_id, meeting)
    if reason is not None:
        remove_folder(folder)
        LOGGER.info("removed the meeting export of %s, since %s meanwhile", call_id, reason)
        if reason == MEETING_DELETED:
            raise ForbiddenError("Unauthorized: you do not have access to this meeting")
        raise BadRequestError(
            "The meeting's transcript was deleted while the export was being prepared. "
            "Ask for it again for an export without it."
        )
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=EXPORT_LINK_SECONDS)
    LOGGER.info("meeting export of %s: %d bytes, answered with a link", call_id, len(body))
    return {
        "exportUrl": export_link(key, file_name),
        "expiresAt": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sizeBytes": len(body),
    }


# --- streaming ---------------------------------------------------------------------


class MultipartWriter:
    """A write-only, non-seekable stream that is an S3 multipart upload.

    At most one part (``part_bytes``) is held at a time; each full part is
    uploaded as it fills. ``limit`` is the most the archive may come to.
    """

    def __init__(
        self,
        s3: Any,
        bucket: str,
        key: str,
        part_bytes: Optional[int] = None,
        limit: Optional[int] = None,
    ):
        self.s3, self.bucket, self.key = s3, bucket, key
        self.part_bytes = part_bytes or PART_BYTES
        self.limit = limit or MAX_ARCHIVE_BYTES
        self.buffer = bytearray()
        self.parts: List[Dict[str, Any]] = []
        self.written = 0
        self.most_buffered = 0
        self.upload_id = s3.create_multipart_upload(
            Bucket=bucket, Key=key, ContentType="application/zip"
        )["UploadId"]

    def write(self, data: bytes) -> int:
        self.written += len(data)
        if self.written > self.limit:
            raise ArchiveTooLargeError(
                f"The archive would be larger than the {self.limit / 1024**3:.0f} GB an archive can hold."
            )
        self.buffer += data
        self.most_buffered = max(self.most_buffered, len(self.buffer))
        while len(self.buffer) >= self.part_bytes:
            self._upload(bytes(self.buffer[: self.part_bytes]))
            del self.buffer[: self.part_bytes]
        return len(data)

    def tell(self) -> int:
        return self.written

    def flush(self) -> None:
        """Parts are uploaded as they fill; nothing to do between them."""

    def _upload(self, body: bytes) -> None:
        number = len(self.parts) + 1
        response = self.s3.upload_part(
            Bucket=self.bucket, Key=self.key, UploadId=self.upload_id, PartNumber=number, Body=body
        )
        self.parts.append({"ETag": response["ETag"], "PartNumber": number})

    def complete(self) -> None:
        if self.buffer or not self.parts:
            self._upload(bytes(self.buffer))
            self.buffer = bytearray()
        self.s3.complete_multipart_upload(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            MultipartUpload={"Parts": self.parts},
        )

    def abort(self) -> None:
        try:
            self.s3.abort_multipart_upload(
                Bucket=self.bucket, Key=self.key, UploadId=self.upload_id
            )
        except Exception:  # noqa: BLE001 - the lifecycle rule removes an upload left behind
            LOGGER.warning("could not abort the multipart upload of %s", self.key)


def _zip_info(path: str, compress: bool) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(path, date_time=dt.datetime.now(dt.timezone.utc).timetuple()[:6])
    info.compress_type = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
    info.external_attr = 0o644 << 16
    return info


def stream_archive(plan: Plan, readme_text: str, writer: Any, s3: Any = None) -> None:
    """Writes the plan's files and README.md to ``writer`` as a ZIP, an object at a time, in chunks."""
    s3 = s3 or S3
    with zipfile.ZipFile(writer, mode="w", allowZip64=True) as archive:
        for entry in plan.files:
            compress = not entry["path"].lower().endswith(MEDIA_EXTENSIONS)
            info = _zip_info(entry["path"], compress)
            if "data" in entry:
                archive.writestr(info, entry["data"])
                continue
            body = s3.get_object(Bucket=RECORDINGS_BUCKET, Key=entry["key"])["Body"]
            try:
                with archive.open(info, mode="w", force_zip64=True) as target:
                    for chunk in body.iter_chunks(chunk_size=READ_CHUNK_BYTES):
                        target.write(chunk)
            finally:
                body.close()
        archive.writestr(_zip_info("README.md", True), readme_text.encode("utf-8"))


# --- entry points ------------------------------------------------------------------


def prepare(event: Mapping[str, Any], context: Any) -> Dict[str, Any]:
    arguments = event.get("arguments") or {}
    call_id = str(arguments.get("CallId") or "")
    contents = str(arguments.get("Contents") or "EVERYTHING")
    if not call_id or contents not in CONTENTS:
        raise BadRequestError("CallId and a known Contents are required")
    caller = caller_of(event)
    meeting = require_meeting(caller, call_id)
    status = {
        "CallId": call_id,
        "ArchiveId": uuid.uuid4().hex,
        "Contents": contents,
        "Status": PREPARING,
        "FileName": archive_file_name(call_id, contents),
        "RequestedBy": caller["username"] or ("backend" if caller["is_backend"] else ""),
        "IncludeConsent": contents == "EVERYTHING" and may_read_consent(caller, meeting),
        "CreatedAt": now_iso(),
        "UpdatedAt": now_iso(),
    }
    existing = reusable_archive(call_id, status, meeting)
    if existing is not None:
        return public_status(existing)
    write_status(status)
    LAMBDA.invoke(
        FunctionName=context.invoked_function_arn,
        InvocationType="Event",
        Payload=json.dumps(
            {"Trigger": "build", "CallId": call_id, "ArchiveId": status["ArchiveId"]}
        ),
    )
    return public_status(status)


def public_status(status: Mapping[str, Any]) -> Dict[str, Any]:
    answer = {
        k: status.get(k)
        for k in (
            "CallId",
            "ArchiveId",
            "Contents",
            "Status",
            "FileName",
            "Size",
            "Message",
            "CreatedAt",
            "UpdatedAt",
        )
    }
    answer["DownloadUrl"] = None
    if (
        status.get("Status") == READY
        and status.get("ArchiveKey")
        and status.get("Contents") == "EXPORT"
    ):
        answer["DownloadUrl"] = export_link(
            status["ArchiveKey"], status.get("FileName") or "export.json"
        )
    elif status.get("Status") == READY and status.get("ArchiveKey"):
        answer["DownloadUrl"] = S3.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": RECORDINGS_BUCKET,
                "Key": status["ArchiveKey"],
                "ResponseContentType": "application/zip",
                "ResponseContentDisposition": f'attachment; filename="{status.get("FileName") or "meeting.zip"}"',
            },
            ExpiresIn=LINK_SECONDS,
        )
    return answer


def get_archive(event: Mapping[str, Any]) -> Dict[str, Any]:
    arguments = event.get("arguments") or {}
    call_id = str(arguments.get("CallId") or "")
    archive_id = str(arguments.get("ArchiveId") or "")
    if not call_id or not ARCHIVE_ID.match(archive_id):
        raise BadRequestError("CallId and ArchiveId are required")
    caller = caller_of(event)
    require_meeting(caller, call_id)
    status = read_status(call_id, archive_id)
    requester = caller["username"] or ("backend" if caller["is_backend"] else "")
    if status is None or not (caller["is_admin"] or status.get("RequestedBy") == requester):
        raise ForbiddenError("Unauthorized: no such archive")
    if status.get("Status") == PREPARING and _age_seconds(status.get("CreatedAt")) > STALE_SECONDS:
        status = {
            **status,
            "Status": FAILED,
            "Message": "The archive could not be finished in time.",
        }
    return public_status(status)


def _age_seconds(stamp: Any) -> float:
    try:
        created = dt.datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc
        )
    except ValueError:
        return 0.0
    return (dt.datetime.now(dt.timezone.utc) - created).total_seconds()


#: Why an archive that was just written is not kept (outlived_by).
MEETING_DELETED = "the meeting was deleted"
TRANSCRIPT_DELETED = "the transcript was deleted"
TRANSCRIPT_DELETED_MESSAGE = (
    "The meeting's transcript was deleted while the archive was being prepared. "
    "Choose the download again for an archive without it."
)


def remove_archive(call_id: str, archive_id: str) -> int:
    """Delete every version of every object in the archive's folder; the number of keys.

    The folder holds the archive, or the meeting export, and its status object.
    """
    return remove_folder(archive_folder(call_id, archive_id))


def remove_folder(folder: str) -> int:
    """Delete every version of every object under ``folder``, a prefix ending in "/".

    The recordings bucket is versioned, so each version and delete marker is
    listed and deleted, as meeting deletion deletes the meeting's archive
    folder; a version S3 does not delete raises. Returns the number of keys.
    """
    entries: List[Dict[str, str]] = []
    for page in S3.get_paginator("list_object_versions").paginate(
        Bucket=RECORDINGS_BUCKET, Prefix=folder
    ):
        for entry in page.get("Versions", []) + page.get("DeleteMarkers", []):
            if str(entry.get("Key", "")).startswith(folder):
                entries.append({"Key": entry["Key"], "VersionId": entry["VersionId"]})
    for start in range(0, len(entries), 1000):
        response = S3.delete_objects(
            Bucket=RECORDINGS_BUCKET,
            Delete={"Objects": entries[start : start + 1000], "Quiet": True},
        )
        errors = response.get("Errors") or []
        if errors:
            raise RuntimeError(
                f"could not delete {len(errors)} version(s) in {folder}: "
                + "; ".join(f"{e.get('Key')} {e.get('Code')}" for e in errors[:3])
            )
    return len({e["Key"] for e in entries})


def outlived_by(call_id: str, built_from: Mapping[str, Any]) -> Optional[str]:
    """Why the archive just written must not be kept, or None.

    The meeting is read again. MEETING_DELETED when it no longer exists: its
    deletion removed the meeting's archive folder before this archive was
    written into it. TRANSCRIPT_DELETED when its transcript was deleted under
    the Retention settings after the build read the meeting (``built_from``),
    so the archive may hold a copy of it, which that deletion removes only
    from the folder as it then was. A transcript deleted before the build read
    the meeting is not in the archive, which says so.
    """
    meeting = read_meeting(call_id)
    if meeting is None:
        return MEETING_DELETED
    if meeting.get("TranscriptDeletedAt") and not built_from.get("TranscriptDeletedAt"):
        return TRANSCRIPT_DELETED
    return None


def discard(status: Mapping[str, Any], reason: str) -> Dict[str, Any]:
    """Remove an archive the meeting's deletion, or its transcript's, overtook.

    The archive and its status object go at once. Once the transcript is
    deleted the status object is written again, FAILED with a message, for the
    caller who is waiting for it; a deleted meeting's has no reader, since
    getMeetingArchive answers only for a meeting that exists.

    A build is not retried, so when the removal fails the status object is
    first written FAILED, so that no link is offered to the archive the
    lifecycle rule is then left to remove, and the error is raised.
    """
    call_id, archive_id = status["CallId"], status["ArchiveId"]
    try:
        removed = remove_archive(call_id, archive_id)
    except Exception:  # noqa: BLE001 - recorded in the status, then raised
        LOGGER.exception("could not remove archive %s of %s (%s)", archive_id, call_id, reason)
        write_status(
            {
                **status,
                "Status": FAILED,
                "Message": "The archive could not be prepared.",
                "UpdatedAt": now_iso(),
            }
        )
        raise
    LOGGER.info(
        "removed archive %s of %s, since %s while it was built: %d objects",
        archive_id,
        call_id,
        reason,
        removed,
    )
    if reason == TRANSCRIPT_DELETED:
        write_status(
            {
                **status,
                "Status": FAILED,
                "Message": TRANSCRIPT_DELETED_MESSAGE,
                "UpdatedAt": now_iso(),
            }
        )
    return {"ok": False, "removed": reason}


def build(call_id: str, archive_id: str) -> Dict[str, Any]:
    status = read_status(call_id, archive_id)
    if status is None or status.get("Status") != PREPARING:
        LOGGER.info("no archive %s of %s to build", archive_id, call_id)
        return {"ok": False}
    meeting = read_meeting(call_id)
    if meeting is None:
        # Deleted after the archive was asked for: its status object goes too.
        return discard(status, MEETING_DELETED)
    writer = None
    if status["Contents"] == "EXPORT":
        return build_export_file(status, meeting)
    reason: Optional[str] = None
    try:
        plan = plan_archive(
            call_id, meeting, status["Contents"], bool(status.get("IncludeConsent"))
        )
        if plan.total > MAX_ARCHIVE_BYTES:
            raise ArchiveTooLargeError(
                f"The meeting's files come to {plan.total / 1024**3:.1f} GB, more than the "
                f"{MAX_ARCHIVE_BYTES / 1024**3:.0f} GB an archive can hold. Download the recordings on their own."
            )
        key = f"{archive_folder(call_id, archive_id)}{status['FileName']}"
        writer = MultipartWriter(S3, RECORDINGS_BUCKET, key)
        stream_archive(
            plan,
            readme(call_id, status["Contents"], plan, bool(status.get("IncludeConsent"))),
            writer,
        )
        writer.complete()
        size, writer = writer.written, None  # complete: no upload is left to abort
        # Read before the READY status, so no link is offered to an archive
        # that is not kept, and after it, for a deletion in between, which
        # removed the folder before that status was written.
        reason = outlived_by(call_id, meeting)
        if reason is None:
            write_status(
                {
                    **status,
                    "Status": READY,
                    "ArchiveKey": key,
                    "Size": size,
                    "UpdatedAt": now_iso(),
                }
            )
            reason = outlived_by(call_id, meeting)
    except ArchiveTooLargeError as error:
        failed = {**status, "Status": FAILED, "Message": str(error), "UpdatedAt": now_iso()}
    except Exception:  # noqa: BLE001 - recorded for the caller, who is polling the status
        LOGGER.exception("could not build archive %s of %s", archive_id, call_id)
        failed = {
            **status,
            "Status": FAILED,
            "Message": "The archive could not be prepared.",
            "UpdatedAt": now_iso(),
        }
    else:
        if reason is not None:
            return discard(status, reason)
        LOGGER.info(
            "archive %s of %s: %d files, %d bytes", archive_id, call_id, len(plan.files), size
        )
        return {"ok": True}
    if writer is not None:
        writer.abort()
    write_status(failed)
    return {"ok": False}


def build_export_file(status: Mapping[str, Any], meeting: Mapping[str, Any]) -> Dict[str, Any]:
    """The EXPORT contents: the meeting export as one JSON file beside its status."""
    call_id, archive_id = status["CallId"], status["ArchiveId"]
    try:
        body = export_text(meeting_export(call_id, meeting)).encode("utf-8")
        key = f"{archive_folder(call_id, archive_id)}{status['FileName']}"
        S3.put_object(Bucket=RECORDINGS_BUCKET, Key=key, Body=body, ContentType="application/json")
    except Exception:  # noqa: BLE001 - recorded for the caller, who is polling the status
        LOGGER.exception("could not build the export %s of %s", archive_id, call_id)
        write_status(
            {
                **status,
                "Status": FAILED,
                "Message": "The meeting export could not be prepared.",
                "UpdatedAt": now_iso(),
            }
        )
        return {"ok": False}
    # Read before and after the READY status, as the build of an archive does.
    reason = outlived_by(call_id, meeting)
    if reason is None:
        write_status(
            {
                **status,
                "Status": READY,
                "ArchiveKey": key,
                "Size": len(body),
                "UpdatedAt": now_iso(),
            }
        )
        reason = outlived_by(call_id, meeting)
    if reason is not None:
        return discard(status, reason)
    LOGGER.info("meeting export %s of %s: %d bytes", archive_id, call_id, len(body))
    return {"ok": True}


def handler(event: Mapping[str, Any], context: Any) -> Any:
    # Only this function invokes itself, and only without an identity -- an
    # AppSync caller always arrives with one.
    if event.get("Trigger") == "build" and event.get("identity") is None:
        return build(str(event.get("CallId") or ""), str(event.get("ArchiveId") or ""))
    # The MCP server, with its caller's identity; an AppSync request never
    # carries a Trigger (meetingArchiveLambda.js sends arguments, identity and
    # the field name only).
    if event.get("Trigger") == "export":
        try:
            return export_for_mcp(event)
        except (ForbiddenError, BadRequestError) as error:
            raise RuntimeError(str(error)) from None  # the MCP server reads the message
    field = ((event.get("info") or {}).get("fieldName")) or ""
    try:
        if field == "prepareMeetingArchive":
            return prepare(event, context)
        if field == "getMeetingArchive":
            return get_archive(event)
        raise BadRequestError(f"unknown field {field}")
    except (ForbiddenError, BadRequestError):
        # Raised as themselves: the caller sees the message, and the REST API
        # answers 403 or 400 from the class name.
        raise
