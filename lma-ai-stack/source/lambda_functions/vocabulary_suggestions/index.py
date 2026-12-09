# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Custom vocabulary suggestions: proposing terms after a meeting, and an Admin's decisions.

Reachable three ways:

* **At the end of a meeting**, invoked asynchronously by the call event processor
  (``Trigger: meeting-end``) while Amazon Transcribe › Suggest custom vocabulary
  terms is on. The setting is checked again here. One model call over the
  transcript (the Meeting assistant model of the Amazon Bedrock Models section),
  metered against the meeting as VocabularySuggestions; pure.py decides what is
  kept, and each kept suggestion is stored as pending.
* **On demand by an operator**, ``{"CallId": ..., "Trigger": "on-demand"}`` sent
  with ``aws lambda invoke``: the same pass whatever the setting says. Only a
  principal that may invoke this function can ask for it; no AppSync operation
  does.
* **Through AppSync**, for Admins only (checked here as well as at the field):
  ``listVocabularySuggestions``, ``acceptVocabularySuggestions`` and
  ``rejectVocabularySuggestions``. Accepting adds each phrase to the Amazon
  Transcribe custom vocabulary that Amazon Transcribe › Custom vocabulary names
  in the profile in force, and to no other: a request cannot name a
  vocabulary, so an Admin reaches only the vocabulary LMA is configured to
  use. It reads the vocabulary's current file, adding the rows, checking the result against
  vocabulary_file's rules and asking Amazon Transcribe to update the vocabulary
  from a copy in the configuration bucket. Rejecting remembers each heard ->
  term pair, as a digest, so it is not suggested again.

Where things are kept, in the meetings table:

``PK = vsg#pending``, ``SK = <language>#<term key>``
    One pending suggestion per term and language: the term, its phrase and
    DisplayAs, the reason, up to :data:`MAX_HEARD` ways it was heard, up to
    :data:`MAX_MEETINGS` meetings it came from and how many times it was
    suggested. Expires :data:`PENDING_DAYS` days after it was last suggested,
    and never after the meeting it was last suggested from.
``PK = vsg#rejected``, ``SK = <language>#<pair digest>``
    A rejected pair: the digest and when. No meeting text and no person; the audit
    entry of the reject names who.
``PK = vsg#lock``, ``SK = <vocabulary>``
    Held while an accept updates that vocabulary, so two accepts never write
    it from the same file; it lapses after :data:`UPDATE_LOCK_SECONDS`.

