#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A meeting's whiteboards: the AppSync resolver, and the assistant that updates them.

Reached two ways:

* **The resolver** for ``listMeetingWhiteboards``, ``getMeetingWhiteboard``,
  ``listMeetingWhiteboardVersions``, ``createMeetingWhiteboard``,
  ``updateMeetingWhiteboard``, ``deleteMeetingWhiteboard``,
  ``updateCallWhiteboards`` and ``requestWhiteboardUpdate``, through
  meetingWhiteboards.request.vtl. Who may read is the getCall rule and who may
  write the updateCallAgenda rule: an Admin, the meeting's owner, a user it is
  shared with, or a backend role. A write is one DynamoDB transaction that
  checks the meeting row (it exists, its transcript is not deleted, and the
  caller may change it, restated as a condition), checks the whiteboard's
  version as read, and stores the new version beside the whiteboard, so access
  and concurrency are judged at the moment of the write.
* **A meeting playbook** applied to a meeting, or the playbooks to choose from
  (``applyMeetingPlaybook``, ``meetingPlaybookOptions``, and an asynchronous
  ``{PlaybookApply}`` from the call event processor for a new meeting); see
  playbooks.py and docs/meeting-playbooks.md.
* **A run** of the assistant -- invoked asynchronously by the call event
  processor for a finished speech segment of a meeting whose
  ``WhiteboardsEnabled`` is true, once more when the meeting ends (tried again
  by a one-time schedule when another run holds the meeting then), and on
  request. A run takes the meeting's lease (lma_live_pass, on ``wb#<CallId>`` /
  ``updater``), reads what was said since the last run, makes one model call for
  all the whiteboards it updates, and writes each change through the
  ``updateMeetingWhiteboard`` mutation as the assistant, so open pages update
  and the resolver's rules apply to it as to anyone: a panel a user wrote is
  never changed by it.

Everything is stored under ``wb#<CallId>``: each whiteboard (``b#<id>``), each
of its versions (``v#<id>#<version>``), a count of the meeting's whiteboards
(``index``), a per-minute write counter (``r#<minute>``) and the run's state
(``updater``). Every row takes the transcript's expiry, because a whiteboard is
drawn from the transcript, and the partition is deleted when the transcript is
deleted after the summary and when the meeting is deleted. See
docs/meeting-whiteboards.md.

A transcript deleted with the Retention section's ``raw_content`` scope keeps the
whiteboards (lma_config.drawn_content_deleted): they are still read, and people
may still create, change and delete them. The assistant, which writes from the
transcript, writes nothing more, and the assistant's updates can no longer be
turned on, run on request or set up by a playbook.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

import boto3
import updater
from bedrock_compat import (
    PROMPT_CACHE_MESSAGES,
    PROMPT_CACHE_SYSTEM,
    PROMPT_CACHE_TOOLS,
    additional_request_fields,
    build_inference_config,
    prompt_cache_sections,
)
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import ClientError

# pylint: disable=import-error
from lma_config import (
    LANGUAGE_MODELS,
    MEETING_ASSIST,
    TRANSCRIPT_SCOPE_RAW_CONTENT,
    drawn_content_deleted,
    read_setting,
    recorded_scope,
    resolve_model_id,
)
from lma_live_pass import LivePass
from lma_live_pass import segments as live_pass
from lma_metering import MeteringWriter, bedrock_service, bedrock_usage
from lma_notifications import NotificationError, appsync_graphql, transcript_expires_after
from lma_whiteboards import rules

# pylint: enable=import-error

# Standard logging rather than Powertools: the layer that carries Powertools is
# built for arm64 only, as for the live guidance analyzer.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION_OVERRIDE") or os.environ.get("AWS_REGION", "")
#: The model when the configuration cannot be read; the Meeting Assistant
#: model's shipped default in setting_defaults.json.
FALLBACK_MODEL_ID = "global.anthropic.claude-haiku-5-5"
#: The metering context the meeting cost estimate lists the assistant's runs under.
METERING_CONTEXT = "MeetingWhiteboards"
#: Longer than the function's timeout, so a stopped run cannot hold its meeting longer.
LEASE_SECONDS = int(os.environ.get("LEASE_SECONDS", "180"))
#: The answer's output tokens for one whiteboard, and for each further one the
#: run updates (a meeting playbook makes several), up to RUN_MAX_TOKENS_CAP: a run
#: rewrites every panel it changes, so a fixed cap truncated runs over three
#: whiteboards, and a truncated answer is dropped whole.
RUN_MAX_TOKENS = 2500
RUN_TOKENS_PER_EXTRA_BOARD = 1500
RUN_MAX_TOKENS_CAP = 8000


def run_max_tokens(boards: int) -> int:
    """The output cap of a run that updates ``boards`` whiteboards."""
    extra = max(0, int(boards) - 1) * RUN_TOKENS_PER_EXTRA_BOARD
    return min(RUN_MAX_TOKENS_CAP, RUN_MAX_TOKENS + extra)


#: Write attempts on one meeting's whiteboards in a UTC minute, people and assistant
#: together, counted before the write whether or not it is stored.
WRITES_PER_MINUTE = 60
MAX_VERSION_PAGE = 50
MAX_TRANSCRIPT_PAGES = 100

CLIENT_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 3})
DYNAMODB = boto3.client("dynamodb", config=CLIENT_CONFIG)
SERIALIZER = TypeSerializer()
DESERIALIZER = TypeDeserializer()
#: The run's state row (``updater``), which also holds the pending-playbook marker.
STATE_SORT_KEY = "updater"
LIVE = LivePass(
    DYNAMODB,
    EVENT_SOURCING_TABLE,
    prefix="wb#",
    sort_key=STATE_SORT_KEY,
    lease_seconds=LEASE_SECONDS,
    name="whiteboards",
    # The meeting's gate row, which the call event processor counts on.
    gate=True,
)
# Every model call is billed to its meeting. Inert when METERING_TABLE_NAME is unset.
METERING = MeteringWriter(source="meeting-whiteboards", client=DYNAMODB)
_BEDROCK = None


def bedrock():
    """The Bedrock client, made on first use (resolver invocations never need it)."""
    global _BEDROCK  # pylint: disable=global-statement
    if _BEDROCK is None:
        _BEDROCK = boto3.client(
            "bedrock-runtime",
            region_name=BEDROCK_REGION or None,
            config=Config(retries={"max_attempts": 50, "mode": "adaptive"}),
        )
    return _BEDROCK


# ── errors ───────────────────────────────────────────────────────────────────
# AppSync reports a Lambda error with the exception's class name as its type,
# which the page and the MCP tools read, so each type is a class of its own.


class ApiError(Exception):
    """A refusal, reported to the caller under ``error_type``."""

    error_type = "WhiteboardInvalid"


def _error_class(name: str) -> type:
    return type(name, (ApiError,), {"error_type": name})


ERRORS: Dict[str, type] = {
    name: _error_class(name)
    for name in (
        "Unauthorized",
        "BadRequest",
        "WhiteboardInvalid",
        "WhiteboardTooLarge",
        "WhiteboardLimit",
        "WhiteboardNotFound",
        "WhiteboardConflict",
        "WhiteboardTranscriptDeleted",
        "WhiteboardRateLimited",
        "WhiteboardUserPanel",
        "WhiteboardAssistantOff",
        "PlaybookChanged",
    )
}


def refuse(error_type: str, message: str) -> ApiError:
    return ERRORS.get(error_type, ERRORS["WhiteboardInvalid"])(message)


def _rules_error(error: rules.WhiteboardError) -> ApiError:
    return refuse(error.error_type, str(error))


# ── values ───────────────────────────────────────────────────────────────────


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(v) for v in value)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _dynamo(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_dynamo(v) for v in value]
    if isinstance(value, dict):
        return {k: _dynamo(v) for k, v in value.items()}
    return value


def _item(value: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: SERIALIZER.serialize(_dynamo(v)) for k, v in value.items() if v is not None}


def _rows(items: Any) -> List[Dict[str, Any]]:
    """Deserialised items of a query page."""
    return [row for row in (_from_item(i) for i in items or []) if row is not None]


