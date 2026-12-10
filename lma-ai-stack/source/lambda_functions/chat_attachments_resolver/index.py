#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""AppSync resolver for ``Query.getChatAttachments``: a meeting's chat attachments,
with short-lived links to their content.

The attachments are items under the meeting (``att#<CallId>``, written by the
call event processor); their content is private objects in the recordings
bucket, under the meeting's own folder. This answers the same callers
``getCall`` answers -- an Admin, the meeting's owner, somebody it is shared
with, or a backend role signing with IAM -- and a Participant the meeting is
shared with, by the rule the Participant's own view of the meeting applies
(participant_meeting_resolver's ``shared_meeting``: its SharedWith names them;
owning it is not enough). For them it signs a GET for each stored attachment,
so the people who can read the transcript can open the files without the
browser's identity being given read access to the bucket. A Participant is
answered without the attachment's sharing list and object key, which their
view of the meeting does not show either. The answer is read-only: no other
attachment operation admits a Participant. See docs/virtual-participant.md,
"Chat attachments", and docs/user-based-access-control.md#participant.

Two links are signed for a stored attachment:

* ``DownloadUrl``, for every type: S3 is told to answer with
  ``Content-Disposition: attachment`` and the stored type, so the browser saves
  the file rather than showing it;
* ``PreviewUrl``, for a PNG, JPEG, GIF or WebP image only: ``inline`` with that
  image type, for the thumbnail on the chat line. No other type is ever served
  inline, and SVG and HTML are not stored at all.

A link is signed only for an object in this deployment's recordings bucket under
the meeting's own attachments folder, the folder meeting and transcript deletion
remove; a stored key pointing anywhere else is not signed.

It also answers the two fields of the files a person attaches to their own
meeting assistant conversation (docs/meeting-assistant.md, "Attaching files"):

* ``Mutation.createAssistantAttachmentUpload``, for an Admin or a User who may
  read the meeting (the ``getCall`` rule; never a Participant or a backend
  role): a PUT link signed for one image or document of a type and size the
  assistant reads, valid for five minutes. S3 refuses a body of any other size
  or type, since both are signed.
* ``Query.getAssistantAttachment``, for backend roles only (the meeting
  assistant): the file with this id in the named requester's own folder for
  the meeting and conversation, and a GET link to it.

The object key is built here alone, from the meeting, the person (a hash of
their username, never the name itself), the conversation and the attachment id:
``lma-assistant-attachments/<meeting folder>/<person>/<conversation>/<id>``. The
person part comes from the verified identity on upload and from the requester
the backend names on read, never from an argument a signed-in caller supplies,
so a file is found only for the person who attached it. A file older than
``ASSISTANT_ATTACHMENT_LIFETIME_SECONDS`` is not answered, and the bucket's
lifecycle rule deletes the folder's files a day after they are written. No file
is taken once the meeting's transcript is deleted. A transcript deletion with
everything drawn from it (the Retention section's shipped scope) removes the
meeting's folder, and again when it checks the meeting once more, after any
upload link signed before the deletion has expired, and no file is answered
after it; one with the ``raw_content`` scope keeps the folder, whose files are
still answered until their lifetime ends. Meeting deletion removes the folder
with the rest.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Literal, Mapping, Optional
from urllib.parse import quote

import boto3
from botocore.config import Config as BotoCoreConfig
from botocore.exceptions import ClientError

# Stdlib logging rather than aws_lambda_powertools: this function carries no
# layer and uses the runtime's own boto3.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

CLIENT_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 3})
REGION = os.environ.get("AWS_REGION", "us-east-1")
DYNAMODB = boto3.client("dynamodb", config=CLIENT_CONFIG)
EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
RECORDINGS_BUCKET = os.environ.get("RECORDINGS_BUCKET", "")
ATTACHMENTS_PREFIX = os.environ.get("ATTACHMENTS_PREFIX", "lma-chat-attachments/")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
# The role group's name is fixed in the Cognito stack, the schema's
# cognito_groups and role-matrix.json, so it is not read from the environment.
PARTICIPANT_GROUP = "Participant"
LINK_SECONDS = int(os.environ.get("LINK_SECONDS", "3600"))