No log line names a term, a phrase or anything heard: they are meeting content.
"""

from __future__ import annotations

import logging
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

import boto3

# pylint: disable=import-error
import lma_admin_audit  # configuration layer
import pure
import vocabulary_file
from bedrock_compat import build_inference_config, extract_text
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from lma_config import (  # configuration layer
    IDENTIFY_MODES,
    LANGUAGE_MODELS,
    TRANSCRIPTION,
    read_setting,
    resolve_model_id,
)
from lma_metering import MeteringWriter, bedrock_service, bedrock_usage  # configuration layer

# pylint: enable=import-error

# Standard logging rather than Powertools, as in the agenda deriver: the layer
# that carries Powertools is built for arm64 only.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

#: The model when the configuration cannot be read; the same value as the
#: Meeting assistant setting's shipped default in setting_defaults.json.
FALLBACK_MODEL_ID = "global.anthropic.claude-haiku-5-5"

#: The metering context a pass is billed under.
METERING_CONTEXT = "VocabularySuggestions"

EVENT_SOURCING_TABLE = os.environ["EVENT_SOURCING_TABLE"]
VOCABULARY_FILES_BUCKET = os.environ.get("VOCABULARY_FILES_BUCKET", "")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION_OVERRIDE") or os.environ["AWS_REGION"]
MEETING_RECORD_EXPIRATION_DAYS = float(os.environ.get("MEETING_RECORD_EXPIRATION_IN_DAYS") or 90)

#: The S3 key prefix of the vocabulary files sent to Amazon Transcribe. One file
#: per vocabulary, replaced on each update; the bucket keeps earlier versions for
#: a while as non-current versions.
VOCABULARY_FILES_PREFIX = "vocabulary-files/"

PENDING_PK = "vsg#pending"
REJECTED_PK = "vsg#rejected"
#: One item per vocabulary while an accept is updating it.
LOCK_PK = "vsg#lock"
#: How long a lock is honoured if the accept holding it never releases it:
#: longer than this function's timeout.
UPDATE_LOCK_SECONDS = 180

#: How long a pending suggestion is kept after it was last suggested.
PENDING_DAYS = 30
#: The most pending suggestions kept per language; past it, a pass only adds to
#: the ones already pending.
MAX_PENDING = 200
#: Bounds on one pending suggestion.
MAX_HEARD = 5
MAX_MEETINGS = 10
#: The most suggestions one accept or reject may name.
MAX_DECISIONS = 25

#: Output budget of the pass: eight short JSON objects need far less.
SUGGESTIONS_MAX_TOKENS = 2048

#: Same page cap and reasoning as the agenda deriver.
MAX_TRANSCRIPT_PAGES = 100

ADMIN_GROUP = "Admin"
TRIGGER_MEETING_END = "meeting-end"
TRIGGER_ON_DEMAND = "on-demand"

_VOCABULARY_NAME = re.compile(r"^[0-9A-Za-z._-]{1,200}$")
_SUGGESTION_ID = re.compile(r"^[A-Za-z]{2,3}-[A-Za-z]{2,4}#[0-9a-f]{32}$")
_LANGUAGE_CODE = re.compile(r"^[A-Za-z]{2,3}-[A-Za-z]{2,4}$")

DESERIALIZER = TypeDeserializer()
SERIALIZER = TypeSerializer()

dynamodb = boto3.client("dynamodb")
transcribe = boto3.client(
    "transcribe", config=Config(retries={"max_attempts": 3, "mode": "adaptive"})
)
s3 = boto3.client("s3")
METERING = MeteringWriter(source="vocabulary-suggestions", client=dynamodb)
bedrock = boto3.client(
    service_name="bedrock-runtime",
    region_name=BEDROCK_REGION,
    config=Config(retries={"max_attempts": 50, "mode": "adaptive"}),
)


class Refused(Exception):
    """The caller may not do this."""


class BadRequest(Exception):
    """The request cannot be carried out as asked; the message says why."""


# ── settings ──────────────────────────────────────────────────────────────────


def suggestions_enabled() -> bool:
    """Amazon Transcribe › Suggest custom vocabulary terms after each meeting."""
    try:
        return bool(read_setting(TRANSCRIPTION.name, "vocabularySuggestions", default=False))
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the vocabulary suggestions setting; treating it as off")
        return False


def configured_vocabulary() -> str:
    """Amazon Transcribe › Custom vocabulary, or ""."""
    try:
        return str(read_setting(TRANSCRIPTION.name, "customVocabularyName", default="") or "")
    except Exception:  # pylint: disable=broad-except
        LOGGER.warning("Could not read the custom vocabulary setting")
        return ""


def configured_language() -> str:
    """Amazon Transcribe › Language: a language code or an identification mode."""
    try:
        return str(read_setting(TRANSCRIPTION.name, "languageCode", default="en-US") or "")
    except Exception:  # pylint: disable=broad-except
        return "en-US"


def meeting_language(meeting: Mapping[str, Any], language_setting: str) -> Optional[str]:
    """The language a meeting's suggestions are for.

    The configured language, unless the deployment identifies the language; then
    the first language identified in the meeting, or None when none was.
    """
    if language_setting and language_setting not in IDENTIFY_MODES:
        return language_setting
    detected = meeting.get("DetectedLanguages") or []
    for code in detected if isinstance(detected, (list, tuple)) else []:
        if isinstance(code, str) and _LANGUAGE_CODE.match(code):
            return code
    return None


# ── the meetings table ────────────────────────────────────────────────────────


def _plain(item: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: DESERIALIZER.deserialize(value) for key, value in item.items()}


def _typed(item: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: SERIALIZER.serialize(value) for key, value in item.items() if value is not None}


def read_meeting(call_id: str) -> Optional[Dict[str, Any]]:
    item = dynamodb.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
    ).get("Item")
    return _plain(item) if item else None


def read_segments(call_id: str) -> List[Dict[str, Any]]:
    """Every transcript segment of a meeting, across all result pages."""
    items: List[Dict[str, Any]] = []
    start_key = None
    for _page in range(MAX_TRANSCRIPT_PAGES):
        kwargs: Dict[str, Any] = {
            "TableName": EVENT_SOURCING_TABLE,
            "KeyConditionExpression": "PK = :pk",
            "ExpressionAttributeValues": {":pk": {"S": f"trs#{call_id}"}},
        }
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        response = dynamodb.query(**kwargs)
        items.extend(_plain(item) for item in response.get("Items", []))
        next_key = response.get("LastEvaluatedKey")
        if not next_key or next_key == start_key:
            break
        start_key = next_key
    return items


def _query_partition(pk: str, prefix: str = "") -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    kwargs: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": {"S": pk}},
    }
    if prefix:
        kwargs["KeyConditionExpression"] += " AND begins_with(SK, :prefix)"
        kwargs["ExpressionAttributeValues"][":prefix"] = {"S": prefix}
    for _page in range(MAX_TRANSCRIPT_PAGES):
        response = dynamodb.query(**kwargs)
        items.extend(_plain(item) for item in response.get("Items", []))
        next_key = response.get("LastEvaluatedKey")
        if not next_key:
            break
        kwargs["ExclusiveStartKey"] = next_key
    return items


def _live(item: Mapping[str, Any], now: float) -> bool:
    """Not past its expiry: DynamoDB removes expired items only eventually."""
    expires = item.get("ExpiresAfter")
    return expires is None or float(expires) > now


def pending_suggestions(language_code: str = "") -> List[Dict[str, Any]]:
    now = time.time()
    prefix = f"{language_code}#" if language_code else ""
    return [item for item in _query_partition(PENDING_PK, prefix) if _live(item, now)]


def rejected_pairs(language_code: str) -> set:
    return {
        str(item.get("PairKey") or "")
        for item in _query_partition(REJECTED_PK, f"{language_code}#")
    }


def is_rejected(language_code: str, heard: str, term: str) -> bool:
    """Whether an Admin has rejected this pair, read now rather than from a snapshot."""
    pair = pure.pair_key(language_code, heard, term)
    item = dynamodb.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": REJECTED_PK}, "SK": {"S": f"{language_code}#{pair}"}},
        ConsistentRead=True,
    ).get("Item")
    return item is not None


def read_pending(suggestion_id: str) -> Optional[Dict[str, Any]]:
    item = dynamodb.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": PENDING_PK}, "SK": {"S": suggestion_id}},
        ConsistentRead=True,
    ).get("Item")
    if not item:
        return None
    plain = _plain(item)
    return plain if _live(plain, time.time()) else None


def delete_pending(suggestion_id: str) -> None:
    dynamodb.delete_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": PENDING_PK}, "SK": {"S": suggestion_id}},
    )


def delete_pending_as_read(row: Mapping[str, Any]) -> bool:
    """Delete a pending row only if it is still the one read; False if a pass changed it since."""
    kwargs: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "Key": {"PK": {"S": PENDING_PK}, "SK": {"S": str(row["SK"])}},
    }
    if row.get("Revision") is not None:
        kwargs["ConditionExpression"] = "Revision = :revision"
        kwargs["ExpressionAttributeValues"] = {":revision": {"N": str(int(row["Revision"]))}}
    else:
        kwargs["ConditionExpression"] = "attribute_not_exists(Revision)"
    try:
        dynamodb.delete_item(**kwargs)
        return True
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{moment.microsecond // 1000:03d}Z"
    )


def _expiry(meeting: Mapping[str, Any], now: float) -> int:
    expiry = now + PENDING_DAYS * 86400
    try:
        meeting_expiry = float(meeting.get("ExpiresAfter") or 0)
    except (TypeError, ValueError):
        meeting_expiry = 0
    if meeting_expiry > now:
        expiry = min(expiry, meeting_expiry)
    return int(expiry)


#: How many times one suggestion is read and written again when another pass
#: changed the same pending row between the read and the write.
STORE_ATTEMPTS = 4


class _RowChanged(Exception):
    """The pending row changed between this pass's read and its write."""


