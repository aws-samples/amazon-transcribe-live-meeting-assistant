#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""AppSync resolver for a meeting's consent record.

One function for the query and every mutation, because each of them reads the
meeting row, applies the same access rule and writes one attribute of it,
``Consent``. What the record means is decided in ``lma_consent`` (the
configuration layer), so this function and the capture clients decide alike. See docs/meeting-consent.md.

Who may do what:

=============================== ==================================================
``getMeetingConsent``           The ``getCall`` rule: an Admin, the meeting's owner,
                                somebody it is shared with, or a backend role.
``getMeetingConsentDefaults``   Any signed-in user, or a backend role. Only the
                                deployment's mode and rule, whether a meeting may
                                choose a less strict one, which the Create Virtual
                                Participant form reads to show which choices
                                apply, and the retention sentences
                                (``RetentionText``) a capture client fills a
                                notice's ``{retention}`` with.
``startMeetingConsent``         The owner, an Admin or a backend role.
``recordMeetingConsentNotice``  A backend role only: the Virtual Participant, once
                                it has posted the notice in the meeting, and the
                                transcriber, for the streaming client whose capture
                                session is starting. Recorded at the time of the
                                request.
``setMeetingConsentParticipants`` The owner, an Admin or a backend role.
``recordMeetingConsentEvent``   A backend role, for a reply read from the chat or
                                the speech. A signed-in user with access to the
                                meeting may record an objection; only the owner or
                                an Admin may record consent on a participant's
                                behalf. A signed-in user's entry is recorded as
                                source ``ui`` under their own username.
``attestMeetingConsent``        The meeting's owner, or a backend role relaying
                                the owner's attestation, recorded as the owner's.
``addMeetingConsentEvidence``   A backend role, for an image it stored under the
                                meeting's own evidence folder.
``verifyMeetingConsentEvidence`` The owner, an Admin or a backend role. Runs the evidence verifier
                                Lambda on one image and stores its result.
=============================== ==================================================

Consent given in advance (lma_consent.advance) reaches a meeting here. When a
backend role -- the Virtual Participant -- lists who is present, each attendee
with no reply on the record whose display name matches one person on the
meeting's participant list -- the name the list gives them, or a name their LMA
account goes by that an Admin set or confirmed (lma_consent.account_names) -- is
looked up among that person's consents given in advance, and one that covers the
meeting is recorded as their consent, source ``pre_meeting``, with the match's
basis (``display_name``) and which of their names matched. When such a consent
is withdrawn, the advance consent resolver invokes this function directly
(``advanceConsentWithdrawn``), and a meeting in progress that counted it records
an objection from that attendee.

Every write is a read of the meeting row followed by an update conditional on
the version of the consent record that was read, retried a few times, so two
replies arriving together are both kept.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config as BotoCoreConfig
from botocore.exceptions import BotoCoreError, ClientError

# pylint: disable=import-error
from lma_config import (  # configuration layer
    MEETING_CONSENT,
    RETENTION,
    VIRTUAL_PARTICIPANT,
    ConfigurationError,
    ConfigurationStore,
    ConfigurationTableNotConfigured,
    offered_settings,
)
from lma_consent import account_names, advance  # configuration layer
from lma_consent import retention as retention_rules  # configuration layer
from lma_consent import rules as consent  # configuration layer

# pylint: enable=import-error

# Stdlib logging rather than Powertools: this function carries only the
# configuration layer, which has no third-party dependencies.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

CLIENT_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 3})
REGION = os.environ.get("AWS_REGION", "us-east-1")
EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
# Read for the meeting a Virtual Participant created, before its id is used to
# count a consent given in advance through its link.
VIRTUAL_PARTICIPANT_TABLE = os.environ.get("VIRTUAL_PARTICIPANT_TABLE", "")
RECORDINGS_BUCKET = os.environ.get("RECORDINGS_BUCKET", "")
EVIDENCE_PREFIX = os.environ.get("CONSENT_EVIDENCE_PREFIX", "lma-consent-evidence/")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
LINK_SECONDS = int(os.environ.get("LINK_SECONDS", "3600"))
VERIFIER_FUNCTION = os.environ.get("VERIFIER_FUNCTION_NAME", "")
#: The user pool, read for the account that holds each listed address and the
#: names it goes by. Unset: only the participant list's names are matched.
USER_POOL_ID = os.environ.get("USER_POOL_ID", "")

#: Who a backend role's writes are attributed to when it names nobody.
BACKEND_ATTRIBUTION = "LMA"
#: Attempts at the read-and-conditional-write before a conflict is reported.
WRITE_ATTEMPTS = 5
EVIDENCE_KINDS = ("screenshot", "invitation")
MAX_KEY_LENGTH = 256
MAX_EVENT_ID_LENGTH = 64
#: The names the capture client that took an image is shown under, kept on it.
MAX_OWN_NAMES = 3
# A typed reply's message evidence (ChatMessage), as the Virtual Participant sends it.
MESSAGE_SNIPPET_SOURCES = ("page", "sdk", "none")
MAX_MESSAGE_ID_LENGTH = 200
MAX_PLATFORM_TIME_LENGTH = 64
MAX_SNIPPET_LENGTH = 1500
MAX_HASHED_LENGTH = 16000
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
#: How far after an image's capture time a reply still counts as on the record
#: when it was taken: the client's clock and the backend's differ a little.
CAPTURE_SLACK_SECONDS = 5

DYNAMODB = boto3.client("dynamodb", config=CLIENT_CONFIG)
# The verifier makes two model calls in a row (its timeout is 80 seconds); wait
# for it a little longer than that, so a slow check still stores its result.
LAMBDA = boto3.client(
    "lambda",
    config=BotoCoreConfig(read_timeout=85, retries={"mode": "standard", "max_attempts": 1}),
)
COGNITO = boto3.client("cognito-idp", config=CLIENT_CONFIG)
SERIALIZER = TypeSerializer()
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


# Virtual-hosted links, except for a bucket whose name has dots: that name does
# not match S3's TLS certificate as a host name, so its links are path-style.
S3 = _s3_client("path" if "." in RECORDINGS_BUCKET else "virtual")

_STORE: Optional[ConfigurationStore] = None


class ForbiddenError(Exception):
    """The caller may not do this to the meeting."""


class BadRequestError(Exception):
    """An argument that cannot be used."""


class ConflictError(Exception):
    """The record kept changing under the write; the caller may retry."""


class ConfigurationUnavailableError(Exception):
    """The deployment's consent settings could not be read."""


class VerificationFailedError(Exception):
    """The evidence could not be checked; the message says why."""