PAGE_LIMIT = 200
ATTACHMENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: The types a thumbnail may be shown from, inline. Raster images only.
INLINE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
#: The types a download is served as, as stored; anything else is served as
#: application/octet-stream. The same list as the call event processor accepts.
DOWNLOAD_TYPES = INLINE_IMAGE_TYPES | frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/msword",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "text/plain",
        "text/csv",
        "text/markdown",
    }
)


# BEGIN assistant attachment limits -- the types and sizes the meeting assistant
# reads, as read_chat_attachment reads them
# (lma-meetingassist-setup-stack/src/meeting_attachments.py).
# lma-ai-stack/test/test_assistant_attachment_templates.py holds the copies equal.
ASSISTANT_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
ASSISTANT_DOCUMENT_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel",
        "text/plain",
        "text/csv",
        "text/markdown",
    }
)
MAX_ASSISTANT_IMAGE_BYTES = 3_750_000
MAX_ASSISTANT_DOCUMENT_BYTES = 4_500_000
# END assistant attachment limits

ASSISTANT_PREFIX = os.environ.get("ASSISTANT_ATTACHMENTS_PREFIX", "lma-assistant-attachments/")
#: How long after upload a file is answered to the meeting assistant. The
#: bucket's lifecycle rule for the folder deletes it a day after it is written.
ASSISTANT_ATTACHMENT_LIFETIME_SECONDS = 24 * 3600
#: How long an upload link may be used. Transcript deletion checks the meeting
#: once more SWEEP_MINUTES later, which must be longer than this.
UPLOAD_LINK_SECONDS = 300
#: A conversation id, made by the chat panel (a UUID).
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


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


# Virtual-hosted links, except for a bucket whose name has dots: that name does
# not match S3's TLS certificate as a host name, so its links are path-style.
S3 = _s3_client("path" if "." in RECORDINGS_BUCKET else "virtual")


class ForbiddenError(Exception):
    """The caller may not see the meeting."""


class BadRequestError(Exception):
    """An argument that cannot be used."""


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

    The rule ``getCall``'s resolver applies, as call_cost_resolver reads it: a
    request signed with IAM by one of LMA's own roles carries an assumed-role
    ``userArn`` and no user-pool claims, and is the backend. A caller in the
    Participant group who is not an Admin is a Participant, the precedence
    role-matrix.json's effectiveRole states.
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
        "is_participant": PARTICIPANT_GROUP in groups and ADMIN_GROUP not in groups,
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


def require_call_access(caller: Mapping[str, Any], call_id: str) -> None:
    """The ``getCall`` rule: Admin, owner, shared-with, or the backend.

    For every role but a Participant, the same check as
    video_keyframes_resolver's (each function is packaged on its own); keep
    those parts the same. The Participant branch is this resolver's alone, as
    getVideoKeyframes does not admit a Participant: one is answered only as an
    entry of SharedWith, as participant_meeting_resolver's ``shared_meeting``
    and meetingAccess.js answer one, since a Participant sees the meetings
    shared with them and owning one is not enough.
    """
    if caller["is_admin"] or caller["is_backend"]:
        return
    response = DYNAMODB.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
        ProjectionExpression="#o, SharedWith",
        ExpressionAttributeNames={"#o": "Owner"},
    )
    item = response.get("Item") or {}
    owner = (item.get("Owner") or {}).get("S", "")
    shared_raw = item.get("SharedWith") or {}
    shared = shared_with_entries(
        shared_raw.get("S") or shared_raw.get("SS") or [v.get("S") for v in shared_raw.get("L", [])]
    )
    username = caller["username"]
    if caller.get("is_participant"):
        if username and username in shared:
            return
    elif username and (owner == username or username in shared):
        return
    # The same answer for a meeting that does not exist as for one the caller
    # may not see, so the field cannot be used to test which meetings exist.
    LOGGER.info("refused chat attachments of %s to %s", call_id, caller["subject"] or "(none)")
    raise ForbiddenError("Unauthorized: you do not have access to this meeting")