def _merged_item(  # pylint: disable=too-many-arguments
    suggestion: pure.Suggestion,
    suggestion_id: str,
    language_code: str,
    call_id: str,
    meeting: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
    now: float,
) -> Dict[str, Any]:
    """The pending row with this suggestion merged in."""
    stamp = _iso(datetime.fromtimestamp(now, timezone.utc))
    heard = list(existing.get("HeardAs") or []) if existing else []
    if suggestion.heard not in heard:
        heard.append(suggestion.heard)
    meetings = list(existing.get("Meetings") or []) if existing else []
    new_meeting = call_id not in meetings
    if new_meeting:
        meetings.append(call_id)
    times = int(existing.get("SuggestedCount") or 1) if existing else 0
    return {
        "PK": PENDING_PK,
        "SK": suggestion_id,
        "SuggestionId": suggestion_id,
        "LanguageCode": language_code,
        "Term": existing.get("Term") if existing else suggestion.term,
        "Phrase": existing.get("Phrase") if existing else suggestion.phrase,
        "DisplayAs": (existing.get("DisplayAs") if existing else suggestion.display_as) or None,
        "Reason": (existing.get("Reason") if existing else suggestion.reason) or None,
        "HeardAs": heard[-MAX_HEARD:],
        "Meetings": meetings[-MAX_MEETINGS:],
        "SuggestedCount": times + 1 if new_meeting else max(times, 1),
        "FirstSuggestedAt": existing.get("FirstSuggestedAt") if existing else stamp,
        "LastSuggestedAt": stamp,
        "ExpiresAfter": _expiry(meeting, now),
        # Bumped on every write, so a write can require the row it read.
        "Revision": int(existing.get("Revision") or 0) + 1 if existing else 1,
    }