def now_iso() -> str:
    """The current time as an AWSDateTime, in UTC with milliseconds."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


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


def evidence_folder(call_id: str) -> str:
    return f"{EVIDENCE_PREFIX}{posixify_filename(call_id)}/"


# ── settings ────────────────────────────────────────────────────────────────


def consent_settings() -> Dict[str, Any]:
    """The deployment's consent settings, read now (the section's tier is immediate).

    Raises ConfigurationUnavailableError rather than falling back to "off": a
    deployment that requires consent must not start meetings without it because
    its settings could not be read.
    """
    global _STORE  # pylint: disable=global-statement
    try:
        if _STORE is None:
            _STORE = ConfigurationStore()
        values = _STORE.get_section(MEETING_CONSENT.name).values
    except ConfigurationTableNotConfigured:
        # A function deployed without the table name: the shipped defaults, in
        # which consent is off. Every deployed copy is given the table.
        LOGGER.warning("CONFIGURATION_TABLE_NAME is unset; using the shipped consent defaults")
        values = {}
    except (ClientError, BotoCoreError, ConfigurationError) as error:
        LOGGER.exception("could not read the meeting consent settings")
        raise ConfigurationUnavailableError(
            "the meeting consent settings could not be read; try again"
        ) from error
    # A verifier model taken off the list since it was saved is the default's.
    return consent.effective_settings(offered_settings(MEETING_CONSENT.name, values))


def chat_attachments_captured() -> bool:
    """Virtual Participant › Capture chat attachments: whether shared files are kept at all.

    Not known (the section cannot be read) reads as off, so the consent texts
    never promise files that may not be captured.
    """
    try:
        store = _STORE if _STORE is not None else ConfigurationStore()
        values = store.get_section(VIRTUAL_PARTICIPANT.name).values
    except (ConfigurationTableNotConfigured, ClientError, BotoCoreError, ConfigurationError):
        return False
    return values.get("captureChatAttachments") is True


def retention_text() -> str:
    """The sentences a consent text's ``{retention}`` is filled with (lma_consent.retention).

    From the Retention section and the stack's retention periods. Empty when the
    section cannot be read: the placeholder is then removed rather than a
    meeting's consent refused over it.
    """
    global _STORE  # pylint: disable=global-statement
    try:
        if _STORE is None:
            _STORE = ConfigurationStore()
        values = _STORE.get_section(RETENTION.name).values
    except ConfigurationTableNotConfigured:
        values = {}
    except (ClientError, BotoCoreError, ConfigurationError):
        LOGGER.warning("could not read the retention settings; {retention} is left empty")
        return ""
    return retention_rules.retention_text_from(values, shared_files=chat_attachments_captured())


def with_video_sentence(notice: str, settings: Mapping[str, Any], includes_video: bool) -> str:
    """The notice, ending with the Meeting Consent video sentence when the meeting's video is recorded.

    The sentence is part of the notice text the record keeps, so the record
    says that the participants were told the video is recorded.
    """
    if not includes_video:
        return notice
    # A blank value is the shipped sentence, as every client reads it.
    sentence = (
        str(settings.get("videoNoticeText") or "").strip()
        or consent.DEFAULT_SETTINGS["videoNoticeText"]
    )
    # The notice is shortened, not the sentence, so a long notice still ends
    # with the whole sentence the record has to keep.
    room = max(consent.MAX_NOTICE_LENGTH - len(sentence) - 1, 0)
    return f"{(consent.clip(notice, room) or '').rstrip()} {sentence}".strip()


def settings_out(settings: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``MeetingConsentSettings`` GraphQL shape."""
    return {
        "RetentionText": retention_text(),
        "Mode": settings["mode"],
        "Rule": settings["consentRule"],
        "NotifyNoticeText": settings["notifyNoticeText"],
        "OptInNoticeText": settings["optInNoticeText"],
        "VideoNoticeText": settings["videoNoticeText"],
        "ConsentPhrases": list(settings["consentPhrases"]),
        "ObjectionPhrases": list(settings["objectionPhrases"]),
        "AllowPerMeetingOverride": bool(settings["allowPerMeetingOverride"]),
        "KeepEvidenceScreenshots": bool(settings["keepEvidenceScreenshots"]),
        "VerifierModelId": settings["verifierModelId"],
    }