def object_key(key: Any, call_id: str) -> Optional[str]:
    """The stored key, when it is in this meeting's attachments folder."""
    if not RECORDINGS_BUCKET:
        return None
    folder = f"{ATTACHMENTS_PREFIX}{posixify_filename(call_id)}/"
    return key if key_in_folder(key, folder) else None


def content_disposition(disposition: str, file_name: Any) -> str:
    """A Content-Disposition value naming the file, safe for any name.

    The plain ``filename`` keeps only printable ASCII other than quotes and
    backslashes; ``filename*`` carries the name as typed, percent-encoded.
    """
    name = str(file_name or "attachment")
    plain = re.sub(r'[^\x20-\x7e]|["\\]', "_", name).strip() or "attachment"
    return f"{disposition}; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


def _sign(key: str, content_type: str, disposition: str) -> str:
    return S3.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": RECORDINGS_BUCKET,
            "Key": key,
            "ResponseContentType": content_type,
            "ResponseContentDisposition": disposition,
        },
        ExpiresIn=LINK_SECONDS,
    )


def links(item: Mapping[str, Any], call_id: str) -> Dict[str, Optional[str]]:
    """The attachment's DownloadUrl and PreviewUrl, or None for each it does not get."""
    key = object_key(item.get("S3Key"), call_id)
    if item.get("Status") != "STORED" or key is None:
        return {"DownloadUrl": None, "PreviewUrl": None}
    stored_type = item.get("ContentType")
    download_type = stored_type if stored_type in DOWNLOAD_TYPES else "application/octet-stream"
    download = _sign(key, download_type, content_disposition("attachment", item.get("FileName")))
    preview = None
    if stored_type in INLINE_IMAGE_TYPES:
        preview = _sign(key, stored_type, "inline")
    return {"DownloadUrl": download, "PreviewUrl": preview}


def _value(attr: Mapping[str, Any]) -> Any:
    """One DynamoDB attribute value, for the scalar types an attachment item holds."""
    if "S" in attr:
        return attr["S"]
    if "N" in attr:
        number = float(attr["N"])
        return int(number) if number.is_integer() and "." not in attr["N"] else number
    if "BOOL" in attr:
        return attr["BOOL"]
    if "NULL" in attr:
        return None
    if "SS" in attr:
        return list(attr["SS"])
    if "L" in attr:
        return [_value(v) for v in attr["L"]]
    return None


FIELDS = (
    "PK",
    "SK",
    "CreatedAt",
    "UpdatedAt",
    "ExpiresAfter",
    "CallId",
    "AttachmentId",
    "SegmentId",
    "Timestamp",
    "Kind",
    "FileName",
    "Platform",
    "Status",
    "NotStoredReason",
    "ContentType",
    "Size",
    "S3Key",
    "Summarize",
    "Title",
    "Summary",
    "SummaryState",
    "Owner",
    "SharedWith",
)


def to_attachment(item: Mapping[str, Any], call_id: str) -> Dict[str, Any]:
    """One item in the ``ChatAttachment`` GraphQL shape, with signed links."""
    attachment = {name: _value(item[name]) for name in FIELDS if name in item}
    shared = attachment.get("SharedWith")
    if isinstance(shared, list):
        # The type is a String, as on the call and the transcript segments.
        attachment["SharedWith"] = ", ".join(str(s) for s in shared)
    attachment.update(links(attachment, call_id))
    return attachment