def write_pending(item: Mapping[str, Any], existing: Optional[Mapping[str, Any]]) -> None:
    """Write a pending row only if it is still the one ``existing`` was read from.

    Raises _RowChanged when another pass (or an Admin's decision) wrote or
    removed the row since, so the caller reads it again rather than overwriting
    the other writer's additions.
    """
    kwargs: Dict[str, Any] = {"TableName": EVENT_SOURCING_TABLE, "Item": _typed(item)}
    if existing is None:
        # A row past its expiry is read as absent and may be replaced: the same
        # test as _live, against the same moment to the fraction of a second.
        kwargs["ConditionExpression"] = "attribute_not_exists(PK) OR ExpiresAfter <= :now"
        kwargs["ExpressionAttributeValues"] = {":now": {"N": repr(time.time())}}
    elif existing.get("Revision") is not None:
        kwargs["ConditionExpression"] = "Revision = :revision"
        kwargs["ExpressionAttributeValues"] = {":revision": {"N": str(int(existing["Revision"]))}}
    else:
        # A row written before rows carried a revision.
        kwargs["ConditionExpression"] = "attribute_exists(PK) AND attribute_not_exists(Revision)"
    try:
        dynamodb.put_item(**kwargs)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise _RowChanged() from error
        raise


def store_suggestions(  # pylint: disable=too-many-arguments
    suggestions: List[pure.Suggestion],
    language_code: str,
    call_id: str,
    meeting: Mapping[str, Any],
    pending: List[Dict[str, Any]],
    now: Optional[float] = None,
) -> Tuple[int, int]:
    """Add the kept suggestions to the pending ones; (added, merged).

    A term already pending gains the new way it was heard and the meeting, and
    counts one more meeting only if this meeting is new to it, so a pass run
    again over the same meeting does not raise the count; a new term is added
    while the language has fewer than MAX_PENDING. Each suggestion is read again
    just before it is written, and dropped if its pair was rejected meanwhile,
    so a decision an Admin made while the model call ran is not undone. The
    write is conditional on the row being the one just read: when two passes
    finish at once for the same term, the second reads the first's row again
    and adds to it, so both meetings' additions are kept.
    """
    now = time.time() if now is None else now
    added = merged = 0
    count = len(pending)
    for suggestion in suggestions:
        suggestion_id = f"{language_code}#{pure.term_key(suggestion.term)}"
        for _attempt in range(STORE_ATTEMPTS):
            if is_rejected(language_code, suggestion.heard, suggestion.term):
                break
            existing = read_pending(suggestion_id)
            if existing is None and count >= MAX_PENDING:
                break
            item = _merged_item(
                suggestion, suggestion_id, language_code, call_id, meeting, existing, now
            )
            try:
                write_pending(item, existing)
            except _RowChanged:
                continue
            if existing is None:
                added += 1
                count += 1
            else:
                merged += 1
            break
        else:
            LOGGER.warning(
                "Pending suggestion %s kept changing; this meeting's addition was not stored",
                suggestion_id,
            )
    return added, merged


# ── Amazon Transcribe ─────────────────────────────────────────────────────────


def describe_vocabulary(name: str) -> Dict[str, Any]:
    """GetVocabulary's answer. Raises BadRequest for a vocabulary that does not exist."""
    try:
        return transcribe.get_vocabulary(VocabularyName=name)
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code in ("NotFoundException", "BadRequestException"):
            raise BadRequest(
                f"the custom vocabulary {name} does not exist in this account and Region"
            ) from error
        raise