def defaults_out(settings: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``MeetingConsentDefaults`` GraphQL shape: no notice texts or phrases.

    With the retention sentences, which say nothing of any one meeting, for a
    capture client that fills a notice's ``{retention}`` itself.
    """
    return {
        "RetentionText": retention_text(),
        "Mode": settings["mode"],
        "Rule": settings["consentRule"],
        "AllowPerMeetingOverride": bool(settings["allowPerMeetingOverride"]),
    }


# ── the caller and the meeting ──────────────────────────────────────────────


def caller_of(event: Mapping[str, Any]) -> Dict[str, Any]:
    """Who is asking, from the AppSync ``identity`` block only.

    The rule ``getCall``'s resolver applies, as video_keyframes_resolver reads
    it: a request signed with IAM by one of LMA's own roles carries an
    assumed-role ``userArn`` and no user-pool claims, and is the backend.
    """
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or identity.get("groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    user_arn = str(identity.get("userArn") or "")
    is_backend = not claims and ":assumed-role/" in user_arn
    return {
        # An IAM identity's username is its role id and session name: not a
        # person, so never matched against the meeting's Owner or SharedWith and
        # never written as who recorded something.
        "username": "" if is_backend else str(identity.get("username") or ""),
        "subject": claims.get("sub") or identity.get("sub") or "",
        "is_admin": ADMIN_GROUP in groups,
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


def _plain(value: Any) -> Any:
    """A deserialised DynamoDB value with numbers and sets in JSON form."""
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
    """A plain value ready for TypeSerializer: floats as Decimal, None kept."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_dynamo(v) for v in value]
    if isinstance(value, dict):
        return {k: _dynamo(v) for k, v in value.items()}
    return value


def _meeting_key(call_id: str) -> Dict[str, Any]:
    return {"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}}


def read_meeting(call_id: str) -> Optional[Dict[str, Any]]:
    """The meeting row's owner, sharing, consent, TranscriptDeletedAt, participant
    list, labels and status, read consistently."""
    item = DYNAMODB.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key=_meeting_key(call_id),
        ConsistentRead=True,
        ProjectionExpression=(
            "CallId, #o, SharedWith, #c, TranscriptDeletedAt, Participants, Labels, #s"
        ),
        ExpressionAttributeNames={"#o": "Owner", "#c": "Consent", "#s": "Status"},
    ).get("Item")
    if not item:
        return None
    return {key: _plain(DESERIALIZER.deserialize(value)) for key, value in item.items()}


def access_of(caller: Mapping[str, Any], meeting: Mapping[str, Any]) -> Dict[str, bool]:
    """What the caller is to this meeting."""
    username = caller["username"]
    is_owner = bool(username) and meeting.get("Owner") == username
    is_shared = bool(username) and username in shared_with_entries(meeting.get("SharedWith"))
    return {
        "admin": bool(caller["is_admin"]),
        "backend": bool(caller["is_backend"]),
        "owner": is_owner,
        "shared": is_shared,
    }


def refuse(caller: Mapping[str, Any], call_id: str, action: str) -> ForbiddenError:
    LOGGER.info("refused %s on %s to %s", action, call_id, caller["subject"] or "(none)")
    return ForbiddenError("Unauthorized: you may not do this to this meeting's consent")


def load(caller: Mapping[str, Any], call_id: str) -> tuple:
    """The meeting and the caller's access to it, refusing a caller with none.

    A meeting that does not exist gets the same answer as one the caller may
    not see, as in getCall; a backend role is told that it does not exist.
    """
    meeting = read_meeting(call_id)
    if meeting is None:
        if caller["is_backend"]:
            raise BadRequestError(f"no meeting {call_id}")
        raise refuse(caller, call_id, "read")
    access = access_of(caller, meeting)
    if not any(access.values()):
        raise refuse(caller, call_id, "read")
    return meeting, access


def actor(caller: Mapping[str, Any]) -> str:
    return caller["username"] or BACKEND_ATTRIBUTION


# ── output ──────────────────────────────────────────────────────────────────


def sign(key: Any, call_id: str) -> Optional[str]:
    """A link to an evidence image, only for one in the meeting's own folder."""
    if not isinstance(key, str) or not RECORDINGS_BUCKET:
        return None
    if not key_in_folder(key, evidence_folder(call_id)):
        return None
    return S3.generate_presigned_url(
        "get_object",
        Params={"Bucket": RECORDINGS_BUCKET, "Key": key},
        ExpiresIn=LINK_SECONDS,
    )


def consent_out(record: Optional[Mapping[str, Any]], call_id: str, signed: bool) -> Any:
    """The ``MeetingConsent`` GraphQL shape, with evidence links when ``signed``."""
    if not record:
        return None
    shaped = copy.deepcopy(dict(record))
    for item in shaped.get("Evidence") or []:
        kept = signed and not item.get("ImageDeletedAt")
        item["SignedUrl"] = sign(item.get("S3Key"), call_id) if kept else None
    return shaped


def update_out(item: Mapping[str, Any], call_id: str) -> Dict[str, Any]:
    """The ``MeetingConsentUpdate`` a mutation answers with.

    SharedWith is passed through as stored: dDbPutCondition.response.vtl, this
    resolver's response template, rewrites it as "[a, b]" for the
    subscription filter.
    """
    return {
        "CallId": call_id,
        "Owner": item.get("Owner"),
        "SharedWith": item.get("SharedWith"),
        "Consent": consent_out(item.get("Consent"), call_id, signed=False),
    }


# ── writing ─────────────────────────────────────────────────────────────────


def write_consent(
    caller: Mapping[str, Any],
    call_id: str,
    change: Callable[[Optional[Dict[str, Any]], Dict[str, Any], Dict[str, bool], str], Dict],
) -> Dict[str, Any]:
    """Read the meeting, apply ``change`` to its consent record, write it back.

    ``change(record, meeting, access, now)`` returns the new record (or raises).
    The write is conditional on the record's version as read, and the read,
    access check and change are repeated on a conflict, so concurrent writers
    never overwrite each other's entries.
    """
    for _attempt in range(WRITE_ATTEMPTS):
        meeting, access = load(caller, call_id)
        current = meeting.get("Consent") or None
        now = now_iso()
        updated = change(copy.deepcopy(current) if current else None, meeting, access, now)
        consent.apply_evaluation(updated, now)
        version = int((current or {}).get("Version") or 0)
        updated["Version"] = version + 1
        updated["UpdatedAt"] = now
        try:
            consent.fit_to_budget(updated)
        except consent.RecordFull as error:
            raise BadRequestError(str(error)) from error
        names = {"#c": "Consent"}
        values = {":c": SERIALIZER.serialize(_dynamo(updated))}
        if current:
            condition = "attribute_exists(PK) AND #c.#v = :v"
            names["#v"] = "Version"
            values[":v"] = {"N": str(version)}
        else:
            condition = "attribute_exists(PK) AND attribute_not_exists(#c)"
        try:
            DYNAMODB.update_item(
                TableName=EVENT_SOURCING_TABLE,
                Key=_meeting_key(call_id),
                UpdateExpression="SET #c = :c",
                ConditionExpression=condition,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                LOGGER.info("consent of %s changed while writing; reading it again", call_id)
                continue
            raise
        LOGGER.info(
            "consent of %s: version %d, status %s, capture allowed %s",
            call_id,
            updated["Version"],
            updated["Status"],
            updated["CaptureAllowed"],
        )
        # Owner and SharedWith as read: the write was conditional on the version
        # read with them, so they are the row's as of this write.
        return update_out({**meeting, "Consent": updated}, call_id)
    raise ConflictError("the meeting's consent kept changing; try again")


def require_started(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not record:
        raise BadRequestError("consent has not been started for this meeting")
    return record


def required_text(value: Any, name: str, limit: int) -> str:
    text = consent.clip(value, limit)
    if not text:
        raise BadRequestError(f"{name} is required")
    return text


def one_of(value: Any, allowed: tuple, name: str, default: Optional[str] = None) -> str:
    if value is None and default is not None:
        return default
    if value not in allowed:
        raise BadRequestError(f"{name} must be one of {', '.join(allowed)}")
    return value


# ── the operations ──────────────────────────────────────────────────────────


def get_meeting_consent(caller: Mapping[str, Any], arguments: Mapping[str, Any]) -> Dict:
    call_id = str(arguments["CallId"])
    meeting, _access = load(caller, call_id)
    record = meeting.get("Consent") or None
    try:
        settings: Optional[Dict[str, Any]] = consent_settings()
    except ConfigurationUnavailableError:
        # A started record decides its own gate; only a meeting without one
        # needs the deployment's mode to be judged.
        if not record:
            raise
        settings = None
    return {
        "CallId": call_id,
        "Consent": consent_out(record, call_id, signed=True),
        "CaptureAllowed": consent.capture_allowed(
            record, settings["mode"] if settings else consent.MODE_OFF
        ),
        "Settings": settings_out(settings) if settings else None,
    }


def requested_choice(
    data: Mapping[str, Any], current: Optional[Mapping[str, Any]], settings: Mapping[str, Any]
) -> tuple:
    """The mode and rule a start asks for.

    An omitted Mode or Rule means the meeting's own, once its consent has been
    started, and the deployment's before that. So a capture client that
    restarts and names nothing keeps the choice the meeting started with, even
    when the deployment's settings have changed since.
    """
    started = current if current and current.get("Mode") in consent.MODES else None
    mode = one_of(
        data.get("Mode"),
        consent.MODES,
        "Mode",
        default=started["Mode"] if started else settings["mode"],
    )
    if mode != consent.MODE_OPT_IN:
        return mode, None
    if started and started["Mode"] == mode and started.get("Rule") in consent.RULES:
        default_rule = started["Rule"]
    else:
        default_rule = settings["consentRule"]
    return mode, one_of(data.get("Rule"), consent.RULES, "Rule", default=default_rule)


def start_meeting_consent(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    call_id = data["CallId"]
    meeting, access = load(caller, call_id)
    if not (access["owner"] or access["admin"] or access["backend"]):
        raise refuse(caller, call_id, "start")
    current = meeting.get("Consent") or None
    try:
        settings = consent_settings()
    except ConfigurationUnavailableError:
        # A restart that names no other choice needs no settings: it keeps the
        # meeting's own. Judged as requested_choice judges it, so whether the
        # settings could be read never changes what counts as a restart.
        started = current if current and current.get("Mode") in consent.MODES else None
        if started:
            mode = one_of(data.get("Mode"), consent.MODES, "Mode", default=started["Mode"])
            if mode == consent.MODE_OPT_IN and data.get("Rule") is not None:
                one_of(data.get("Rule"), consent.RULES, "Rule")
            rule = (
                (data.get("Rule") or started.get("Rule")) if mode == consent.MODE_OPT_IN else None
            )
            if mode == started["Mode"] and rule == started.get("Rule"):
                return update_out(meeting, call_id)
        raise
    mode, rule = requested_choice(data, current, settings)
    if current and current.get("Mode") == mode and current.get("Rule") == rule:
        # A capture client that restarts starts again: answer with the record
        # as it is, without a write. Its notice is the one it started with;
        # NoticeText, LmaUser and MeetingName are not read again. Subscribers
        # still receive the unchanged record, as for any successful mutation.
        return update_out(meeting, call_id)
    permitted, why = consent.override_permitted(settings, mode, rule)
    if not permitted:
        raise BadRequestError(why)
    custom_notice = consent.clip(data.get("NoticeText"), consent.MAX_NOTICE_LENGTH)
    if custom_notice and not settings["allowPerMeetingOverride"]:
        raise BadRequestError("this deployment does not allow a meeting to use its own notice")
    # Read once, outside the write's retries.
    retention = retention_text()

    def change(record, _meeting, access, now):
        if not (access["owner"] or access["admin"] or access["backend"]):
            raise refuse(caller, call_id, "start")
        if record:
            if record.get("Mode") == mode and record.get("Rule") == rule:
                return record
            under_way = (
                record.get("Events")
                or record.get("Notices")
                or record.get("Attestation")
                or record.get("Evidence")
            )
            if under_way:
                raise BadRequestError(
                    f"consent for this meeting is already under way in mode {record.get('Mode')}"
                )
        notice = None
        if mode != consent.MODE_OFF:
            template = custom_notice or (
                settings["optInNoticeText"]
                if mode == consent.MODE_OPT_IN
                else settings["notifyNoticeText"]
            )
            notice = with_video_sentence(
                consent.render_notice(
                    template,
                    lma_user=consent.clip(data.get("LmaUser"), consent.MAX_NAME_LENGTH) or "",
                    meeting=consent.clip(data.get("MeetingName"), consent.MAX_NAME_LENGTH) or "",
                    consent_phrase=(settings["consentPhrases"] or [""])[0],
                    objection_phrase=(settings["objectionPhrases"] or [""])[0],
                    retention=retention if retention_rules.PLACEHOLDER in template else "",
                ),
                settings,
                data.get("IncludesVideo") is True,
            )
        started = {
            "Mode": mode,
            "Rule": rule,
            "NoticeText": notice,
            "NoticePostedAt": None,
            "Notices": [],
            "Participants": [],
            "ParticipantsSeen": [],
            "Events": [],
            "Attestation": None,
            "Evidence": [],
            "StatusHistory": [],
            "StartedAt": now,
            "StartedBy": actor(caller),
        }
        if record:
            # A change of mode before anything was posted or replied: who is
            # present, when consent was first started and the history carry
            # over, and the change itself is added to the history.
            for kept in ("Participants", "ParticipantsSeen", "StartedAt", "StartedBy"):
                started[kept] = record.get(kept) or started[kept]
            status, allowed, _reason = consent.evaluate(started)
            history = list(record.get("StatusHistory") or [])
            history.append(
                {
                    "Status": status,
                    "CaptureAllowed": allowed,
                    "At": now,
                    "Reason": f"the mode was changed to {mode}"
                    + (f" ({rule})" if rule else "")
                    + f" by {actor(caller)}",
                }
            )
            started["StatusHistory"] = history[-consent.MAX_STATUS_HISTORY :]
            started["Status"], started["CaptureAllowed"] = status, allowed
        return started

    return write_consent(caller, call_id, change)


def record_meeting_consent_notice(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    """Record that the notice was posted in the meeting, now. Backend roles only.

    Opt-in capture waits for this record (lma_consent.rules), so it is written
    only by the components that post the notice or start a capture after the
    owner confirmed it, at the time they do so. A ``PostedAt`` in the input is
    not used.
    """
    call_id = data["CallId"]
    if not caller["is_backend"]:
        raise refuse(caller, call_id, "record a notice")
    channel = one_of(data.get("Channel"), consent.NOTICE_CHANNELS, "Channel")

    def change(record, _meeting, _access, now):
        record = require_started(record)
        posted_at = now
        notice = {
            "Channel": channel,
            "Text": consent.clip(data.get("Text"), consent.MAX_NOTICE_LENGTH)
            or record.get("NoticeText"),
            "PostedAt": posted_at,
            "PostedBy": actor(caller),
        }
        notices = list(record.get("Notices") or []) + [notice]
        # The first notice is kept whatever follows: it is the one the
        # meeting's capture was started on.
        if len(notices) > consent.MAX_NOTICES:
            notices = notices[:1] + notices[-(consent.MAX_NOTICES - 1) :]
        record["Notices"] = notices
        record["NoticePostedAt"] = record.get("NoticePostedAt") or posted_at
        return record

    return write_consent(caller, call_id, change)


def set_meeting_consent_participants(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    call_id = data["CallId"]
    names = data.get("Participants")
    if not isinstance(names, list):
        raise BadRequestError("Participants must be a list of display names")
    present: List[str] = []
    keys = set()
    for name in names:
        clipped = consent.clip(name, consent.MAX_NAME_LENGTH)
        key = consent.normalize_name(clipped)
        if clipped and key not in keys:
            keys.add(key)
            present.append(clipped)
    if len(present) > consent.MAX_PARTICIPANTS:
        raise BadRequestError(f"at most {consent.MAX_PARTICIPANTS} participants can be listed")
    reconciles = caller["is_backend"] and advance_consent_enabled()
    vp_id = created_by(data.get("VirtualParticipantId"), call_id) if reconciles else ""
    applied: Dict[str, List[str]] = {}
    # Read once however often the write is retried.
    names_of = memoized(listed_account_names)

    def change(record, meeting, access, now):
        if not (access["owner"] or access["admin"] or access["backend"]):
            raise refuse(caller, call_id, "list participants")
        record = require_started(record)
        record["Participants"] = present
        seen = list(record.get("ParticipantsSeen") or [])
        seen_keys = {consent.normalize_name(name) for name in seen}
        seen += [name for name in present if consent.normalize_name(name) not in seen_keys]
        record["ParticipantsSeen"] = seen[: consent.MAX_PARTICIPANTS_SEEN]
        applied.clear()
        if reconciles and record.get("Mode") in (consent.MODE_NOTIFY, consent.MODE_OPT_IN):
            events = reconcile_advance_consents(
                record, meeting, present, vp_id, now, applied, names_of
            )
            if events:
                record["Events"] = consent.compact_events(list(record.get("Events") or []) + events)
        return record

    answer = write_consent(caller, call_id, change)
    for consent_key, ids in applied.items():
        note_applied(consent_key, ids, call_id)
    return answer


# ── consent given in advance ────────────────────────────────────────────────

#: The most attendees looked up among consents given in advance in one write.
MAX_ADVANCE_LOOKUPS = 50
#: How long the user pool's answer for an address is reused by this function.
ACCOUNT_CACHE_SECONDS = 300
ACCOUNT_LOOKUP_WORKERS = 8
#: The most addresses whose answer is kept at once, so a warm function's cache stays bounded.
MAX_CACHED_ACCOUNTS = 5000
#: Characters a user pool filter value cannot hold unescaped.
FILTER_SPECIAL = ('"', "\\")
_ACCOUNTS: Dict[str, tuple] = {}
#: The lookups run on several threads; the cache is read and written under this.
_ACCOUNTS_LOCK = threading.Lock()


def memoized(function: Callable[[List[str]], Any]) -> Callable[[List[str]], Any]:
    """``function`` answering each list of addresses once."""
    answers: Dict[tuple, Any] = {}

    def call(emails: List[str]) -> Any:
        key = tuple(sorted(emails))
        if key not in answers:
            answers[key] = function(list(key))
        return answers[key]

    return call


def _attributes(user: Mapping[str, Any]) -> Dict[str, Any]:
    pairs = user.get("UserAttributes") or user.get("Attributes") or []
    return {a["Name"]: a.get("Value") for a in pairs}


def account_of(email: str) -> Optional[Dict[str, str]]:
    """The enabled account that holds ``email`` as its verified address, or None.

    Its Cognito ``sub`` and standard ``name``. Accounts made in LMA have the
    address as their username; another is found by its email attribute. The
    answer is reused for ACCOUNT_CACHE_SECONDS, so a meeting whose attendees
    are listed again and again asks the user pool once in that time; an
    account deleted or disabled meanwhile is seen as such once it expires.
    """
    with _ACCOUNTS_LOCK:
        cached = _ACCOUNTS.get(email)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    user: Optional[Mapping[str, Any]] = None
    try:
        user = COGNITO.admin_get_user(UserPoolId=USER_POOL_ID, Username=email)
    except COGNITO.exceptions.UserNotFoundException:
        if not any(special in email for special in FILTER_SPECIAL):
            found = COGNITO.list_users(
                UserPoolId=USER_POOL_ID, Filter=f'email = "{email}"', Limit=2
            ).get("Users", [])
            user = found[0] if len(found) == 1 else None
    answer = None
    if user and user.get("Enabled", True):
        attributes = _attributes(user)
        verified = str(attributes.get("email_verified")).lower() == "true"
        if verified and (attributes.get("email") or "").strip().casefold() == email:
            answer = {"sub": attributes.get("sub") or "", "name": attributes.get("name") or ""}
    with _ACCOUNTS_LOCK:
        if len(_ACCOUNTS) >= MAX_CACHED_ACCOUNTS:
            moment = time.monotonic()
            for key in [k for k, (expires, _) in list(_ACCOUNTS.items()) if expires <= moment]:
                _ACCOUNTS.pop(key, None)
            if len(_ACCOUNTS) >= MAX_CACHED_ACCOUNTS:
                _ACCOUNTS.clear()
        _ACCOUNTS[email] = (time.monotonic() + ACCOUNT_CACHE_SECONDS, answer)
    return answer


def listed_account_names(emails: List[str]) -> Optional[Dict[str, Dict[str, Any]]]:
    """The account holding each listed address, by the address in lower case:
    its Cognito ``sub`` and the names it goes by that count in a match.

    Only for an address an account holds, and only the names kept for that
    account that an Admin set or confirmed
    (lma_consent.account_names.confirmed_account_names). Empty when the user
    pool is not named: then no consent given in advance is counted, since none
    can be tied to the account that holds its address now. None when the
    accounts or their names cannot be read: nothing given in advance is
    counted in that write, and the next listing tries again.
    """
    if not USER_POOL_ID or not emails:
        return {}
    try:
        with ThreadPoolExecutor(max_workers=ACCOUNT_LOOKUP_WORKERS) as pool:
            accounts = dict(zip(emails, pool.map(account_of, emails)))
        held = [email for email, account in accounts.items() if account]
        profiles = account_names.read_profiles(DYNAMODB, EVENT_SOURCING_TABLE, held) if held else {}
    except (ClientError, BotoCoreError, account_names.NamesChanged):
        LOGGER.warning("the accounts' names could not be read; consent given in advance waits")
        return None
    out: Dict[str, Dict[str, Any]] = {}
    for email in held:
        names = account_names.confirmed_account_names(profiles.get(email), accounts[email])
        if names:
            # The account's sub: only a consent that account gave counts.
            out[email] = {**names, "sub": accounts[email]["sub"]}
    return out


def advance_consent_enabled() -> bool:
    """Whether consent given in advance counts in meetings (Meeting Consent setting).

    Settings that cannot be read count as off here: the participants are still
    listed, and the attendees are asked in the meeting as without it.
    """
    try:
        return bool(consent_settings().get("advanceConsentEnabled"))
    except ConfigurationUnavailableError:
        LOGGER.warning("consent given in advance is not counted: the settings could not be read")
        return False


def created_by(vp_id: Any, call_id: str) -> str:
    """The Virtual Participant id, when its row says it created this meeting; else "".

    A consent for one meeting given through a Virtual Participant's link counts
    only for the meeting that Virtual Participant created, so the id sent with
    the participants is used only when the row links it to this CallId.
    """
    vp_id = consent.clip(vp_id, 512)
    if not vp_id or not VIRTUAL_PARTICIPANT_TABLE:
        return ""
    try:
        item = DYNAMODB.get_item(
            TableName=VIRTUAL_PARTICIPANT_TABLE,
            Key={"id": {"S": vp_id}},
            ProjectionExpression="CallId",
        ).get("Item")
    except (ClientError, BotoCoreError):
        LOGGER.warning("could not read the Virtual Participant; its id is not used", exc_info=True)
        return ""
    linked = ((item or {}).get("CallId") or {}).get("S")
    return vp_id if linked == call_id else ""


def consents_of(email: str) -> List[Dict[str, Any]]:
    """The consents given in advance kept under one address (PK pmc#<address>)."""
    response = DYNAMODB.query(
        TableName=EVENT_SOURCING_TABLE,
        KeyConditionExpression="PK = :pk AND begins_with(SK, :ac)",
        ExpressionAttributeValues={":pk": {"S": f"pmc#{email.casefold()}"}, ":ac": {"S": "ac#"}},
        ScanIndexForward=False,
        Limit=200,
    )
    return [
        {key: _plain(DESERIALIZER.deserialize(value)) for key, value in item.items()}
        for item in response.get("Items") or []
    ]


def reconcile_advance_consents(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    record: Mapping[str, Any],
    meeting: Mapping[str, Any],
    present: List[str],
    vp_id: str,
    now: str,
    applied: Dict[str, List[str]],
    names_of: Optional[Callable[[List[str]], Optional[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """The consent events to add for attendees covered by a consent given in advance.

    Only attendees with no event at all on the record are looked up, so a reply
    made in the meeting is never followed by one from before it, and an
    attendee is recorded once. Each is matched to the participant list by
    display name (lma_consent.advance.match_listed), against the names the
    list gives and those each listed address's account goes by
    (``names_of``); a match whose listed address has a consent that covers
    this meeting now is recorded as that person's consent, with the consent's
    scope, times and text hash, the basis of the match and which of the
    person's names matched (for a phone label, the number that matched,
    masked, never in full). A consent counts only when the account that holds
    the listed address now gave it (its ``Subject``). ``applied`` gets each
    consent's key, so the consent can note this meeting, for a withdrawal to
    reach it.

    The match is made over everyone present and everyone already on the
    record, not only the attendees looked up: a listed person goes by several
    names, so an attendee showing one of them is not that person when someone
    present or already recorded shows another. A consent already counted for
    an attendee is not counted again for another.
    """
    events_so_far = [e for e in record.get("Events") or [] if isinstance(e, Mapping)]
    replied = {consent.normalize_name(event.get("ParticipantName")) for event in events_so_far}
    candidates = [name for name in present if consent.normalize_name(name) not in replied]
    counted = {
        str((event.get("PreMeeting") or {}).get("ConsentId"))
        for event in events_so_far
        if event.get("Source") == consent.SOURCE_PRE_MEETING
        and isinstance(event.get("PreMeeting"), Mapping)
    }
    everyone = list(present) + [
        str(event.get("ParticipantName"))
        for event in events_so_far
        if isinstance(event.get("ParticipantName"), str)
    ]
    listed = meeting.get("Participants") or []
    accounts: Optional[Dict[str, Any]] = {}
    if candidates and names_of is not None:
        emails = {
            str(p.get("email")).strip().casefold()
            for p in listed
            if isinstance(p, Mapping) and isinstance(p.get("email"), str) and p["email"].strip()
        }
        accounts = names_of(sorted(emails)[: consent.MAX_PARTICIPANTS])
    if accounts is None:
        # The accounts' names could not be read: a match on the list's names
        # alone could be one the full rule refuses, so this write counts none.
        return []
    looked_up = {consent.normalize_name(name) for name in candidates}
    # One entry per name as names are compared: an attendee present and on
    # the record under one name, in two spellings, is one attendee.
    shown: Dict[str, str] = {}
    for name in everyone:
        shown.setdefault(consent.normalize_name(name), name)
    matches = {
        name: person
        for name, person in advance.match_listed(list(shown.values()), listed, accounts).items()
        if consent.normalize_name(name) in looked_up
    }
    covering_meeting = {
        "CallId": meeting.get("CallId"),
        "VirtualParticipantId": vp_id,
        "Owner": meeting.get("Owner"),
        "Labels": meeting.get("Labels"),
    }
    at = advance.parse_time(now) or datetime.now(timezone.utc)
    events: List[Dict[str, Any]] = []
    for name, person in list(matches.items())[:MAX_ADVANCE_LOOKUPS]:
        # Only a consent the account holding the address now gave counts: one
        # an earlier account with the same address gave does not.
        sub = (accounts.get(person["email"].strip().casefold()) or {}).get("sub")
        if not sub:
            continue
        try:
            given = [c for c in consents_of(person["email"]) if c.get("Subject") == sub]
            found = advance.covering(given, covering_meeting, at)
        except (ClientError, BotoCoreError):
            LOGGER.exception("could not read consents given in advance; the attendee is asked")
            continue
        if not found:
            continue
        if counted & ({str(found.get("ConsentId"))} | set(found.get("Supersedes") or [])):
            # Already counted for another attendee in this meeting.
            continue
        events.append(
            {
                "EventId": uuid.uuid4().hex[:16],
                "ParticipantName": name,
                "Decision": consent.DECISION_CONSENT,
                "Source": consent.SOURCE_PRE_MEETING,
                "Text": None,
                "OccurredAt": found.get("GrantedAt") or now,
                "RecordedAt": now,
                "RecordedBy": BACKEND_ATTRIBUTION,
                "PreMeeting": {
                    "ConsentId": found.get("ConsentId"),
                    "Scope": found.get("Scope"),
                    "GrantedAt": found.get("GrantedAt"),
                    "ValidUntil": found.get("ValidUntil"),
                    "NoticeHash": found.get("NoticeHash"),
                    "NoticeVersion": found.get("NoticeVersion"),
                    "MatchBasis": consent.MATCH_DISPLAY_NAME,
                    "MatchedNameSource": person.get("source") or account_names.SOURCE_LIST,
                    "ListedName": consent.clip(person.get("name"), consent.MAX_NAME_LENGTH),
                    # For a phone label: which of the person's numbers, masked.
                    **(
                        {"MatchedPhoneNumber": person["phone_number"]}
                        if person.get("phone_number")
                        else {}
                    ),
                },
            }
        )
        applied.setdefault(f"{found.get('PK')}|{found.get('SK')}", []).append(
            str(found.get("ConsentId"))
        )
    if events:
        LOGGER.info("%d attendee(s) covered by consent given in advance", len(events))
    return events


def note_applied(consent_key: str, _ids: List[str], call_id: str) -> None:
    """Note on a consent given in advance that this meeting counted it, and when.

    A withdrawal reads the meetings back (AppliedAt, CallId to time), the most
    recently noted first, to record an objection in any of them still in
    progress. Best effort: a meeting that is not noted keeps counting the
    consent until it ends.
    """
    pk, _, sk = consent_key.partition("|")
    if not pk.startswith("pmc#") or not sk:
        return
    key = {"PK": {"S": pk}, "SK": {"S": sk}}
    at = {"S": now_iso()}
    try:
        try:
            DYNAMODB.update_item(
                TableName=EVENT_SOURCING_TABLE,
                Key=key,
                UpdateExpression="SET AppliedAt.#c = :t",
                ConditionExpression="attribute_exists(PK) AND attribute_exists(AppliedAt)",
                ExpressionAttributeNames={"#c": call_id},
                ExpressionAttributeValues={":t": at},
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            # The first meeting to count it.
            DYNAMODB.update_item(
                TableName=EVENT_SOURCING_TABLE,
                Key=key,
                UpdateExpression="SET AppliedAt = :m",
                ConditionExpression="attribute_exists(PK) AND attribute_not_exists(AppliedAt)",
                ExpressionAttributeValues={":m": {"M": {call_id: at}}},
            )
    except (ClientError, BotoCoreError):
        LOGGER.warning("could not note the meeting on a consent given in advance", exc_info=True)


def advance_consent_withdrawn(data: Mapping[str, Any]) -> Dict[str, Any]:
    """Record an objection for each attendee whose consent given in advance was withdrawn.

    Invoked by the advance consent resolver, directly rather than through
    AppSync, with the CallId of a meeting that counted the consent and the
    consent's id. Only a meeting in progress (not ENDED) is changed, and only
    for an attendee whose deciding reply is still that consent: one who has
    replied in the meeting since is decided by that reply.
    """
    call_id = data.get("CallId")
    consent_id = data.get("ConsentId")
    if not isinstance(call_id, str) or not call_id or not isinstance(consent_id, str):
        raise BadRequestError("CallId and ConsentId are required")
    # The consent withdrawn and the earlier ones it replaced: the meeting may
    # have counted any of them.
    withdrawn_ids = {consent_id} | {
        str(i) for i in data.get("ConsentIds") or [] if isinstance(i, str)
    }
    caller = {"username": "", "subject": "", "is_admin": False, "is_backend": True}
    meeting = read_meeting(call_id)
    if not meeting or meeting.get("Status") == "ENDED" or not meeting.get("Consent"):
        return {"CallId": call_id, "Recorded": 0}
    recorded = {"count": 0}

    def change(record, _meeting, _access, now):
        record = require_started(record)
        deciding = consent.latest_replies(record.get("Events") or [])
        events = []
        for event in deciding.values():
            pre = event.get("PreMeeting") if isinstance(event.get("PreMeeting"), Mapping) else {}
            if (
                event.get("Source") != consent.SOURCE_PRE_MEETING
                or pre.get("ConsentId") not in withdrawn_ids
            ):
                continue
            if event.get("Decision") != consent.DECISION_CONSENT:
                continue
            events.append(
                {
                    "EventId": uuid.uuid4().hex[:16],
                    "ParticipantName": event.get("ParticipantName"),
                    "Decision": consent.DECISION_OBJECTION,
                    "Source": consent.SOURCE_PRE_MEETING,
                    "Text": "Withdrew the consent given in advance",
                    "OccurredAt": data.get("WithdrawnAt") or now,
                    "RecordedAt": now,
                    "RecordedBy": BACKEND_ATTRIBUTION,
                    "PreMeeting": {
                        "ConsentId": consent_id,
                        "Withdrawn": True,
                        "MatchBasis": pre.get("MatchBasis"),
                        "MatchedNameSource": pre.get("MatchedNameSource"),
                        **(
                            {"MatchedPhoneNumber": pre["MatchedPhoneNumber"]}
                            if pre.get("MatchedPhoneNumber")
                            else {}
                        ),
                    },
                }
            )
        recorded["count"] = len(events)
        if not events:
            raise NothingToRecord()
        record["Events"] = consent.compact_events(list(record.get("Events") or []) + events)
        return record

    try:
        write_consent(caller, call_id, change)
    except NothingToRecord:
        return {"CallId": call_id, "Recorded": 0}
    LOGGER.info(
        "consent given in advance withdrawn during %s: %d objection(s)", call_id, recorded["count"]
    )
    return {"CallId": call_id, "Recorded": recorded["count"]}


class NothingToRecord(Exception):
    """The meeting's record holds nothing the change applies to; nothing is written."""


def reply_speaker_link(
    caller: Mapping[str, Any],
    data: Mapping[str, Any],
    name: str,
    source: str,
    now: str,
    meeting: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """The ``SpeakerLink`` to store on a reply, or None.

    Only a backend role -- the capture client that wrote the transcript line the
    reply was read from -- can link a reply to its speaker. A link that does not
    hold (see lma_consent.rules.speaker_link) is left off and logged; the reply
    itself is always recorded, because a consent or an objection matters more
    than knowing which transcript speaker gave it.
    """
    given = data.get("SpeakerLink")
    if given is None:
        return None
    if not caller["is_backend"]:
        LOGGER.info("SpeakerLink from a signed-in user ignored for %s", data.get("CallId"))
        return None
    link, why = consent.speaker_link(given, name, source, now, BACKEND_ATTRIBUTION)
    if link is None:
        LOGGER.warning("SpeakerLink not stored for %s: %s", data.get("CallId"), why)
    elif "PlatformParticipantId" in link and (meeting or {}).get("TranscriptDeletedAt"):
        # The segments that carried the id are gone (transcript_deletion), and
        # the record keeps no copy of it.
        LOGGER.info("SpeakerLink not stored for %s: the transcript was deleted", data.get("CallId"))
        return None
    return link


def confirm_reply_signals(
    caller: Mapping[str, Any],
    call_id: str,
    event_id: str,
    name: str,
    decision: str,
    signals: List[str],
    differed: bool = False,
) -> Dict:
    """Adds ``signals`` to a spoken reply already on the record, instead of recording it again.

    For a backend role whose capture client heard one reply by more than one
    signal (its own listening and the meeting's captions, say): the reply is
    recorded once, by whichever signal heard it first, and each later signal is
    added to that event. Only an event of source ``voice`` with the same
    decision is changed, and with the same participant unless ``differed``.

    ``differed`` says the listening session named a different speaker for the
    reply than the captions did. The reply is then the participant the captions
    name: ``name`` must be that one, and the event, when it was recorded under
    another name, is recorded under ``name`` from now on, without the speaker
    link of the listening's attribution, and marked ``ListeningSpeakerDiffered``.
    It is allowed only with the captions among the signals sent. Otherwise,
    or when nothing would change, nothing is written and the record is answered
    as it is.
    """

    def change(record, _meeting, _access, _now):
        record = require_started(record)
        for event in record.get("Events") or []:
            if (
                event.get("EventId") != event_id
                or event.get("Source") != "voice"
                or event.get("Decision") != decision
            ):
                continue
            same = consent.normalize_name(event.get("ParticipantName")) == consent.normalize_name(
                name
            )
            merged = consent.merged_signals(event.get("Signals"), signals)
            # Only a reading by the captions names the participant a reply moves to.
            if not same and not (differed and consent.SIGNAL_CAPTIONS in signals):
                break
            if (
                merged == list(event.get("Signals") or [])
                and same
                and (not differed or event.get("ListeningSpeakerDiffered"))
            ):
                raise NothingToRecord()
            event["Signals"] = merged
            if differed:
                event["ListeningSpeakerDiffered"] = True
            if not same:
                event["ParticipantName"] = name
                event.pop("SpeakerLink", None)
            return record
        LOGGER.info(
            "signals for %s name no matching spoken reply on its record; not added", call_id
        )
        raise NothingToRecord()

    try:
        return write_consent(caller, call_id, change)
    except NothingToRecord:
        meeting, _access = load(caller, call_id)
        return update_out(meeting, call_id)


def record_meeting_consent_event(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    call_id = data["CallId"]
    name = required_text(data.get("ParticipantName"), "ParticipantName", consent.MAX_NAME_LENGTH)
    decision = one_of(data.get("Decision"), consent.DECISIONS, "Decision")
    if caller["is_backend"]:
        source = one_of(data.get("Source"), ("chat", "voice"), "Source")
    else:
        # A signed-in user's entry is always their own, made on the page.
        source = "ui"
    # What heard a spoken reply: told by the capture client only.
    signals = consent.reply_signals(data.get("Signals"), source) if caller["is_backend"] else []
    confirms = consent.clip(data.get("ConfirmsEventId"), MAX_EVENT_ID_LENGTH)
    if confirms and caller["is_backend"] and source == "voice":
        differed = data.get("ListeningSpeakerDiffered") is True
        return confirm_reply_signals(caller, call_id, confirms, name, decision, signals, differed)

    def change(record, meeting, access, now):
        record = require_started(record)
        if not access["backend"] and decision == consent.DECISION_CONSENT:
            if not (access["owner"] or access["admin"]):
                raise refuse(caller, call_id, "record consent")
        event = {
            "EventId": uuid.uuid4().hex[:16],
            "ParticipantName": name,
            "Decision": decision,
            "Source": source,
            "Text": consent.clip(data.get("Text"), consent.MAX_TEXT_LENGTH),
            "OccurredAt": data.get("OccurredAt") or now,
            "RecordedAt": now,
            "RecordedBy": actor(caller),
        }
        link = reply_speaker_link(caller, data, name, source, now, meeting)
        if link is not None:
            event["SpeakerLink"] = link
        if signals:
            event["Signals"] = signals
        record["Events"] = consent.compact_events(list(record.get("Events") or []) + [event])
        return record

    return write_consent(caller, call_id, change)


def attest_meeting_consent(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    call_id = data["CallId"]
    method = one_of(data.get("Method"), consent.ATTESTATION_METHODS, "Method")
    statement = consent.clip(data.get("Statement"), consent.MAX_TEXT_LENGTH)
    named = consent.clip(data.get("AttestedBy"), consent.MAX_NAME_LENGTH)

    def change(record, meeting, access, now):
        # The owner's own statement: not an Admin's or a shared user's on their
        # behalf. A backend role relays one it received from the owner, and
        # names the owner, so the record never attributes an attestation to
        # anybody else.
        if not (access["owner"] or access["backend"]):
            raise refuse(caller, call_id, "attest")
        owner = str(meeting.get("Owner") or "")
        if access["backend"] and not access["owner"]:
            if not owner:
                raise BadRequestError("the meeting has no owner to attest")
            if named and consent.normalize_name(named) != consent.normalize_name(owner):
                raise BadRequestError("AttestedBy must name the meeting's owner")
        attested_by = owner if access["backend"] else caller["username"]
        record = require_started(record)
        record["Attestation"] = {
            "AttestedBy": attested_by,
            "Method": method,
            "Statement": statement,
            "AttestedAt": now,
            "RecordedBy": actor(caller),
        }
        entry = {
            "EventId": uuid.uuid4().hex[:16],
            "ParticipantName": attested_by,
            "Decision": consent.DECISION_CONSENT,
            "Source": consent.SOURCE_ATTESTATION,
            "Text": statement,
            "OccurredAt": now,
            "RecordedAt": now,
            "RecordedBy": actor(caller),
        }
        record["Events"] = consent.compact_events(list(record.get("Events") or []) + [entry])
        return record

    return write_consent(caller, call_id, change)


def add_meeting_consent_evidence(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    call_id = data["CallId"]
    if not caller["is_backend"]:
        raise refuse(caller, call_id, "add evidence")
    key = required_text(data.get("S3Key"), "S3Key", MAX_KEY_LENGTH)
    if not key_in_folder(key, evidence_folder(call_id)):
        raise BadRequestError(f"S3Key must be under {evidence_folder(call_id)}")
    kind = one_of(data.get("Kind"), EVIDENCE_KINDS, "Kind", default="screenshot")
    event_id = consent.clip(data.get("EventId"), MAX_EVENT_ID_LENGTH)
    own_names = own_names_of(data.get("OwnNames"))
    message = chat_message_of(data.get("ChatMessage"))

    def change(record, meeting, _access, now):
        record = require_started(record)
        evidence = list(record.get("Evidence") or [])
        if len(evidence) >= consent.MAX_EVIDENCE:
            raise BadRequestError(f"a meeting keeps at most {consent.MAX_EVIDENCE} evidence images")
        entry = {
            "EvidenceId": uuid.uuid4().hex[:16],
            "Kind": kind,
            "S3Key": key,
            "CapturedAt": data.get("CapturedAt") or now,
            "AddedAt": now,
            "Note": consent.clip(data.get("Note"), consent.MAX_TEXT_LENGTH),
        }
        # The event the image was taken for, when it is one of this record's.
        if event_id and any(e.get("EventId") == event_id for e in record.get("Events") or []):
            entry["EventId"] = event_id
        elif event_id:
            LOGGER.info("evidence for %s names no event on its record; not linked", call_id)
        if own_names:
            entry["OwnNames"] = own_names
        if message and kind == "screenshot":
            stored = message
            if (meeting or {}).get("TranscriptDeletedAt"):
                # The page element and the message id go with the transcript
                # (transcript_deletion), and the record keeps no copy of them.
                stored = {
                    key: value
                    for key, value in message.items()
                    if key not in consent.TRANSCRIPT_MESSAGE_FIELDS
                }
            entry["ChatMessage"] = stored
        evidence.append(entry)
        record["Evidence"] = evidence
        return record

    return write_consent(caller, call_id, change)


def chat_message_of(value: Any) -> Optional[Dict[str, Any]]:
    """A typed reply's message evidence, each field bounded, or None when there is none.

    The Virtual Participant sends it with the chat screenshot it took for the
    reply: the message as read (sender, text, the platform's id and time for
    it, when it was read) and the page element it was found in as a SHA-256 and
    a bounded snippet. A malformed field is refused, as any other input is.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise BadRequestError("ChatMessage must be an object")
    out: Dict[str, Any] = {
        "Sender": required_text(value.get("Sender"), "ChatMessage.Sender", consent.MAX_NAME_LENGTH),
        "Text": required_text(value.get("Text"), "ChatMessage.Text", consent.MAX_TEXT_LENGTH),
    }
    received = value.get("ReceivedAt")
    if _instant(received) is None:
        raise BadRequestError("ChatMessage.ReceivedAt must be an ISO 8601 time")
    out["ReceivedAt"] = received
    for field, limit in (
        ("MessageId", MAX_MESSAGE_ID_LENGTH),
        ("PlatformTime", MAX_PLATFORM_TIME_LENGTH),
    ):
        text = consent.clip(value.get(field), limit)
        if isinstance(text, str) and text.strip():
            out[field] = text.strip()
    out["SnippetSource"] = one_of(
        value.get("SnippetSource"),
        MESSAGE_SNIPPET_SOURCES,
        "ChatMessage.SnippetSource",
        default="none",
    )
    digest = value.get("SnippetSha256")
    if digest is not None:
        if not isinstance(digest, str) or not _SHA256.match(digest):
            raise BadRequestError("ChatMessage.SnippetSha256 must be 64 lowercase hex characters")
        out["SnippetSha256"] = digest
    length = value.get("SnippetLength")
    if length is not None:
        if (
            not isinstance(length, int)
            or isinstance(length, bool)
            or not 0 <= length <= MAX_HASHED_LENGTH
        ):
            raise BadRequestError(
                f"ChatMessage.SnippetLength must be a whole number from 0 to {MAX_HASHED_LENGTH}"
            )
        out["SnippetLength"] = length
    snippet = value.get("Snippet")
    if snippet is not None:
        if not isinstance(snippet, str):
            raise BadRequestError("ChatMessage.Snippet must be text")
        out["Snippet"] = snippet[:MAX_SNIPPET_LENGTH]
    if out["SnippetSource"] == "none":
        for field in ("SnippetSha256", "SnippetLength", "Snippet"):
            out.pop(field, None)
    return out


def own_names_of(value: Any) -> List[str]:
    """The names an image's capture client is shown under, each clipped, at most three."""
    if not isinstance(value, list):
        return []
    names: List[str] = []
    for name in value:
        text = consent.clip(name, consent.MAX_NAME_LENGTH)
        if isinstance(text, str) and text.strip() and text.strip() not in names:
            names.append(text.strip())
    return names[:MAX_OWN_NAMES]


def _instant(value: Any) -> Optional[float]:
    """Seconds since the epoch of an ISO 8601 time, or None when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def events_when_captured(record: Mapping[str, Any], entry: Mapping[str, Any]) -> List[Dict]:
    """The record's events as they stood when the image of ``entry`` was taken.

    Events recorded more than a few seconds after the image's capture time are
    left out, so an image checked later is still compared with what the record
    held when it was taken, not with replies given since. An event with no
    readable time is kept, and so is every event when the image has none, and
    the event the image was taken for (its ``EventId``).
    """
    events = [dict(e) for e in record.get("Events") or [] if isinstance(e, Mapping)]
    captured = _instant(entry.get("CapturedAt"))
    if captured is None:
        return events
    kept = []
    for event in events:
        at = _instant(event.get("RecordedAt"))
        if at is None:
            at = _instant(event.get("OccurredAt"))
        # The event the image was taken for is always kept: an image of a
        # caption line is taken the moment the line is read, which can be
        # before its reply is on the record.
        subject = bool(entry.get("EventId")) and event.get("EventId") == entry.get("EventId")
        if subject or at is None or at <= captured + CAPTURE_SLACK_SECONDS:
            kept.append(event)
    return kept


def find_evidence(record: Mapping[str, Any], evidence_id: str) -> Dict[str, Any]:
    for entry in record.get("Evidence") or []:
        if entry.get("EvidenceId") == evidence_id:
            return entry
    raise BadRequestError(f"the meeting has no evidence {evidence_id}")


def run_verifier(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The verifier's result for one image, or VerificationFailedError."""
    if not VERIFIER_FUNCTION:
        raise VerificationFailedError("the evidence verifier is not configured")
    response = LAMBDA.invoke(FunctionName=VERIFIER_FUNCTION, Payload=json.dumps(payload).encode())
    answer = json.loads(response["Payload"].read() or b"{}")
    if response.get("FunctionError") or not isinstance(answer, dict):
        LOGGER.error("the evidence verifier failed for %s", payload.get("CallId"))
        raise VerificationFailedError("the evidence could not be checked just now; try again")
    if not answer.get("Ok"):
        raise VerificationFailedError(str(answer.get("Message") or "the evidence was not checked"))
    return dict(answer.get("Verification") or {})


def verify_meeting_consent_evidence(caller: Mapping[str, Any], data: Mapping[str, Any]) -> Dict:
    """Check one evidence image with the vision model, and store the result on it.

    The check is supporting evidence: it is stored on the evidence entry and
    never changes the record's status. When the deployment does not keep
    evidence screenshots, the image is deleted once the result is stored.
    """
    call_id = data["CallId"]
    evidence_id = required_text(data.get("EvidenceId"), "EvidenceId", 64)
    meeting, access = load(caller, call_id)
    # The owner's, an Admin's or the backend's: a check costs a model call, and
    # where screenshots are not kept it is what deletes the image.
    if not (access["owner"] or access["admin"] or access["backend"]):
        raise refuse(caller, call_id, "check evidence")
    record = require_started(meeting.get("Consent") or None)
    entry = find_evidence(record, evidence_id)
    if entry.get("ImageDeletedAt"):
        raise BadRequestError(
            "the image of this evidence has been deleted, so it cannot be checked"
        )
    settings = consent_settings()
    # The image is compared with the replies on the record when it was taken.
    then = {**record, "Events": events_when_captured(record, entry)}
    verification = run_verifier(
        {
            "CallId": call_id,
            "S3Key": entry.get("S3Key"),
            "NoticeText": record.get("NoticeText"),
            # The notices as posted, which can run longer than NoticeText.
            "LmaMessages": [n.get("Text") for n in record.get("Notices") or [] if n.get("Text")],
            # The names the capture client that took the image is shown under:
            # a message under one of them is LMA's own, never a reply.
            "OwnNames": entry.get("OwnNames") or [],
            "Mode": record.get("Mode"),
            "Rule": record.get("Rule"),
            "Participants": record.get("Participants") or [],
            # Consent said aloud or entered in LMA is not in the chat, so the
            # check of a chat image does not expect it there.
            "ConsentedOutsideChat": consent.consented_outside_chat(then),
            # The event the image was taken for, when it names one.
            "EventId": entry.get("EventId"),
            # The typed reply it was taken for, as the VP read it from the chat:
            # the check looks for it under that sender's name. Its words are sent
            # on purpose, as the one reply the image is checked for.
            "SubjectReply": (
                {
                    "Sender": entry["ChatMessage"].get("Sender"),
                    "Text": entry["ChatMessage"].get("Text"),
                }
                if isinstance(entry.get("ChatMessage"), Mapping)
                else None
            ),
            # Each reply's who, what and how, for the comparison; never its words.
            "RecordReplies": [
                {
                    "EventId": e.get("EventId"),
                    "ParticipantName": e.get("ParticipantName"),
                    "Decision": e.get("Decision"),
                    "Source": e.get("Source"),
                }
                for e in then["Events"]
            ],
            "ConsentPhrases": settings["consentPhrases"],
            "ObjectionPhrases": settings["objectionPhrases"],
            "ModelId": settings["verifierModelId"],
        }
    )
    verification["VerifiedBy"] = actor(caller)

    def store(record, _meeting, _access, _now):
        record = require_started(record)
        find_evidence(record, evidence_id)["Verification"] = verification
        return record

    answer = write_consent(caller, call_id, store)
    key = entry.get("S3Key")
    if settings["keepEvidenceScreenshots"]:
        return answer
    if not key_in_folder(key, evidence_folder(call_id)):
        LOGGER.error(
            "evidence %s of %s is not in the meeting's folder; not deleted", evidence_id, call_id
        )
        return answer
    try:
        S3.delete_object(Bucket=RECORDINGS_BUCKET, Key=key)
    except (ClientError, BotoCoreError):
        # The result is stored; the image stays until the meeting is deleted.
        LOGGER.exception("could not delete a checked evidence image of %s", call_id)
        return answer

    def mark_deleted(record, _meeting, _access, now):
        record = require_started(record)
        find_evidence(record, evidence_id)["ImageDeletedAt"] = now
        return record

    try:
        return write_consent(caller, call_id, mark_deleted)
    except (ConflictError, BadRequestError, ClientError, BotoCoreError):
        # The image is gone and its check is stored; only the mark is missing.
        LOGGER.exception(
            "deleted evidence image %s of %s but could not record that it was", evidence_id, call_id
        )
        return answer


MUTATIONS = {
    "startMeetingConsent": start_meeting_consent,
    "recordMeetingConsentNotice": record_meeting_consent_notice,
    "setMeetingConsentParticipants": set_meeting_consent_participants,
    "recordMeetingConsentEvent": record_meeting_consent_event,
    "attestMeetingConsent": attest_meeting_consent,
    "addMeetingConsentEvidence": add_meeting_consent_evidence,
    "verifyMeetingConsentEvidence": verify_meeting_consent_evidence,
}


def handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    """AppSync Lambda resolver entry point (meetingConsent.request.vtl payload).

    Also invoked directly by the advance consent resolver, with
    ``advanceConsentWithdrawn`` and no AppSync identity; only a role allowed to
    invoke this function can send that.
    """
    if "advanceConsentWithdrawn" in event and "info" not in event:
        return advance_consent_withdrawn(event.get("advanceConsentWithdrawn") or {})
    field = ((event.get("info") or {}).get("fieldName")) or ""
    arguments = event.get("arguments") or {}
    caller = caller_of(event)
    if field == "getMeetingConsentDefaults":
        # About no one meeting, so no meeting row is read and no rule applies
        # beyond the schema's, which admits any signed-in user. Settings that
        # cannot be read are an error; the form then offers every choice.
        return defaults_out(consent_settings())
    if field == "getMeetingConsent":
        call_id = arguments.get("CallId")
        if not isinstance(call_id, str) or not call_id:
            raise BadRequestError("CallId is required")
        return get_meeting_consent(caller, arguments)
    operation = MUTATIONS.get(field)
    if operation is None:
        raise BadRequestError(f"unsupported field {field}")
    data = arguments.get("input") or {}
    call_id = data.get("CallId")
    if not isinstance(call_id, str) or not call_id:
        raise BadRequestError("CallId is required")
    return operation(caller, data)