def encode_token(last_key: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not last_key:
        return None
    return base64.urlsafe_b64encode(json.dumps(last_key).encode()).decode()


def decode_token(token: Optional[str], call_id: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        key = json.loads(base64.urlsafe_b64decode(token.encode()))
    except (binascii.Error, ValueError, UnicodeDecodeError) as error:
        raise BadRequestError("nextToken is not valid") from error
    if not isinstance(key, dict) or key.get("PK") != {"S": f"att#{call_id}"}:
        raise BadRequestError("nextToken is not valid for this meeting")
    sort_key = key.get("SK")
    if not isinstance(sort_key, dict) or not isinstance(sort_key.get("S"), str):
        raise BadRequestError("nextToken is not valid")
    return {"PK": key["PK"], "SK": {"S": sort_key["S"]}}


#: What a Participant is not shown of an attachment: the meeting's sharing list,
#: which their view of the meeting leaves out (participant_view.py), and where
#: the content is stored, which they reach through the signed links alone.
PARTICIPANT_HIDDEN_FIELDS = ("SharedWith", "S3Key")


def for_caller(attachment: Dict[str, Any], caller: Mapping[str, Any]) -> Dict[str, Any]:
    """The attachment as the caller is shown it."""
    if not caller.get("is_participant"):
        return attachment
    return {k: v for k, v in attachment.items() if k not in PARTICIPANT_HIDDEN_FIELDS}


def get_chat_attachments(
    arguments: Mapping[str, Any], caller: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """A page of the meeting's attachments in time order, or the one named."""
    caller = caller or {}
    call_id = arguments["callId"]
    attachment_id = arguments.get("attachmentId")
    if attachment_id is not None:
        if not isinstance(attachment_id, str) or not ATTACHMENT_ID.match(attachment_id):
            raise BadRequestError("attachmentId is not an attachment id")
        found = DYNAMODB.get_item(
            TableName=EVENT_SOURCING_TABLE,
            Key={"PK": {"S": f"att#{call_id}"}, "SK": {"S": f"a#{attachment_id}"}},
        ).get("Item")
        return {
            "ChatAttachments": (
                [for_caller(to_attachment(found, call_id), caller)] if found else []
            ),
            "nextToken": None,
        }
    query: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": {"S": f"att#{call_id}"}},
        "ScanIndexForward": True,
        "Limit": PAGE_LIMIT,
    }
    start = decode_token(arguments.get("nextToken"), call_id)
    if start:
        query["ExclusiveStartKey"] = start
    response = DYNAMODB.query(**query)
    return {
        "ChatAttachments": [
            for_caller(to_attachment(item, call_id), caller) for item in response.get("Items", [])
        ],
        "nextToken": encode_token(response.get("LastEvaluatedKey")),
    }


# ── files attached to a meeting assistant conversation ─────────────────────


def assistant_limit(content_type: Any) -> Optional[int]:
    """The most bytes of a file of this type the assistant reads; None for a type it does not."""
    if content_type in ASSISTANT_IMAGE_TYPES:
        return MAX_ASSISTANT_IMAGE_BYTES
    if content_type in ASSISTANT_DOCUMENT_TYPES:
        return MAX_ASSISTANT_DOCUMENT_BYTES
    return None


def person_folder(username: str) -> str:
    """The person's part of the key: a hash of their username, so no name is in a key."""
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:32]


def assistant_key(call_id: str, username: str, conversation_id: Any, attachment_id: Any) -> str:
    """Where a file attached to a conversation is stored. Built here only."""
    if not username:
        raise ForbiddenError("Unauthorized: no user")
    if not isinstance(conversation_id, str) or not CONVERSATION_ID.match(conversation_id):
        raise BadRequestError("conversationId is not a conversation id")
    if not isinstance(attachment_id, str) or not ATTACHMENT_ID.match(attachment_id):
        raise BadRequestError("attachmentId is not an attachment id")
    folder = posixify_filename(call_id)
    if not folder:
        raise BadRequestError("the meeting id has no folder name")
    return f"{ASSISTANT_PREFIX}{folder}/{person_folder(username)}/{conversation_id}/{attachment_id}"


#: The scope of a transcript deletion that keeps the meeting's attached files
#: (lma_config.transcript_deletion.SCOPE_RAW_CONTENT).
SCOPE_RAW_CONTENT = "raw_content"


def transcript_deletion(call_id: str) -> Optional[str]:
    """The scope the meeting's transcript was deleted with, or None while it is kept.

    transcript_deletion stamps TranscriptDeletedAt and TranscriptDeletionScope;
    a deletion that recorded no scope removed everything.
    """
    item = (
        DYNAMODB.get_item(
            TableName=EVENT_SOURCING_TABLE,
            Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
            ProjectionExpression="TranscriptDeletedAt, TranscriptDeletionScope",
        ).get("Item")
        or {}
    )
    if "TranscriptDeletedAt" not in item:
        return None
    scope = (item.get("TranscriptDeletionScope") or {}).get("S")
    return SCOPE_RAW_CONTENT if scope == SCOPE_RAW_CONTENT else "everything"


def transcript_deleted(call_id: str) -> bool:
    """Whether the meeting record carries TranscriptDeletedAt (transcript_deletion stamps it)."""
    return transcript_deletion(call_id) is not None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def create_assistant_attachment_upload(
    arguments: Mapping[str, Any], caller: Mapping[str, Any], now: Optional[datetime] = None
) -> Dict[str, Any]:
    """A PUT link for one file of the caller's own conversation about the meeting.

    For an Admin or a User only: the schema admits no Participant, and a
    Participant or backend role that reaches this anyway is refused. The
    handler has already checked that the caller may read the meeting. The
    content type and the exact size are signed into the link, so S3 takes no
    other body.
    """
    if caller.get("is_participant") or caller.get("is_backend") or not caller.get("username"):
        raise ForbiddenError("Unauthorized: files can be attached by Admins and Users only")
    data = arguments.get("input") or {}
    content_type = data.get("ContentType")
    size = data.get("Size")
    limit = assistant_limit(content_type)
    if limit is None:
        raise BadRequestError(
            "That type of file cannot be attached: use a PNG, JPEG, GIF or WebP image, or a PDF, "
            "Word, Excel, text, CSV or Markdown file"
        )
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise BadRequestError("Size must be the file's size in bytes")
    if size > limit:
        raise BadRequestError(f"The file is larger than {limit:,} bytes, the limit for its type")
    # Transcript deletion removes the meeting's attached files once, or keeps
    # them, by its scope; none is taken after it either way, since the
    # assistant no longer has the transcript the file would be read with.
    if transcript_deleted(data["CallId"]):
        raise ForbiddenError(
            "This meeting's transcript has been deleted, so files can no longer be attached to it"
        )
    attachment_id = secrets.token_urlsafe(16)
    conversation_id = data.get("ConversationId")
    key = assistant_key(data["CallId"], caller["username"], conversation_id, attachment_id)
    url = S3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": RECORDINGS_BUCKET,
            "Key": key,
            "ContentType": content_type,
            "ContentLength": size,
        },
        ExpiresIn=UPLOAD_LINK_SECONDS,
        HttpMethod="PUT",
    )
    moment = now or datetime.now(timezone.utc)
    LOGGER.info(
        "signed an assistant attachment upload for %s (%s, %d bytes)",
        caller.get("subject") or "(none)",
        content_type,
        size,
    )
    return {
        "AttachmentId": attachment_id,
        "ConversationId": conversation_id,
        "UploadUrl": url,
        "ContentType": content_type,
        "Size": size,
        "ExpiresAt": _iso(moment + timedelta(seconds=ASSISTANT_ATTACHMENT_LIFETIME_SECONDS)),
    }