def download_vocabulary(info: Mapping[str, Any]) -> List[vocabulary_file.Entry]:
    """The rows of a vocabulary, read from the address GetVocabulary gives."""
    uri = str(info.get("DownloadUri") or "")
    if not uri:
        return []
    if not uri.startswith("https://"):
        raise BadRequest("Amazon Transcribe returned a vocabulary address that is not HTTPS")
    with urllib.request.urlopen(uri, timeout=10) as response:  # nosec B310 - https only, above
        text = response.read(vocabulary_file.MAX_VOCABULARY_BYTES * 2 + 1).decode("utf-8-sig")
    return vocabulary_file.parse(text)


def _summary(info: Mapping[str, Any]) -> Dict[str, Any]:
    modified = info.get("LastModifiedTime")
    return {
        "Name": info.get("VocabularyName"),
        "LanguageCode": info.get("LanguageCode"),
        "State": info.get("VocabularyState"),
        "FailureReason": info.get("FailureReason"),
        "LastModifiedTime": _iso(modified) if isinstance(modified, datetime) else None,
    }


def known_terms_of(name: str, language_code: str) -> set:
    """What the configured vocabulary already holds, for a pass in ``language_code``.

    Empty when there is no vocabulary, it is for another language, or it cannot
    be read: the pass still runs, and an accept checks the vocabulary again.
    """
    if not name:
        return set()
    try:
        info = describe_vocabulary(name)
        if info.get("LanguageCode") != language_code:
            return set()
        return vocabulary_file.known_terms(download_vocabulary(info))
    except (BadRequest, ClientError, BotoCoreError, OSError, ValueError):
        LOGGER.warning("Could not read the configured custom vocabulary; not deduplicating")
        return set()


# ── the pass ──────────────────────────────────────────────────────────────────


def call_bedrock(prompt: str, call_id: str) -> str:
    """One model call, metered against the meeting."""
    model_id = resolve_model_id(
        read_setting(LANGUAGE_MODELS.name, "meetingAssistModelId", default=FALLBACK_MODEL_ID),
        region=BEDROCK_REGION,
    )
    response = bedrock.converse(
        modelId=model_id,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig=build_inference_config(model_id, SUGGESTIONS_MAX_TOKENS),
    )
    METERING.record(
        call_id,
        METERING_CONTEXT,
        bedrock_service(model_id),
        bedrock_usage(response.get("usage")),
        region=BEDROCK_REGION if BEDROCK_REGION != os.environ.get("AWS_REGION") else None,
    )
    return extract_text(response)


def suggest(call_id: str, trigger: str) -> Dict[str, Any]:
    """One pass over a finished meeting. Returns what happened, without content."""
    if trigger != TRIGGER_ON_DEMAND and not suggestions_enabled():
        return {"ok": True, "reason": "vocabulary suggestions are off", "stored": 0}
    meeting = read_meeting(call_id)
    if meeting is None:
        return {"ok": False, "reason": "no such meeting", "stored": 0}
    language_code = meeting_language(meeting, configured_language())
    if not language_code:
        return {"ok": True, "reason": "the meeting's language is not known", "stored": 0}

    transcript = pure.transcript_text(read_segments(call_id))
    words = pure.word_count(transcript)
    if words < pure.MIN_WORDS:
        return {"ok": True, "reason": f"too short to read ({words} words)", "stored": 0}

    known = known_terms_of(configured_vocabulary(), language_code)
    pending = pending_suggestions(language_code)
    rejected = rejected_pairs(language_code)

    raw = call_bedrock(pure.build_prompt(transcript, language_code), call_id)
    proposals = pure.parse_response(raw)
    kept = pure.select(proposals, transcript, language_code, known, rejected)
    added, merged = store_suggestions(kept, language_code, call_id, meeting, pending)
    # Counts only: the terms and what was heard are meeting content.
    LOGGER.info(
        "Vocabulary pass for %s (%s, %s): %d words, %d proposed, %d kept, %d added, %d merged",
        call_id,
        trigger,
        language_code,
        words,
        len(proposals),
        len(kept),
        added,
        merged,
    )
    return {"ok": True, "reason": f"{added} new and {merged} repeated", "stored": added + merged}


# ── the Admin's operations ────────────────────────────────────────────────────


def is_admin(identity: Mapping[str, Any]) -> bool:
    groups = identity.get("groups") or (identity.get("claims") or {}).get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    return ADMIN_GROUP in groups