def _from_item(item: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if not item:
        return None
    return {k: _plain(DESERIALIZER.deserialize(v)) for k, v in item.items()}


def _conflict(error: ClientError) -> bool:
    return error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


# ── the caller and the meeting ──────────────────────────────────────────────


def caller_of(event: Mapping[str, Any]) -> Dict[str, Any]:
    """Who is asking, from the AppSync ``identity`` block only.

    A request signed with IAM by one of LMA's own roles carries an assumed-role
    ``userArn`` and no user-pool claims, and is the backend.
    """
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or identity.get("groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    user_arn = str(identity.get("userArn") or "")
    is_backend = not claims and ":assumed-role/" in user_arn
    return {
        "username": "" if is_backend else str(identity.get("username") or ""),
        "sub": "" if is_backend else str(claims.get("sub") or ""),
        # The user pool's name, when the token carries it (playbooks.actor_name).
        "name": "" if is_backend else str(claims.get("name") or ""),
        "is_admin": not is_backend and ADMIN_GROUP in groups,
        "is_backend": is_backend,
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


def _meeting_key(call_id: str) -> Dict[str, Any]:
    return {"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}}


def _key(call_id: str, sort_key: str) -> Dict[str, Any]:
    return {"PK": {"S": rules.partition(call_id)}, "SK": {"S": sort_key}}


def read_meeting(call_id: str, *, full: bool = False) -> Optional[Dict[str, Any]]:
    """The meeting row, read consistently: what the rules need, or all of it."""
    kwargs: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "Key": _meeting_key(call_id),
        "ConsistentRead": True,
    }
    if not full:
        kwargs["ProjectionExpression"] = (
            "CallId, #o, SharedWith, TranscriptDeletedAt, TranscriptDeletionScope, "
            "ExpiresAfter, WhiteboardsEnabled, #s"
        )
        kwargs["ExpressionAttributeNames"] = {"#o": "Owner", "#s": "Status"}
    return _from_item(DYNAMODB.get_item(**kwargs).get("Item"))


def may_see(caller: Mapping[str, Any], meeting: Mapping[str, Any]) -> bool:
    """The getCall rule."""
    if caller["is_backend"] or caller["is_admin"]:
        return True
    username = caller["username"]
    return bool(username) and (
        meeting.get("Owner") == username
        or username in shared_with_entries(meeting.get("SharedWith"))
    )


def access_condition(
    caller: Mapping[str, Any], meeting: Mapping[str, Any]
) -> Tuple[str, Dict, Dict]:
    """The caller's right to change the meeting, as a condition restating the read.

    The rule and its form are the meeting preparation resolver's.
    """
    if caller["is_backend"] or caller["is_admin"]:
        return "", {}, {}
    username = caller["username"]
    if username and meeting.get("Owner") == username:
        return (
            "#accessOwner = :accessCaller",
            {"#accessOwner": "Owner"},
            {":accessCaller": {"S": username}},
        )
    shared = meeting.get("SharedWith")
    if username and username in shared_with_entries(shared):
        names = {"#accessOwner": "Owner", "#accessShared": "SharedWith"}
        if isinstance(shared, str):
            return (
                "(#accessOwner = :accessCaller OR #accessShared = :accessSharedAsRead)",
                names,
                {":accessCaller": {"S": username}, ":accessSharedAsRead": {"S": shared}},
            )
        return (
            "(#accessOwner = :accessCaller OR ((attribute_type(#accessShared, :accessList) "
            "OR attribute_type(#accessShared, :accessSet)) AND contains(#accessShared, :accessCaller)))",
            names,
            {
                ":accessCaller": {"S": username},
                ":accessList": {"S": "L"},
                ":accessSet": {"S": "SS"},
            },
        )
    raise refuse("Unauthorized", "Unauthorized: you may not change this meeting")


def required_call_id(data: Mapping[str, Any]) -> str:
    call_id = data.get("CallId")
    if not isinstance(call_id, str) or not call_id:
        raise refuse("BadRequest", "CallId is required")
    return call_id


def load_for_read(caller: Mapping[str, Any], call_id: Any) -> Dict[str, Any]:
    if not isinstance(call_id, str) or not call_id:
        raise refuse("BadRequest", "CallId is required")
    meeting = read_meeting(call_id)
    if meeting is None or not may_see(caller, meeting):
        # The same answer as for a meeting that does not exist, as in getCall.
        raise refuse("Unauthorized", "Unauthorized: you may not see this meeting")
    return meeting


def by_assistant(caller: Mapping[str, Any], data: Optional[Mapping[str, Any]]) -> bool:
    """Whether a write is the assistant's: a backend role naming the assistant as its Source."""
    return bool(caller["is_backend"]) and (
        rules.check_source((data or {}).get("Source")) == rules.SOURCE_ASSISTANT
    )


def transcript_refusal(meeting: Mapping[str, Any], kept_for_people: bool) -> Optional[ApiError]:
    """Why a write is refused because the meeting's transcript is deleted, or None.

    ``kept_for_people`` is a person's create, change or delete of a whiteboard,
    which a deletion with the raw_content scope still takes; it kept them.
    """
    if not meeting.get("TranscriptDeletedAt"):
        return None
    if drawn_content_deleted(meeting):
        return refuse(
            "WhiteboardTranscriptDeleted",
            "The meeting's transcript is deleted, and its whiteboards with it",
        )
    if kept_for_people:
        return None
    return refuse(
        "WhiteboardTranscriptDeleted",
        "The meeting's transcript is deleted. Its whiteboards are kept, and only people change them.",
    )


def load_for_write(
    caller: Mapping[str, Any],
    call_id: Any,
    data: Optional[Mapping[str, Any]] = None,
    *,
    whiteboard_change: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The meeting, and the ConditionCheck that restates what a write depends on.

    ``whiteboard_change`` is a create, change or delete of one whiteboard, with
    the mutation's ``data``: by a person, it is taken after a transcript
    deletion with the raw_content scope too. Every other write, and the
    assistant's, is refused once the transcript is deleted.
    """
    if not isinstance(call_id, str) or not call_id:
        raise refuse("BadRequest", "CallId is required")
    meeting = read_meeting(call_id)
    if meeting is None:
        if caller["is_backend"]:
            raise refuse("WhiteboardNotFound", f"There is no meeting {call_id}")
        raise refuse("Unauthorized", "Unauthorized: you may not change this meeting")
    condition, names, values = access_condition(caller, meeting)
    kept_for_people = whiteboard_change and not by_assistant(caller, data)
    refusal = transcript_refusal(meeting, kept_for_people)
    if refusal is not None:
        raise refusal
    names = {**names, "#accessDeleted": "TranscriptDeletedAt"}
    if kept_for_people:
        # Written while the transcript is kept, or after it was deleted with
        # the raw_content scope, which keeps the whiteboards.
        names["#accessScope"] = "TranscriptDeletionScope"
        values = {**(values or {}), ":keptScope": {"S": TRANSCRIPT_SCOPE_RAW_CONTENT}}
        deleted_clause = "(attribute_not_exists(#accessDeleted) OR #accessScope = :keptScope)"
    else:
        deleted_clause = "attribute_not_exists(#accessDeleted)"
    clauses = ["attribute_exists(PK)", deleted_clause]
    if condition:
        clauses.append(condition)
    check = {
        "ConditionCheck": {
            "TableName": EVENT_SOURCING_TABLE,
            "Key": _meeting_key(call_id),
            "ConditionExpression": " AND ".join(clauses),
            "ExpressionAttributeNames": names,
            **({"ExpressionAttributeValues": values} if values else {}),
        }
    }
    return meeting, check


def actor_and_source(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Tuple[str, str]:
    """Who a change is made by, and whether it is a user's or the assistant's.

    A signed-in user's change is always their own. A backend role names the
    source: ``user`` when it acts for a person (whom ``UpdatedBy`` names), or
    ``assistant``.
    """
    if not caller["is_backend"]:
        return caller["username"], rules.SOURCE_USER
    source = rules.check_source(data.get("Source"))
    if source is None:
        raise refuse("BadRequest", "A backend change names its Source: user or assistant")
    default = rules.ASSISTANT_LABEL if source == rules.SOURCE_ASSISTANT else "LMA"
    return rules.attribution(data.get("UpdatedBy"), default), source


def expiry(meeting: Mapping[str, Any]) -> Optional[int]:
    """The transcript's expiry, capped at the meeting's: whiteboards follow the transcript."""
    # A transcript deletion with the raw_content scope keeps the whiteboards.
    # Once the meeting's transcript was deleted, its recorded scope decides,
    # not the setting as it is now.
    expires = transcript_expires_after(drawn_content=True, scope=recorded_scope(meeting))
    meeting_expiry = meeting.get("ExpiresAfter")
    if isinstance(meeting_expiry, (int, float)) and meeting_expiry > 0:
        expires = min(expires, int(meeting_expiry)) if expires else int(meeting_expiry)
    return expires


def load_settings() -> rules.Settings:
    try:
        raw = read_setting(MEETING_ASSIST.name, "whiteboards", default={})
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the Whiteboards settings; using the shipped ones")
        raw = {}
    return rules.Settings.from_raw(raw)


# ── the store ────────────────────────────────────────────────────────────────


def query_partition(call_id: str, prefix: str, **extra: Any) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    start = None
    for _page in range(MAX_TRANSCRIPT_PAGES):
        kwargs: Dict[str, Any] = {
            "TableName": EVENT_SOURCING_TABLE,
            "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
            "ExpressionAttributeValues": {
                ":pk": {"S": rules.partition(call_id)},
                ":prefix": {"S": prefix},
            },
            **extra,
        }
        if start:
            kwargs["ExclusiveStartKey"] = start
        response = DYNAMODB.query(**kwargs)
        items.extend(_rows(response.get("Items")))
        start = response.get("LastEvaluatedKey")
        if not start:
            break
    return items


def read_boards(call_id: str) -> List[Dict[str, Any]]:
    return rules.sort_whiteboards(query_partition(call_id, "b#"))


def read_board(call_id: str, whiteboard_id: str) -> Optional[Dict[str, Any]]:
    return _from_item(
        DYNAMODB.get_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_key(call_id, rules.head_key(whiteboard_id)),
            ConsistentRead=True,
        ).get("Item")
    )


def count_write(call_id: str, expires: Optional[int]) -> None:
    """One more write this minute; refused past WRITES_PER_MINUTE."""
    minute = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
    try:
        DYNAMODB.update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_key(call_id, f"r#{minute}"),
            UpdateExpression="ADD #c :one SET ExpiresAfter = :ttl",
            ConditionExpression="attribute_not_exists(#c) OR #c < :max",
            ExpressionAttributeNames={"#c": "Count"},
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":max": {"N": str(WRITES_PER_MINUTE)},
                ":ttl": {"N": str(min(int(time.time()) + 3600, expires or 2**31))},
            },
        )
    except ClientError as error:
        if _conflict(error):
            raise refuse(
                "WhiteboardRateLimited",
                f"A meeting's whiteboards take at most {WRITES_PER_MINUTE} changes a minute",
            ) from error
        raise


def _head_row(call_id: str, board: Mapping[str, Any], expires: Optional[int]) -> Dict[str, Any]:
    return _item(
        {
            **board,
            "PK": rules.partition(call_id),
            "SK": rules.head_key(board["WhiteboardId"]),
            "CallId": call_id,
            "ExpiresAfter": expires,
        }
    )


def _version_row(  # pylint: disable=too-many-arguments
    call_id: str,
    board: Mapping[str, Any],
    source: str,
    changed: List[str],
    expires: Optional[int],
) -> Dict[str, Any]:
    return _item(
        {
            "PK": rules.partition(call_id),
            "SK": rules.version_key(board["WhiteboardId"], board["Version"]),
            "CallId": call_id,
            "WhiteboardId": board["WhiteboardId"],
            "Version": board["Version"],
            "Title": board.get("Title"),
            "Template": board.get("Template"),
            "Instructions": board.get("Instructions"),
            "AssistantUpdates": board.get("AssistantUpdates"),
            "Panels": board.get("Panels"),
            "Source": source,
            "ChangedPanels": changed,
            "UpdatedBy": board.get("UpdatedBy"),
            "UpdatedAt": board.get("UpdatedAt"),
            "ExpiresAfter": expires,
        }
    )


#: Attempts in all at a transaction another write to the same items cancelled
#: (TransactionConflict), and the pause before attempt n: n times this, in seconds.
TRANSACTION_ATTEMPTS = 4
TRANSACTION_BACKOFF_SECONDS = 0.15


def _transact(items: List[Dict[str, Any]]) -> Optional[List[str]]:
    """Write ``items`` together; None, or the cancellation reason code of each item.

    A transaction cancelled only because another write to the same items was in
    progress (TransactionConflict, as when a playbook's whiteboards are made while
    another call counts the meeting's whiteboards) wrote nothing, so it is tried
    up to TRANSACTION_ATTEMPTS times in all. Any other reason is answered at once.
    """
    reasons: List[str] = []
    for attempt in range(TRANSACTION_ATTEMPTS):
        if attempt:
            time.sleep(TRANSACTION_BACKOFF_SECONDS * attempt)
        try:
            DYNAMODB.transact_write_items(TransactItems=items)  # type: ignore[arg-type]
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            cancelled = error.response.get("CancellationReasons") or []
            reasons = [str((r or {}).get("Code") or "None") for r in cancelled] or ["Unknown"]
            if "TransactionConflict" in reasons and all(
                r in ("None", "TransactionConflict") for r in reasons
            ):
                continue
            return reasons
        return None
    LOGGER.warning("A whiteboard transaction kept conflicting with other writes; not stored")
    return reasons


def _meeting_refusal(
    caller: Mapping[str, Any], call_id: str, kept_for_people: bool = False
) -> ApiError:
    """Why the meeting's condition failed, from the meeting as it is now."""
    meeting = read_meeting(call_id)
    if meeting is None:
        return refuse("WhiteboardNotFound", f"There is no meeting {call_id}")
    refusal = transcript_refusal(meeting, kept_for_people)
    if refusal is not None:
        return refusal
    return refuse("Unauthorized", "Unauthorized: you may not change this meeting")


def _answer(
    call_id: str, board: Mapping[str, Any], meeting: Mapping[str, Any], **extra: Any
) -> Dict:
    """A mutation's answer: the whiteboard, with the meeting's Owner and SharedWith,
    which dDbPutCondition.response.vtl publishes in the subscription's form."""
    out = {k: v for k, v in board.items() if k not in ("PK", "SK", "ExpiresAfter")}
    out.update(CallId=call_id, Owner=meeting.get("Owner"), SharedWith=meeting.get("SharedWith"))
    out.update(extra)
    return out


# ── the resolver's operations ───────────────────────────────────────────────


def list_whiteboards(caller: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    call_id = required_call_id(arguments)
    meeting = load_for_read(caller, call_id)
    settings = load_settings()
    items = [] if drawn_content_deleted(meeting) else read_boards(call_id)
    return {
        "CallId": call_id,
        "Items": [_answer(call_id, b, meeting) for b in items],
        "WhiteboardsEnabled": meeting.get("WhiteboardsEnabled") is True,
        "AssistantAvailable": settings.assistant_available,
        "MaxWhiteboards": settings.max_whiteboards,
        "Writable": not drawn_content_deleted(meeting),
    }


def get_whiteboard(
    caller: Mapping[str, Any], arguments: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    call_id = required_call_id(arguments)
    meeting = load_for_read(caller, call_id)
    whiteboard_id = rules_id(arguments.get("WhiteboardId"))
    # A meeting whose transcript is deleted with everything has no
    # whiteboards, as in list_whiteboards, also before the sweep of its rows
    # has reached them.
    if drawn_content_deleted(meeting):
        return None
    version = arguments.get("Version")
    if version is None:
        board = read_board(call_id, whiteboard_id)
    else:
        board = _from_item(
            DYNAMODB.get_item(
                TableName=EVENT_SOURCING_TABLE,
                Key=_key(call_id, rules.version_key(whiteboard_id, int(version))),
            ).get("Item")
        )
    return _answer(call_id, board, meeting) if board else None


def _encode_token(key: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not key:
        return None
    return base64.urlsafe_b64encode(json.dumps(key).encode("utf-8")).decode("ascii")


def _decode_token(token: Any, call_id: str, whiteboard_id: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        key = json.loads(base64.urlsafe_b64decode(str(token).encode("ascii")))
        pk, sk = key["PK"]["S"], key["SK"]["S"]
    except (ValueError, KeyError, TypeError) as error:
        raise refuse("BadRequest", "NextToken is not one this query gave") from error
    # Only a key of this whiteboard's versions, so a token cannot reach other rows.
    if pk != rules.partition(call_id) or not sk.startswith(f"v#{whiteboard_id}#"):
        raise refuse("BadRequest", "NextToken is not one this query gave")
    return {"PK": {"S": pk}, "SK": {"S": sk}}


def list_versions(caller: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    call_id = required_call_id(arguments)
    meeting = load_for_read(caller, call_id)
    whiteboard_id = rules_id(arguments.get("WhiteboardId"))
    try:
        limit = max(1, min(MAX_VERSION_PAGE, int(arguments.get("Limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    kwargs: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
        "ExpressionAttributeValues": {
            ":pk": {"S": rules.partition(call_id)},
            ":prefix": {"S": f"v#{whiteboard_id}#"},
        },
        "ScanIndexForward": False,
        "Limit": limit,
        # The list without the panels; a version's panels are read on their own.
        "ProjectionExpression": "PK, SK, WhiteboardId, #v, Title, #s, ChangedPanels, UpdatedBy, UpdatedAt",
        "ExpressionAttributeNames": {"#s": "Source", "#v": "Version"},
    }
    # No versions once the meeting's transcript is deleted with everything, as
    # in get_whiteboard.
    if drawn_content_deleted(meeting):
        return {"Items": [], "NextToken": None}
    start = _decode_token(arguments.get("NextToken"), call_id, whiteboard_id)
    if start:
        kwargs["ExclusiveStartKey"] = start
    response = DYNAMODB.query(**kwargs)
    items = _rows(response.get("Items"))
    return {
        "Items": [_answer(call_id, i, meeting) for i in items],
        "NextToken": _encode_token(response.get("LastEvaluatedKey")),
    }


def rules_id(value: Any) -> str:
    try:
        return rules.check_id(value, "WhiteboardId")
    except rules.WhiteboardError as error:
        raise _rules_error(error) from error


def create_whiteboard(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict[str, Any]:
    call_id = required_call_id(data)
    meeting, check = load_for_write(caller, call_id, data, whiteboard_change=True)
    actor, source = actor_and_source(caller, data)
    settings = load_settings()
    try:
        board = rules.new_whiteboard(
            whiteboard_id=rules.new_id(),
            title=data.get("Title"),
            template=data.get("Template"),
            instructions=data.get("Instructions"),
            assistant_updates=data.get("AssistantUpdates"),
            panels=data.get("Panels"),
            source=source,
            actor=actor,
            now=now_iso(),
        )
    except rules.WhiteboardError as error:
        raise _rules_error(error) from error
    expires = expiry(meeting)
    count_write(call_id, expires)
    index_values: Dict[str, Any] = {
        ":one": {"N": "1"},
        ":max": {"N": str(settings.max_whiteboards)},
    }
    index_update = "ADD Boards :one"
    if expires:
        # The count expires with the meeting record, never before any of the
        # whiteboards it counts (each is capped at the meeting's expiry), so a
        # whiteboard made late in the transcript's retention is still counted
        # and can still be deleted.
        meeting_expiry = meeting.get("ExpiresAfter")
        counter_expiry = (
            int(meeting_expiry)
            if isinstance(meeting_expiry, (int, float)) and meeting_expiry > 0
            else expires
        )
        index_values[":ttl"] = {"N": str(max(counter_expiry, expires))}
        index_update += " SET ExpiresAfter = :ttl"
    reasons = _transact(
        [
            check,
            {
                "Update": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Key": _key(call_id, "index"),
                    "UpdateExpression": index_update,
                    "ConditionExpression": "attribute_not_exists(Boards) OR Boards < :max",
                    "ExpressionAttributeValues": index_values,
                }
            },
            {
                "Put": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Item": _head_row(call_id, board, expires),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
            {
                "Put": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Item": _version_row(
                        call_id, board, source, [p["PanelId"] for p in board["Panels"]], expires
                    ),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
        ]
    )
    if reasons:
        if reasons[0] == "ConditionalCheckFailed":
            raise _meeting_refusal(caller, call_id, not by_assistant(caller, data))
        if reasons[1] == "ConditionalCheckFailed":
            raise refuse(
                "WhiteboardLimit", f"A meeting has at most {settings.max_whiteboards} whiteboards"
            )
        raise refuse("WhiteboardConflict", "The whiteboard could not be stored; try again")
    LOGGER.info("Whiteboard %s created on %s by %s", board["WhiteboardId"], call_id, source)
    return _answer(call_id, board, meeting)


#: Attempts at an AppendToPanel change before a whiteboard that keeps changing is reported.
APPEND_ATTEMPTS = 8
#: The pause before attempt n reads the whiteboard again: n times this, in seconds.
APPEND_BACKOFF_SECONDS = 0.05


def _same_title(a: Any, b: Any) -> bool:
    return " ".join(str(a or "").split()).casefold() == " ".join(str(b or "").split()).casefold()


def append_panels(
    board: Mapping[str, Any],
    title: str,
    content: str,
    keep_with_assistant: bool,
    panel_id: str = "",
) -> List[Dict[str, Any]]:
    """The whole panel list of ``board`` with ``content`` added to the panel titled ``title``.

    The Markdown panel ``panel_id`` (the one the sender chose) when the
    whiteboard still has it, else the first Markdown panel of that title
    (compared ignoring case and spacing), gets the text at its end, after a
    blank line; without one, a new panel of that title is added after the
    others. A panel kept by the
    assistant stays the assistant's when ``keep_with_assistant``; otherwise
    the changed panel becomes the sender's (rules.apply_change). The rules
    check the result as for any change: the panel count and the text limits.
    """
    panels = [
        {
            "PanelId": p.get("PanelId"),
            "Title": p.get("Title"),
            "Kind": p.get("Kind") or rules.KIND_MARKDOWN,
            "Content": p.get("Content") or "",
        }
        for p in board.get("Panels") or []
    ]
    stored = {p.get("PanelId"): p for p in board.get("Panels") or []}
    chosen = [p for p in panels if panel_id and p["PanelId"] == panel_id]
    for panel in chosen + panels:
        if panel["Kind"] == rules.KIND_MARKDOWN and (
            panel in chosen or _same_title(panel["Title"], title)
        ):
            existing = str(panel["Content"]).rstrip()
            panel["Content"] = f"{existing}\n\n{content}" if existing else content
            source = stored.get(panel["PanelId"], {}).get("Source")
            if keep_with_assistant and source == rules.SOURCE_ASSISTANT:
                panel["Source"] = rules.SOURCE_ASSISTANT
            return panels
    return panels + [{"Title": title, "Kind": rules.KIND_MARKDOWN, "Content": content}]


def _append_input(data: Mapping[str, Any]) -> Optional[Tuple[str, str, bool, str]]:
    """An AppendToPanel change's panel title, text, choice and panel; None when it has none."""
    raw = data.get("AppendToPanel")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise refuse("BadRequest", "AppendToPanel must be an object")
    if any(
        data.get(k) is not None for k in ("Panels", "Title", "Instructions", "RestoreVersion")
    ) or (data.get("AssistantUpdates") is not None):
        raise refuse("BadRequest", "AppendToPanel is sent without other changes")
    title = " ".join(str(raw.get("Title") or "").split())
    content = str(raw.get("Content") or "").strip()
    if not title or not content:
        raise refuse("BadRequest", "AppendToPanel needs a Title and some Content")
    return title, content, raw.get("KeepWithAssistant") is True, str(raw.get("PanelId") or "")


def update_whiteboard(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict[str, Any]:
    call_id = required_call_id(data)
    meeting, check = load_for_write(caller, call_id, data, whiteboard_change=True)
    actor, source = actor_and_source(caller, data)
    whiteboard_id = rules_id(data.get("WhiteboardId"))
    board = read_board(call_id, whiteboard_id)
    if board is None:
        raise refuse("WhiteboardNotFound", "There is no such whiteboard on this meeting")
    append = _append_input(data)
    if append is not None:
        # Made on the whiteboard as it is when the change arrives, not on the
        # sender's version: two people adding to "Pinned answers" at once both
        # land in one panel. A change made meanwhile is read again and the text
        # added to it, so nothing is added twice and nothing is lost.
        for attempt in range(APPEND_ATTEMPTS):
            try:
                return _write_update(
                    caller,
                    call_id,
                    meeting,
                    check,
                    board,
                    source,
                    actor,
                    {"Panels": append_panels(board, *append)},
                )
            except ApiError as error:
                if error.error_type != "WhiteboardConflict":
                    raise
            time.sleep(APPEND_BACKOFF_SECONDS * (attempt + 1))
            board = read_board(call_id, whiteboard_id)
            if board is None:
                raise refuse("WhiteboardNotFound", "The whiteboard was deleted")
        raise refuse("WhiteboardConflict", "The whiteboard kept changing; try again in a moment")
    try:
        base = int(data.get("BaseVersion"))  # type: ignore[arg-type]  # None: TypeError, refused
    except (TypeError, ValueError) as error:
        raise refuse("BadRequest", "BaseVersion is required") from error
    if base != board.get("Version"):
        raise refuse(
            "WhiteboardConflict",
            f"The whiteboard has changed since version {base}; it is at version {board.get('Version')}",
        )
    return _write_update(caller, call_id, meeting, check, board, source, actor, data)


def _write_update(  # pylint: disable=too-many-arguments
    caller: Mapping[str, Any],
    call_id: str,
    meeting: Mapping[str, Any],
    check: Mapping[str, Any],
    board: Mapping[str, Any],
    source: str,
    actor: str,
    data: Mapping[str, Any],
) -> Dict[str, Any]:
    """Apply ``data`` to ``board`` and write it, conditional on the version ``board`` is at."""
    whiteboard_id = str(board.get("WhiteboardId"))
    base = int(board.get("Version") or 0)
    now = now_iso()
    try:
        if data.get("RestoreVersion") is not None:
            if source != rules.SOURCE_USER:
                raise rules.WhiteboardError("Only a user restores a version", "WhiteboardUserPanel")
            snapshot = _from_item(
                DYNAMODB.get_item(
                    TableName=EVENT_SOURCING_TABLE,
                    Key=_key(
                        call_id, rules.version_key(whiteboard_id, int(data["RestoreVersion"]))
                    ),
                ).get("Item")
            )
            if snapshot is None:
                raise rules.WhiteboardError("There is no such version", "WhiteboardNotFound")
            change = rules.restore(board, snapshot, actor=actor, now=now)
        else:
            change = rules.apply_change(
                board,
                source=source,
                actor=actor,
                now=now,
                title=data.get("Title"),
                instructions=data.get("Instructions"),
                assistant_updates=data.get("AssistantUpdates"),
                panels=data.get("Panels"),
            )
    except rules.WhiteboardError as error:
        raise _rules_error(error) from error
    if not change.changed:
        return _answer(call_id, board, meeting)
    expires = expiry(meeting)
    count_write(call_id, expires)
    # Every version expires with its whiteboard, which keeps the expiry it was
    # given when it was made, so no version outlives the whiteboard it belongs to.
    board_expiry = board.get("ExpiresAfter") or expires
    reasons = _transact(
        [
            check,
            {
                "Put": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Item": _head_row(call_id, change.board, board_expiry),
                    "ConditionExpression": "#v = :base",
                    "ExpressionAttributeNames": {"#v": "Version"},
                    "ExpressionAttributeValues": {":base": {"N": str(base)}},
                }
            },
            {
                "Put": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Item": _version_row(
                        call_id, change.board, source, change.changed_panels, board_expiry
                    ),
                    "ConditionExpression": "attribute_not_exists(PK)",
                }
            },
        ]
    )
    if reasons:
        if reasons[0] == "ConditionalCheckFailed":
            raise _meeting_refusal(caller, call_id, not by_assistant(caller, data))
        if read_board(call_id, whiteboard_id) is None:
            raise refuse("WhiteboardNotFound", "The whiteboard was deleted")
        raise refuse("WhiteboardConflict", "The whiteboard changed while this change was made")
    return _answer(call_id, change.board, meeting)


def delete_whiteboard(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict[str, Any]:
    call_id = required_call_id(data)
    meeting, check = load_for_write(caller, call_id, data, whiteboard_change=True)
    whiteboard_id = rules_id(data.get("WhiteboardId"))
    board = read_board(call_id, whiteboard_id)
    if board is None:
        raise refuse("WhiteboardNotFound", "There is no such whiteboard on this meeting")
    count_write(call_id, expiry(meeting))
    reasons = _transact(
        [
            check,
            {
                "Delete": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Key": _key(call_id, rules.head_key(whiteboard_id)),
                    "ConditionExpression": "attribute_exists(PK)",
                }
            },
            {
                "Update": {
                    "TableName": EVENT_SOURCING_TABLE,
                    "Key": _key(call_id, "index"),
                    "UpdateExpression": "ADD Boards :minus",
                    "ConditionExpression": "attribute_exists(Boards) AND Boards > :zero",
                    "ExpressionAttributeValues": {":minus": {"N": "-1"}, ":zero": {"N": "0"}},
                }
            },
        ]
    )
    if reasons:
        if reasons[0] == "ConditionalCheckFailed":
            raise _meeting_refusal(caller, call_id, not by_assistant(caller, data))
        raise refuse("WhiteboardNotFound", "The whiteboard was already deleted")
    delete_rows(call_id, f"v#{whiteboard_id}#")
    LOGGER.info("Whiteboard %s deleted from %s", whiteboard_id, call_id)
    return _answer(
        call_id,
        {
            "WhiteboardId": whiteboard_id,
            "Title": board.get("Title"),
            "Version": board.get("Version"),
            "Panels": [],
        },
        meeting,
        Deleted=True,
    )


def delete_rows(call_id: str, prefix: str) -> int:
    """Delete the rows of a meeting's whiteboards under one sort-key prefix.

    Returns the number of rows that remain because DynamoDB left them
    unprocessed through every attempt; 0 when every row was deleted. Such rows
    are logged, not raised: the deletion they follow is already committed, and
    they are removed at their expiry, or when the meeting's transcript or the
    meeting is deleted.
    """
    keys = [
        {"PK": {"S": rules.partition(call_id)}, "SK": {"S": row["SK"]}}
        for row in query_partition(call_id, prefix, ProjectionExpression="PK, SK")
    ]
    remaining = 0
    for start in range(0, len(keys), 25):
        requests = [{"DeleteRequest": {"Key": key}} for key in keys[start : start + 25]]
        pending: Any = {EVENT_SOURCING_TABLE: requests}
        for _attempt in range(5):
            response = DYNAMODB.batch_write_item(RequestItems=pending)
            pending = response.get("UnprocessedItems") or {}
            if not pending:
                break
        remaining += sum(len(items) for items in pending.values())
    if remaining:
        LOGGER.warning(
            "%d of %d whiteboard rows under %s of %s were not deleted; they remain until "
            "their expiry or the deletion of the meeting's transcript",
            remaining,
            len(keys),
            prefix,
            call_id,
        )
    return remaining


def update_call_whiteboards(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict[str, Any]:
    """Turn the assistant's updates on or off for the meeting; the meeting row afterwards."""
    call_id = required_call_id(data)
    meeting, check = load_for_write(caller, call_id)
    del meeting
    enabled = data.get("WhiteboardsEnabled")
    if not isinstance(enabled, bool):
        raise refuse("BadRequest", "WhiteboardsEnabled must be true or false")
    condition = check["ConditionCheck"]
    try:
        result = DYNAMODB.update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_meeting_key(call_id),
            UpdateExpression="SET #w = :w",
            ConditionExpression=condition["ConditionExpression"],
            ExpressionAttributeNames={
                **condition["ExpressionAttributeNames"],
                "#w": "WhiteboardsEnabled",
            },
            ExpressionAttributeValues={
                **condition.get("ExpressionAttributeValues", {}),
                ":w": {"BOOL": enabled},
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as error:
        if _conflict(error):
            raise _meeting_refusal(caller, call_id) from error
        raise
    return _from_item(result["Attributes"]) or {}


def request_update(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict[str, Any]:
    """Update now: a run that does not wait for the interval, as the caller."""
    call_id = required_call_id(data)
    load_for_write(caller, call_id)
    result = run(call_id, trigger="request")
    if result.get("ran"):
        return {
            "Success": True,
            "Message": result.get("reason") or "Updated",
            "Updated": result.get("updated", 0),
        }
    return {"Success": False, "Message": result.get("reason") or "Not updated", "Updated": 0}


QUERIES = {
    "listMeetingWhiteboards": list_whiteboards,
    "getMeetingWhiteboard": get_whiteboard,
    "listMeetingWhiteboardVersions": list_versions,
}
MUTATIONS = {
    "createMeetingWhiteboard": create_whiteboard,
    "updateMeetingWhiteboard": update_whiteboard,
    "deleteMeetingWhiteboard": delete_whiteboard,
    "updateCallWhiteboards": update_call_whiteboards,
}


# ── the assistant's run ──────────────────────────────────────────────────────

_BOARD_FIELDS = """
    CallId WhiteboardId Title Template Instructions AssistantUpdates Version
    CreatedBy CreatedAt UpdatedBy UpdatedAt Deleted Owner SharedWith
    Panels { PanelId Title Kind Content Source UpdatedBy UpdatedAt }
"""
UPDATE_MUTATION = (
    "mutation UpdateMeetingWhiteboard($input: UpdateMeetingWhiteboardInput!) {\n"
    "  updateMeetingWhiteboard(input: $input) {" + _BOARD_FIELDS + "}\n}"
)
CREATE_MUTATION = (
    "mutation CreateMeetingWhiteboard($input: CreateMeetingWhiteboardInput!) {\n"
    "  createMeetingWhiteboard(input: $input) {" + _BOARD_FIELDS + "}\n}"
)

# The full Call field set onUpdateCall selects (the live guidance analyzer's
# copy), for applyMeetingPlaybook sent as the backend: AppSync publishes a
# mutation's own response to that subscription, and a field the subscription
# selects that the mutation did not arrives as null in every open page.
SUBSCRIBED_CALL_FIELDS = """
      PK
      SK
      CallId
      AgentId
      CallSummaryText
      CallSummaryState
      DetectedLanguages
      TranscriptionPause
      SpeakerIdentities
      Agenda
      AgendaSource
      AgendaUpdatedBy
      AgendaUpdatedAt
      Labels {
        Key
        Value
      }
      Audience
      MeetingMetadataUpdatedAt
      MeetingContext
      MeetingContextUpdatedBy
      MeetingContextUpdatedAt
      Checklist {
        ItemId
        Text
        Kind
        Priority
        Source
        Status
        StatusSource
        Evidence {
          SegmentId
          StartTime
          Quote
        }
        Note
        UpdatedBy
        UpdatedAt
      }
      ChecklistUpdatedAt
      SummaryProfile
      GuidanceEnabled
      WhiteboardsEnabled
      Playbook {
        SkillId Name DisplayName Requested AppliedAt AppliedBy Origin
        Guidance { Checks Assertiveness MaxItemsPer10Min }
        QuickActions { Label Prompt }
        Whiteboards { WhiteboardId Title Template Reused }
        Notes
        Previous { GuidanceEnabled WhiteboardsEnabled }
      }
      PlaybookUpdatedAt
      ActionItems {
        Text
        Owner
        DueDate
        DueText
        StartTime
        SegmentId
      }
      MeetingPlatform
      Status
      FailureReason
      UpdatedAt
      CreatedAt
      CustomerPhoneNumber
      SystemPhoneNumber
      RecordingUrl
      VideoRecordingUrl
      RecordingUrls
      RecordingUrlSessions
      VideoRecordingUrls
      VideoRecordingUrlSessions
      SessionNumber
      SessionOffsetSeconds
      SessionStartedNumber
      Sessions { SessionNumber OffsetSeconds StartedAt }
      Owner
      SharedWith
      TotalConversationDurationMillis
      Sentiment {
        OverallSentiment { REMOTE LOCAL AGENT CALLER }
        SentimentByPeriod {
          QUARTER {
            REMOTE { BeginOffsetMillis EndOffsetMillis Score }
            LOCAL { BeginOffsetMillis EndOffsetMillis Score }
            AGENT { BeginOffsetMillis EndOffsetMillis Score }
            CALLER { BeginOffsetMillis EndOffsetMillis Score }
          }
        }
      }
"""

#: Triggers that need only one new segment rather than minNewSegments: a run
#: on request (which waits REQUEST_GAP_SECONDS after the previous run instead
#: of the interval) and the run at a meeting's end (which waits only for the
#: lease).
EAGER_TRIGGERS = ("request", "final")
#: A follow-up after a pause, run by a one-time schedule the call event processor
#: makes an interval after a segment it queued no run for: it reads whatever is
#: new, one segment or more, and waits out Seconds between runs like an
#: automatic run.
PAUSE_TRIGGER = "pause"
#: The triggers that run as the meeting goes, and stop once it has ended.
LIVE_TRIGGERS = ("auto", PAUSE_TRIGGER)
#: The least time between a run on request and the run before it, so repeated
#: presses of Update now cannot use up a meeting's runs at most.
REQUEST_GAP_SECONDS = 30
#: A meeting that runs a playbook starts with the playbook's whiteboards and
#: nothing in them, so its first runs need only this many new segments (or
#: New transcript segments a run needs, when that is lower) rather than the
#: usual number: the whiteboards fill in the first minute of a short meeting
#: instead of waiting until it ends. Each waits at most
#: PLAYBOOK_EARLY_RUN_INTERVAL_SECONDS after the run before it, or Seconds
#: between runs when that is shorter, so an early run that found nothing to
#: write (greetings, say) does not hold the next one off for the whole
#: interval; each counts against Runs per meeting at most. See
#: docs/meeting-whiteboards.md.
PLAYBOOK_EARLY_RUNS = 3
PLAYBOOK_EARLY_RUN_SEGMENTS = 5
PLAYBOOK_EARLY_RUN_INTERVAL_SECONDS = 45


def segments_needed(
    meeting: Mapping[str, Any], settings: rules.Settings, state: Mapping[str, Any], trigger: str
) -> int:
    """How many new transcript segments this run needs before it calls the model."""
    if trigger in EAGER_TRIGGERS or trigger == PAUSE_TRIGGER:
        return 1
    playbook = meeting.get("Playbook")
    runs = int(state.get("RunCount") or 0)
    if isinstance(playbook, Mapping) and playbook.get("SkillId") and runs < PLAYBOOK_EARLY_RUNS:
        return min(settings.min_new_segments, PLAYBOOK_EARLY_RUN_SEGMENTS)
    return settings.min_new_segments


def is_early_playbook_run(meeting: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
    """Whether this is one of the first runs of a meeting that runs a playbook."""
    playbook = meeting.get("Playbook")
    runs = int(live_pass.seconds(state.get("RunCount")))
    return (
        isinstance(playbook, Mapping)
        and bool(playbook.get("SkillId"))
        and runs < PLAYBOOK_EARLY_RUNS
    )


def interval_needed(
    meeting: Mapping[str, Any], settings: rules.Settings, state: Mapping[str, Any], trigger: str
) -> float:
    """Seconds this run waits after the meeting's last run."""
    if trigger == "request":
        return REQUEST_GAP_SECONDS
    if is_early_playbook_run(meeting, state):
        return min(settings.interval_seconds, PLAYBOOK_EARLY_RUN_INTERVAL_SECONDS)
    return settings.interval_seconds


def rereads_whole_transcript(meeting: Mapping[str, Any], trigger: str) -> bool:
    """Whether this run reads the meeting's whole transcript rather than what is new:
    Update now once the meeting has ended."""
    return trigger == "request" and meeting.get("Status") == "ENDED"


def too_few_reason(found: int, trigger: str, whole: bool) -> str:
    """Why a run with too few segments made no model call, as Update now shows it."""
    if whole:
        return "The meeting has no transcript to update the whiteboards from."
    if trigger == "request":
        return "Nothing new has been said since the whiteboards were last updated."
    return f"{found} new transcript segments"


def why_not(
    meeting: Optional[Mapping[str, Any]], settings: rules.Settings, trigger: str
) -> Optional[str]:
    """Why a run does not happen now, or None when it may."""
    if not settings.assistant_available:
        return "the assistant's whiteboard updates are turned off for this deployment"
    if meeting is None:
        return "no such meeting"
    if meeting.get("TranscriptDeletedAt"):
        return "the meeting's transcript is deleted"
    if meeting.get("WhiteboardsEnabled") is not True:
        return "the assistant's whiteboard updates are off for this meeting"
    if trigger in LIVE_TRIGGERS and meeting.get("Status") == "ENDED":
        return "the meeting has ended"
    return None


def model_for(settings: rules.Settings) -> str:
    if settings.model_id:
        return resolve_model_id(settings.model_id, region=BEDROCK_REGION)
    return resolve_model_id(
        read_setting(LANGUAGE_MODELS.name, "meetingAssistModelId", default=FALLBACK_MODEL_ID),
        region=BEDROCK_REGION,
    )


def call_model(
    call_id: str, model_id: str, system: list, messages: list, max_tokens: int = RUN_MAX_TOKENS
) -> Optional[Dict[str, Any]]:
    """One model call, metered against the meeting; the tool's input, or None."""
    caching = read_setting(MEETING_ASSIST.name, "promptCachingEnabled", default=True)
    sections = prompt_cache_sections(model_id) if caching else frozenset()
    point = {"cachePoint": {"type": "default"}}
    tools: List[Dict[str, Any]] = [updater.TOOL] + (
        [point] if PROMPT_CACHE_TOOLS in sections else []
    )
    if PROMPT_CACHE_SYSTEM in sections:
        system = system + [point]
    if PROMPT_CACHE_MESSAGES in sections and len(messages[0]["content"]) > 1:
        content = messages[0]["content"]
        messages = [{"role": "user", "content": [content[0], point, *content[1:]]}]
    request: Dict[str, Any] = {
        "modelId": model_id,
        "system": system,
        "messages": messages,
        # "auto" rather than naming the tool: the Claude 5 models refuse a forced
        # tool choice; an answer given as JSON text is read the same way.
        "toolConfig": {"tools": tools, "toolChoice": {"auto": {}}},
        "inferenceConfig": build_inference_config(model_id, max_tokens),
    }
    extra = additional_request_fields(model_id, "low")
    if extra:
        request["additionalModelRequestFields"] = extra
    response = bedrock().converse(**request)
    usage = response.get("usage") or {}
    METERING.record(
        call_id,
        METERING_CONTEXT,
        bedrock_service(model_id),
        bedrock_usage(usage),
        region=BEDROCK_REGION if BEDROCK_REGION != os.environ.get("AWS_REGION") else None,
    )
    # Sizes only, never content: the transcript and the whiteboards are meeting content.
    LOGGER.info(
        "Whiteboards model call for %s: input=%s output=%s cacheRead=%s stop=%s",
        call_id,
        usage.get("inputTokens"),
        usage.get("outputTokens"),
        usage.get("cacheReadInputTokens"),
        response.get("stopReason"),
    )
    return updater.tool_input(response)


def _segment_rows(call_id: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    start = None
    for _page in range(MAX_TRANSCRIPT_PAGES):
        kwargs: Dict[str, Any] = {
            "TableName": EVENT_SOURCING_TABLE,
            "KeyConditionExpression": "PK = :pk",
            "ExpressionAttributeValues": {":pk": {"S": f"trs#{call_id}"}},
        }
        if start:
            kwargs["ExclusiveStartKey"] = start
        response = DYNAMODB.query(**kwargs)
        items.extend(_rows(response.get("Items")))
        start = response.get("LastEvaluatedKey")
        if not start:
            break
    return items


def _frame_rows(call_id: str) -> List[Dict[str, Any]]:
    response = DYNAMODB.query(
        TableName=EVENT_SOURCING_TABLE,
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": {"S": f"kf#{call_id}"}},
        ProjectionExpression="SK, #t, SlideText, Title, ContentKind, DuplicateOf",
        ExpressionAttributeNames={"#t": "Timestamp"},
    )
    return _rows(response.get("Items"))


def write_plan(call_id: str, board: Mapping[str, Any], panels: List[Dict[str, Any]]) -> bool:
    """One whiteboard's change through AppSync, as the assistant.

    A conflict (a user changed the whiteboard meanwhile) or a refusal (a user
    took a panel meanwhile) is met once by reading the whiteboard again and
    applying the run's content to the panels still the assistant's.
    """
    for attempt in range(2):
        try:
            appsync_graphql(
                UPDATE_MUTATION,
                {
                    "input": {
                        "CallId": call_id,
                        "WhiteboardId": board["WhiteboardId"],
                        "BaseVersion": board["Version"],
                        "Panels": panels,
                        "Source": rules.SOURCE_ASSISTANT,
                        "UpdatedBy": rules.ASSISTANT_LABEL,
                    }
                },
            )
            return True
        except NotificationError as error:
            if attempt or error.error_type not in ("WhiteboardConflict", "WhiteboardUserPanel"):
                LOGGER.info(
                    "Whiteboard %s of %s not updated: %s",
                    board["WhiteboardId"],
                    call_id,
                    error.error_type,
                )
                return False
            fresh = read_board(call_id, board["WhiteboardId"])
            if fresh is None or fresh.get("AssistantUpdates") is False:
                return False
            again = reapply(fresh, board, panels)
            if again is None:
                return False
            panels = again
            board = fresh
    return False


def reapply(
    fresh: Mapping[str, Any], seen: Mapping[str, Any], wanted: List[Dict[str, Any]]
) -> Optional[List[Dict[str, Any]]]:
    """The run's content applied to the whiteboard as it is now: only to panels that
    are still the assistant's, with any panels the run added appended."""
    editable = set(rules.assistant_panels(fresh))
    wanted_by_id = {p.get("PanelId"): p for p in wanted if p.get("PanelId")}
    seen_ids = {p["PanelId"] for p in seen.get("Panels") or []}
    added = [p for p in wanted if not p.get("PanelId") or p.get("PanelId") not in seen_ids]
    panels = []
    changed = False
    for panel in fresh.get("Panels") or []:
        entry = {k: panel[k] for k in ("PanelId", "Title", "Kind", "Content") if k in panel}
        replacement = wanted_by_id.get(panel["PanelId"])
        if (
            replacement
            and panel["PanelId"] in editable
            and replacement.get("Content") != panel.get("Content")
            # An ID added to the panel meanwhile is kept, as plan_panels keeps one.
            and not rules.stable_ids_lost(
                fresh.get("Template"),
                panel["PanelId"],
                panel.get("Content"),
                replacement.get("Content"),
            )
        ):
            entry["Content"] = replacement.get("Content")
            changed = True
        panels.append(entry)
    for panel in added:
        if len(panels) < rules.MAX_PANELS:
            panels.append({k: panel[k] for k in ("Title", "Kind", "Content") if k in panel})
            changed = True
    return panels if changed else None


#: How long a playbook being applied at a meeting's start holds back the default
#: whiteboard (apply_at_start in playbooks.py clears it as soon as it is done).
PLAYBOOK_PENDING_SECONDS = 120


def note_playbook_pending(call_id: str, meeting: Mapping[str, Any]) -> None:
    """Mark on the run's state row that a playbook is about to be applied. Never raises."""
    values: Dict[str, Any] = {":until": {"N": str(int(time.time()) + PLAYBOOK_PENDING_SECONDS)}}
    expression = "SET PlaybookPendingUntil = :until"
    expires = expiry(meeting)
    if expires:
        values[":ttl"] = {"N": str(int(expires))}
        expression += ", ExpiresAfter = if_not_exists(ExpiresAfter, :ttl)"
    try:
        DYNAMODB.update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_key(call_id, STATE_SORT_KEY),
            UpdateExpression=expression,
            ExpressionAttributeValues=values,
        )
    except ClientError as error:
        LOGGER.warning("Could not mark a playbook pending on %s: %s", call_id, error)


def clear_playbook_pending(call_id: str) -> None:
    """Remove the marker note_playbook_pending set. Never raises."""
    try:
        DYNAMODB.update_item(
            TableName=EVENT_SOURCING_TABLE,
            Key=_key(call_id, STATE_SORT_KEY),
            UpdateExpression="REMOVE PlaybookPendingUntil",
            ConditionExpression="attribute_exists(PK)",
        )
    except ClientError as error:
        if not _conflict(error):
            LOGGER.warning("Could not clear the pending playbook on %s: %s", call_id, error)


def playbook_holds_default(
    meeting: Mapping[str, Any], state: Mapping[str, Any], now: float
) -> Optional[str]:
    """Why the default whiteboard is not made now ("applied", "pending"), or None.

    A meeting whose playbook makes whiteboards gets those instead; and while a
    playbook is being applied at the meeting's start, the run waits for it.
    """
    playbook = meeting.get("Playbook")
    if isinstance(playbook, Mapping) and playbook.get("SkillId") and playbook.get("Whiteboards"):
        return "applied"
    pending = state.get("PlaybookPendingUntil")
    if isinstance(pending, (int, float)) and not isinstance(pending, bool) and pending > now:
        return "pending"
    return None


def ensure_default_board(call_id: str, boards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A meeting the assistant updates and that has no whiteboard gets the default one."""
    if boards:
        return boards
    try:
        data = appsync_graphql(
            CREATE_MUTATION,
            {
                "input": {
                    "CallId": call_id,
                    "Template": rules.DEFAULT_TEMPLATE,
                    "Source": rules.SOURCE_ASSISTANT,
                    "UpdatedBy": rules.ASSISTANT_LABEL,
                }
            },
        )
    except NotificationError as error:
        LOGGER.info("No default whiteboard for %s: %s", call_id, error.error_type)
        return read_boards(call_id)
    created = data.get("createMeetingWhiteboard")
    return [created] if created else read_boards(call_id)


#: The run at a meeting's end that found another run holding the meeting is
#: tried again by a one-time schedule (the live passes' follow-up group and role,
#: as the call event processor's follow-ups), at most this many times.
FINAL_RETRIES = 2
FOLLOW_UP_SCHEDULE_GROUP = os.environ.get("FOLLOW_UP_SCHEDULE_GROUP", "")
FOLLOW_UP_SCHEDULER_ROLE_ARN = os.environ.get("FOLLOW_UP_SCHEDULER_ROLE_ARN", "")
#: Seconds after the other run's lease ends that the retry runs.
FINAL_RETRY_SLACK_SECONDS = 5
#: The least delay of a retry, for a lease that was given back just now.
FINAL_RETRY_MIN_DELAY_SECONDS = 15
_SCHEDULER: List[Any] = []


def scheduler_client() -> Any:
    if not _SCHEDULER:
        _SCHEDULER.append(boto3.client("scheduler", config=CLIENT_CONFIG))
    return _SCHEDULER[0]


def unqualified_arn(arn: Any) -> str:
    """The function's ARN without a version or alias, which the follow-up role may invoke."""
    return ":".join(str(arn or "").split(":")[:7])


def final_retry_schedule(
    function_arn: str, call_id: str, at: float, attempt: int
) -> Dict[str, Any]:
    """The one-time schedule that tries the run at a meeting's end again at ``at``.

    Named for the meeting and the attempt, so a second request for the same try
    is a ConflictException. It deletes itself once it has run, and the
    Scheduler does not retry it.
    """
    when = datetime.fromtimestamp(int(at) + 1, tz=timezone.utc)
    meeting = hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:20]
    return {
        "Name": f"wf-{meeting}-r{attempt}",
        "GroupName": FOLLOW_UP_SCHEDULE_GROUP,
        "ScheduleExpression": f"at({when:%Y-%m-%dT%H:%M:%S})",
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "ActionAfterCompletion": "DELETE",
        "Target": {
            "Arn": function_arn,
            "RoleArn": FOLLOW_UP_SCHEDULER_ROLE_ARN,
            "Input": json.dumps({"CallId": call_id, "Trigger": "final", "Retry": attempt}),
            "RetryPolicy": {"MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 300},
        },
    }


def final_run_refused(
    call_id: str, settings: rules.Settings, function_arn: str, retry: int, now: float
) -> Dict[str, Any]:
    """The run at a meeting's end could not take the meeting: try it again once
    the run that holds it is done, unless the meeting has used its runs.

    The run at the end ignores the interval, so its claim is refused only while
    another run holds the lease or once the meeting has used Runs per meeting at
    most. The retry is scheduled just after that lease ends; a run that ends
    sooner gives it back sooner, and the retry finds it free.
    """
    state = LIVE.read(call_id)
    if int(live_pass.seconds(state.get("RunCount"))) >= settings.max_runs_per_meeting:
        return {"ran": False, "reason": "the meeting has used its runs"}
    held_until = live_pass.seconds(state.get("LeaseUntil"))
    at = max(now + FINAL_RETRY_MIN_DELAY_SECONDS, held_until + FINAL_RETRY_SLACK_SECONDS)
    scheduled = False
    if retry < FINAL_RETRIES and function_arn and FOLLOW_UP_SCHEDULE_GROUP:
        try:
            scheduler_client().create_schedule(
                **final_retry_schedule(function_arn, call_id, at, retry + 1)
            )
            scheduled = True
        except ClientError as error:
            scheduled = error.response.get("Error", {}).get("Code") == "ConflictException"
            if not scheduled:
                LOGGER.warning("The end-of-meeting run of %s not rescheduled: %s", call_id, error)
    if not scheduled:
        LOGGER.warning(
            "The whiteboards' run at the end of %s did not happen: another run held the meeting",
            call_id,
        )
        return {"ran": False, "reason": "another run held the meeting at its end"}
    return {
        "ran": False,
        "reason": "another run holds the meeting; the run at its end is tried again after it",
        # This invocation's time; one already scheduled (a ConflictException) keeps its own.
        "retryAt": int(at) + 1,
    }


def run(
    call_id: str, trigger: str = "auto", function_arn: str = "", retry: int = 0
) -> Dict[str, Any]:
    """One run of the assistant over a meeting's whiteboards.

    ``function_arn`` is this function's, which a retry of the run at the
    meeting's end invokes; ``retry`` counts those retries.
    """
    settings = load_settings()
    meeting = read_meeting(call_id, full=True)
    reason = why_not(meeting, settings, trigger)
    if reason or meeting is None:
        return {"ran": False, "reason": reason}
    now = time.time()
    # Only a playbook meeting's early runs wait less, so only they read the state first.
    # The read is outside the claim, so a run finishing in between can leave the
    # count one short; Runs per meeting at most still bounds the runs.
    before = LIVE.read(call_id) if meeting.get("Playbook") else {}
    state = LIVE.claim(
        call_id,
        now=now,
        interval_seconds=interval_needed(meeting, settings, before, trigger),
        max_runs=settings.max_runs_per_meeting,
        expires=expiry(meeting),
        # The run at the meeting's end waits for nothing but the lease.
        ignore_interval=trigger == "final",
    )
    if state is None and trigger == "final":
        return final_run_refused(call_id, settings, function_arn, retry, now)
    if state is None:
        return {
            "ran": False,
            "reason": "another run holds the meeting, ran recently, or used its runs",
        }
    lease = state["LeaseUntil"]
    # What the run has settled before it failed, kept on the state row as a run
    # that finishes keeps it: that the meeting's default whiteboard was decided.
    settled: Dict[str, Any] = {}
    try:
        return _update(call_id, meeting, settings, state, now, trigger, settled)
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception("Whiteboards run failed for %s; the next one waits an interval", call_id)
        LIVE.release(call_id, lease, ran=True, now=now, **settled)
        return {"ran": False, "reason": "the run failed"}


def _json_list(value: Any) -> List[str]:
    """A JSON list of strings stored on the state row; [] when it is not one."""
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _update(  # pylint: disable=too-many-arguments,too-many-locals
    call_id: str,
    meeting: Mapping[str, Any],
    settings: rules.Settings,
    state: Mapping[str, Any],
    now: float,
    trigger: str,
    settled: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The run under its lease. ``settled`` is filled with what the state row is
    to keep should the run fail after it (``DefaultMade``)."""
    settled = {} if settled is None else settled
    lease = state["LeaseUntil"]
    rows = _segment_rows(call_id)
    segments = updater.final_segments(
        rows, meeting.get("SpeakerIdentities"), meeting.get("CustomerPhoneNumber")
    )
    last_marker = state.get("LastSegmentEndTime")
    shown = _json_list(state.get("ShownSegmentIds"))
    # Update now on a meeting that has ended reads its whole transcript (the
    # most recent part when long, as any run's): the run at its end has read
    # everything already, and a whiteboard added, given new instructions or
    # made by a playbook since then is filled from the whole meeting.
    whole = rereads_whole_transcript(meeting, trigger)
    fresh = list(segments) if whole else live_pass.new_segments(segments, last_marker, shown)
    needed = segments_needed(meeting, settings, state, trigger)
    if len(fresh) < needed:
        LIVE.release(call_id, lease, ran=False, now=now, unread=len(fresh))
        return {"ran": False, "reason": too_few_reason(len(fresh), trigger, whole)}
    boards = read_boards(call_id)
    # The default whiteboard once per meeting: a meeting whose people have
    # deleted every whiteboard does not get it back at the next run. Not for a
    # meeting whose playbook makes whiteboards, and not while one is being
    # applied: that run gives its claim back uncounted, and a later run, once
    # the playbook is applied (or could not be), decides.
    if not state.get("DefaultMade") and not boards:
        held = playbook_holds_default(meeting, state, now)
        if held == "pending":
            LIVE.release(call_id, lease, ran=False, now=now)
            return {"ran": False, "reason": "a playbook is being applied"}
        if held is None:
            boards = ensure_default_board(call_id, boards)
    # Decided from here on, as every release below records: a run that fails
    # after making the default does not leave it to be made again.
    settled["DefaultMade"] = 1
    # A whiteboard whose panels are all a user's is still a target: the
    # assistant may add a panel to it.
    targets = [b for b in boards if b.get("AssistantUpdates") is not False]
    if not targets:
        LIVE.release(call_id, lease, ran=False, now=now, DefaultMade=1)
        return {"ran": False, "reason": "no whiteboard the assistant updates"}
    last_screen = state.get("LastScreenTime")
    # The whole meeting's screen text too, for a run over the whole transcript;
    # its marker never moves back.
    screen, screen_marker = updater.screen_block(
        _frame_rows(call_id), None if whole else last_screen
    )
    if whole and last_screen is not None:
        screen_marker = max(screen_marker, live_pass.seconds(last_screen))
    system, messages = updater.build_request(
        prompt=settings.prompt,
        meeting=meeting,
        boards=targets,
        notes=str(state.get("Notes") or ""),
        transcript=updater.transcript_block(fresh),
        screen=screen,
        elapsed_seconds=max(s.end for s in segments),
        whole_meeting=whole,
    )
    answer = call_model(
        call_id, model_for(settings), system, messages, run_max_tokens(len(targets))
    )
    plan = updater.parse_answer(answer, targets)
    marker = {
        "LastSegmentEndTime": live_pass.next_marker(fresh, last_marker),
        "ShownSegmentIds": json.dumps(
            live_pass.shown_after_run(segments, last_marker, shown, fresh)
        ),
        "LastScreenTime": screen_marker,
    }
    if plan is None:
        LOGGER.warning("Whiteboards answer for %s was malformed; dropped", call_id)
        LIVE.release(call_id, lease, ran=True, now=now, DefaultMade=1, **marker)
        return {"ran": True, "reason": "malformed answer", "updated": 0}
    by_id = {b["WhiteboardId"]: b for b in targets}
    updated = sum(
        1 for wid, panels in plan.panels.items() if write_plan(call_id, by_id[wid], panels)
    )
    LIVE.release(
        call_id,
        lease,
        ran=True,
        now=now,
        Notes=plan.notes or str(state.get("Notes") or ""),
        DefaultMade=1,
        **marker,
    )
    LOGGER.info(
        "Whiteboards run for %s (%s): segments=%d whiteboards=%d updated=%d dropped=%d",
        call_id,
        trigger,
        len(fresh),
        len(targets),
        updated,
        plan.dropped,
    )
    return {"ran": True, "updated": updated, "dropped": plan.dropped}


# ── entry point ──────────────────────────────────────────────────────────────


def handler(event: Dict[str, Any], _context: Any) -> Any:
    """AppSync (meetingWhiteboards.request.vtl), an asynchronous run ({CallId, Trigger},
    and Retry for a retry of the run at a meeting's end),
    or a playbook to apply to a new meeting ({PlaybookApply}; see playbooks.py)."""
    info = event.get("info")
    if not isinstance(info, Mapping) and isinstance(event.get("PlaybookApply"), Mapping):
        import playbooks  # pylint: disable=import-outside-toplevel

        return playbooks.apply_at_start(event)
    if not isinstance(info, Mapping):
        call_id = event.get("CallId")
        trigger = (
            str(event.get("Trigger"))
            if event.get("Trigger") in ("auto", "final", PAUSE_TRIGGER)
            else "auto"
        )
        if not isinstance(call_id, str) or not call_id:
            return {"ran": False, "reason": "no CallId"}
        retry = event.get("Retry") if trigger == "final" else 0
        result = run(
            call_id,
            trigger,
            function_arn=unqualified_arn(getattr(_context, "invoked_function_arn", "")),
            retry=max(0, retry) if isinstance(retry, int) and not isinstance(retry, bool) else 0,
        )
        LOGGER.info("Whiteboards run for %s: %s", call_id, result.get("reason") or "done")
        return result
    field = str(info.get("fieldName") or "")
    arguments = event.get("arguments") or {}
    caller = caller_of(event)
    if not caller["is_backend"] and not caller["username"]:
        raise refuse("Unauthorized", "Unauthorized")
    if field in QUERIES:
        return QUERIES[field](caller, arguments)
    if field in MUTATIONS:
        return MUTATIONS[field](caller, arguments.get("input") or {})
    if field == "requestWhiteboardUpdate":
        return request_update(caller, arguments)
    import playbooks  # pylint: disable=import-outside-toplevel

    if field in playbooks.QUERIES or field in playbooks.MUTATIONS:
        if playbooks.is_participant(event):
            raise refuse("Unauthorized", "Unauthorized: playbooks are not offered to Participants")
        if field in playbooks.QUERIES:
            return playbooks.QUERIES[field](caller, arguments)
        return playbooks.MUTATIONS[field](caller, arguments.get("input") or {})
    raise refuse("BadRequest", f"unsupported field {field}")