#: What S3 answers for an object that is not there: 404, or 403 to a reader without
#: list permission, which this function's role deliberately has none of. The code
#: is logged, so a 403 from a grant gone missing can be told from a 404.
_ABSENT_CODES = frozenset({"404", "403", "NoSuchKey", "NotFound", "Forbidden", "AccessDenied"})


def get_assistant_attachment(
    arguments: Mapping[str, Any], caller: Mapping[str, Any], now: Optional[datetime] = None
) -> Optional[Dict[str, Any]]:
    """The requester's file with this id in the meeting's conversation, or None.

    Backend roles only. The key is built from the requester the backend names,
    so only that person's own files are ever found. None for a file that is
    not there or is older than the attachment lifetime, and for every file once
    the meeting's transcript is deleted with everything drawn from it; a file
    of a type or size the assistant does not read is answered without a link.
    """
    if not caller.get("is_backend"):
        raise ForbiddenError("Unauthorized: backend roles only")
    call_id = arguments["callId"]
    conversation_id = arguments.get("conversationId")
    attachment_id = arguments.get("attachmentId")
    requester = arguments.get("requester")
    if not isinstance(requester, str) or not requester.strip():
        raise BadRequestError("requester is required")
    key = assistant_key(call_id, requester.strip(), conversation_id, attachment_id)
    # The meeting's files go with its transcript when it is deleted with
    # everything, so none is answered after it, including one stored through
    # an upload link signed just before. A raw_content deletion keeps them.
    if transcript_deletion(call_id) not in (None, SCOPE_RAW_CONTENT):
        LOGGER.info("no assistant attachment answered: the transcript has been deleted")
        return None
    try:
        head = S3.head_object(Bucket=RECORDINGS_BUCKET, Key=key)
    except ClientError as error:
        code = str((error.response.get("Error") or {}).get("Code"))
        if code in _ABSENT_CODES:
            # The code only: never the key or the requester.
            LOGGER.info("no assistant attachment answered: S3 %s", code)
            return None
        raise
    uploaded = head.get("LastModified")
    if not isinstance(uploaded, datetime):
        return None
    expires = uploaded + timedelta(seconds=ASSISTANT_ATTACHMENT_LIFETIME_SECONDS)
    if (now or datetime.now(timezone.utc)) >= expires:
        LOGGER.info("no assistant attachment answered: older than its lifetime")
        return None
    content_type = head.get("ContentType")
    size = head.get("ContentLength")
    limit = assistant_limit(content_type)
    readable = limit is not None and isinstance(size, int) and 0 < size <= limit
    link = None
    if readable:
        link = S3.generate_presigned_url(
            "get_object",
            Params={"Bucket": RECORDINGS_BUCKET, "Key": key, "ResponseContentType": content_type},
            ExpiresIn=LINK_SECONDS,
        )
    return {
        "AttachmentId": attachment_id,
        "CallId": call_id,
        "ConversationId": conversation_id,
        "ContentType": content_type,
        "Size": size,
        "UploadedAt": _iso(uploaded),
        "ExpiresAt": _iso(expires),
        "DownloadUrl": link,
    }


FIELDS_ANSWERED = (
    "getChatAttachments",
    "createAssistantAttachmentUpload",
    "getAssistantAttachment",
)


def handler(event: Dict[str, Any], _context: Any) -> Any:
    """AppSync Lambda resolver entry point (``videoKeyframesLambda.js``-style payload)."""
    field = ((event.get("info") or {}).get("fieldName")) or ""
    arguments = event.get("arguments") or {}
    if field not in FIELDS_ANSWERED:
        raise BadRequestError(f"unsupported field {field}")
    caller = caller_of(event)
    if field == "createAssistantAttachmentUpload":
        call_id = (arguments.get("input") or {}).get("CallId")
        if not isinstance(call_id, str) or not call_id:
            raise BadRequestError("CallId is required")
        require_call_access(caller, call_id)
        return create_assistant_attachment_upload(arguments, caller)
    call_id = arguments.get("callId")
    if not isinstance(call_id, str) or not call_id:
        raise BadRequestError("callId is required")
    if field == "getAssistantAttachment":
        return get_assistant_attachment(arguments, caller)
    require_call_access(caller, call_id)
    return get_chat_attachments(arguments, caller)