def _suggestion_view(item: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "SuggestionId": item.get("SuggestionId") or item.get("SK"),
        "LanguageCode": item.get("LanguageCode"),
        "Term": item.get("Term"),
        "Phrase": item.get("Phrase"),
        "DisplayAs": item.get("DisplayAs") or None,
        "HeardAs": list(item.get("HeardAs") or []),
        "Reason": item.get("Reason") or None,
        "SuggestedCount": int(item.get("SuggestedCount") or 1),
        "Meetings": list(item.get("Meetings") or []),
        "FirstSuggestedAt": item.get("FirstSuggestedAt"),
        "LastSuggestedAt": item.get("LastSuggestedAt"),
    }


def list_suggestions() -> Dict[str, Any]:
    name = configured_vocabulary()
    answer: Dict[str, Any] = {
        "Enabled": suggestions_enabled(),
        "LanguageCode": configured_language(),
        "ConfiguredVocabulary": name or None,
        "Vocabulary": None,
        "Problem": None,
    }
    if name:
        try:
            answer["Vocabulary"] = _summary(describe_vocabulary(name))
        except BadRequest as error:
            answer["Problem"] = str(error)
    else:
        answer["Problem"] = (
            "No custom vocabulary is configured. Create one in Amazon Transcribe for the "
            "meeting language, then name it in Amazon Transcribe › Custom vocabulary."
        )
    suggestions = [_suggestion_view(item) for item in pending_suggestions()]
    suggestions.sort(
        key=lambda item: (-(item["SuggestedCount"] or 0), str(item["LastSuggestedAt"] or "")),
    )
    answer["Suggestions"] = suggestions
    return answer


def _ids(values: Any) -> List[str]:
    if not isinstance(values, list) or not values:
        raise BadRequest("name at least one suggestion")
    if len(values) > MAX_DECISIONS:
        raise BadRequest(f"name at most {MAX_DECISIONS} suggestions at a time")
    ids = []
    for value in values:
        if not isinstance(value, str) or not _SUGGESTION_ID.match(value):
            raise BadRequest("a suggestion id is not one this function issues")
        if value not in ids:
            ids.append(value)
    return ids


def _outcome(suggestion_id: str, applied: bool, message: str) -> Dict[str, Any]:
    return {"SuggestionId": suggestion_id, "Applied": applied, "Message": message}


def _write_vocabulary_file(name: str, text: str) -> str:
    if not VOCABULARY_FILES_BUCKET:
        raise BadRequest("this deployment has no bucket for vocabulary files")
    key = f"{VOCABULARY_FILES_PREFIX}{name}.txt"
    s3.put_object(
        Bucket=VOCABULARY_FILES_BUCKET,
        Key=key,
        Body=text.encode("utf-8"),
        ContentType="text/plain; charset=utf-8",
    )
    return f"s3://{VOCABULARY_FILES_BUCKET}/{key}"


def accept(event: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    """Add the named suggestions' phrases to the configured custom vocabulary in one update.

    The vocabulary is always the one the configuration names, read here; the
    request cannot name another.
    """
    items = arguments.get("Items")
    ids = _ids([item.get("SuggestionId") for item in items] if isinstance(items, list) else None)
    edits = {item.get("SuggestionId"): item for item in items}
    name = configured_vocabulary().strip()
    if not name:
        raise BadRequest(
            "no custom vocabulary is configured: create one in Amazon Transcribe for the "
            "suggestions' language and name it in Amazon Transcribe › Custom vocabulary"
        )
    if not _VOCABULARY_NAME.match(name):
        raise BadRequest(
            "the configured custom vocabulary is not an Amazon Transcribe vocabulary name"
        )
    # One accept at a time per vocabulary: two that read the same file would
    # each write it back without the other's rows.
    if not take_update_lock(name):
        raise BadRequest(f"another accept into {name} is in progress; try again in a minute")
    try:
        return _accept_into(event, name, ids, edits)
    finally:
        release_update_lock(name)


def take_update_lock(name: str, now: Optional[float] = None) -> bool:
    """Claim the right to update ``name``; False while another accept holds it.

    A conditional write under vsg#lock, which lapses on its own after
    UPDATE_LOCK_SECONDS so a function that died holding it does not block the
    next accept for long.
    """
    now = time.time() if now is None else now
    try:
        dynamodb.put_item(
            TableName=EVENT_SOURCING_TABLE,
            Item=_typed(
                {"PK": LOCK_PK, "SK": name, "ExpiresAfter": int(now + UPDATE_LOCK_SECONDS)}
            ),
            ConditionExpression="attribute_not_exists(PK) OR ExpiresAfter < :now",
            ExpressionAttributeValues={":now": {"N": str(int(now))}},
        )
        return True
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def release_update_lock(name: str) -> None:
    try:
        dynamodb.delete_item(
            TableName=EVENT_SOURCING_TABLE, Key={"PK": {"S": LOCK_PK}, "SK": {"S": name}}
        )
    except (ClientError, BotoCoreError):
        LOGGER.warning("Could not release the vocabulary update lock; it lapses on its own")


def _accept_into(  # pylint: disable=too-many-locals
    event: Mapping[str, Any], name: str, ids: List[str], edits: Mapping[str, Any]
) -> Dict[str, Any]:
    """The accept itself, holding the update lock for ``name``."""
    info = describe_vocabulary(name)
    state = info.get("VocabularyState")
    if state == "PENDING":
        raise BadRequest(
            f"the custom vocabulary {name} is being updated; try again when it is READY"
        )
    vocabulary_language = str(info.get("LanguageCode") or "")
    # The update replaces the whole vocabulary, so its current rows must be read;
    # a vocabulary whose file cannot be read (one that FAILED may have none) is
    # left exactly as it is.
    if not info.get("DownloadUri"):
        raise BadRequest(
            f"could not read the current rows of {name} (state {state}); nothing was changed. "
            "Fix or recreate the vocabulary in Amazon Transcribe, then accept again"
        )
    entries = download_vocabulary(info)
    known = vocabulary_file.known_terms(entries)

    outcomes: List[Dict[str, Any]] = []
    added: List[vocabulary_file.Entry] = []
    # Suggestions this request settles: added, or found to be there already.
    resolved: List[str] = []
    failed = 0
    for suggestion_id in ids:
        row = read_pending(suggestion_id)
        if row is None:
            failed += 1
            outcomes.append(_outcome(suggestion_id, False, "no longer pending"))
            continue
        if row.get("LanguageCode") != vocabulary_language:
            failed += 1
            outcomes.append(
                _outcome(
                    suggestion_id,
                    False,
                    f"suggested for {row.get('LanguageCode')}, but {name} is for "
                    f"{vocabulary_language}",
                )
            )
            continue
        edit = edits.get(suggestion_id) or {}
        phrase = str(edit.get("Phrase") or row.get("Phrase") or "").strip()
        display = edit.get("DisplayAs")
        if display is None:
            display = row.get("DisplayAs") or ""
        display = str(display).strip()
        problem = vocabulary_file.phrase_problem(phrase) or vocabulary_file.display_problem(display)
        if problem:
            failed += 1
            outcomes.append(_outcome(suggestion_id, False, problem))
            continue
        if display == vocabulary_file.spoken_display(phrase):
            display = ""
        keys = {
            vocabulary_file.normalize(vocabulary_file.spoken_display(phrase)),
            vocabulary_file.normalize(display),
        } - {""}
        if keys & known:
            resolved.append(suggestion_id)
            outcomes.append(_outcome(suggestion_id, False, f"already in {name}"))
            continue
        known |= keys
        added.append(vocabulary_file.Entry(phrase=phrase, display_as=display))
        resolved.append(suggestion_id)
        outcomes.append(_outcome(suggestion_id, True, f"added to {name}"))

    new_state = state
    if added:
        text = vocabulary_file.serialize(entries + added)
        problem = vocabulary_file.size_problem(text)
        if problem:
            raise BadRequest(problem)
        uri = _write_vocabulary_file(name, text)
        try:
            response = transcribe.update_vocabulary(
                VocabularyName=name, LanguageCode=vocabulary_language, VocabularyFileUri=uri
            )
        except ClientError as error:
            message = error.response.get("Error", {}).get("Message") or "the update was refused"
            raise BadRequest(f"Amazon Transcribe did not update {name}: {message}") from error
        new_state = response.get("VocabularyState") or "PENDING"
    for suggestion_id in resolved:
        delete_pending(suggestion_id)

    lma_admin_audit.record(
        "vocabulary.accept_suggestions",
        name,
        lma_admin_audit.actor_of(event),
        details={"Added": len(added), "Named": len(ids), "LanguageCode": vocabulary_language},
        table=EVENT_SOURCING_TABLE,
        expiration_days=MEETING_RECORD_EXPIRATION_DAYS,
    )
    noun = "phrase" if len(added) == 1 else "phrases"
    message = (
        f"Added {len(added)} {noun} to {name}. Amazon Transcribe is updating it, which takes "
        "a few minutes; a meeting that starts before it is READY again may not be able to use it."
        if added
        else f"Nothing was added to {name}."
    )
    return {
        "Success": failed == 0,
        "Message": message,
        "VocabularyName": name,
        "VocabularyState": new_state,
        "Outcomes": outcomes,
    }


def _reject_one(suggestion_id: str, stamp: str) -> Dict[str, Any]:
    for _attempt in range(STORE_ATTEMPTS):
        row = read_pending(suggestion_id)
        if row is None:
            return _outcome(suggestion_id, False, "no longer pending")
        language_code = str(row.get("LanguageCode") or "")
        for heard in row.get("HeardAs") or []:
            pair = pure.pair_key(language_code, heard, str(row.get("Term") or ""))
            dynamodb.put_item(
                TableName=EVENT_SOURCING_TABLE,
                Item=_typed(
                    {
                        "PK": REJECTED_PK,
                        "SK": f"{language_code}#{pair}",
                        # No actor: the audit entry below names who rejected,
                        # and expires; this row is kept, so it holds no person.
                        "PairKey": pair,
                        "RejectedAt": stamp,
                    }
                ),
            )
        if delete_pending_as_read(row):
            return _outcome(suggestion_id, True, "rejected")
    # The pairs read so far are already remembered as rejected, so later passes
    # skip them; the row stays pending until the Admin rejects it again.
    return _outcome(suggestion_id, False, "a meeting added to this suggestion meanwhile; try again")


def reject(event: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict[str, Any]:
    """Forget the named suggestions and remember each heard -> term pair as rejected.

    The pending row is deleted only if it is still the one whose pairs were
    remembered: when a pass adds a way it was heard meanwhile, the row is read
    again, so that pair is remembered too.
    """
    ids = _ids(arguments.get("SuggestionIds"))
    actor = lma_admin_audit.actor_of(event)
    stamp = _iso(datetime.now(timezone.utc))
    outcomes = []
    for suggestion_id in ids:
        outcomes.append(_reject_one(suggestion_id, stamp))
    lma_admin_audit.record(
        "vocabulary.reject_suggestions",
        "vocabulary-suggestions",
        actor,
        details={"Rejected": sum(1 for o in outcomes if o["Applied"])},
        table=EVENT_SOURCING_TABLE,
        expiration_days=MEETING_RECORD_EXPIRATION_DAYS,
    )
    rejected = sum(1 for o in outcomes if o["Applied"])
    return {
        "Success": True,
        "Message": f"Rejected {rejected} {'suggestion' if rejected == 1 else 'suggestions'}.",
        "VocabularyName": None,
        "VocabularyState": None,
        "Outcomes": outcomes,
    }


OPERATIONS = {
    "listVocabularySuggestions": lambda event, _arguments: list_suggestions(),
    "acceptVocabularySuggestions": accept,
    "rejectVocabularySuggestions": reject,
}


def handle_appsync(event: Mapping[str, Any]) -> Dict[str, Any]:
    field = (event.get("info") or {}).get("fieldName")
    operation = OPERATIONS.get(field)
    if operation is None:
        raise BadRequest(f"unknown operation {field}")
    if not is_admin(event.get("identity") or {}):
        raise Refused("only an Admin may review custom vocabulary suggestions")
    arguments = (event.get("arguments") or {}).get("input") or event.get("arguments") or {}
    try:
        return operation(event, arguments)
    except (Refused, BadRequest):
        raise
    except (ClientError, BotoCoreError, OSError) as error:
        # AWS internals stay in the log; the page gets a sentence.
        LOGGER.exception("%s failed", field)
        raise BadRequest(
            "could not reach Amazon Transcribe or the meetings table just now"
        ) from error


def handler(event, context):  # pylint: disable=unused-argument
    """Entry point for the AppSync operations and the backend invoke."""
    if event.get("info"):
        return handle_appsync(event)
    call_id = event.get("CallId")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("no CallId in event")
    trigger = event.get("Trigger") or TRIGGER_MEETING_END
    try:
        result = suggest(call_id, trigger)
    except Exception:  # noqa: BLE001 - an enhancement; nothing waits on it
        LOGGER.exception("Vocabulary pass failed for %s", call_id)
        return {"Success": False, "Message": "could not suggest vocabulary terms just now"}
    return {"Success": result["ok"], "Message": result["reason"], "Stored": result["stored"]}
