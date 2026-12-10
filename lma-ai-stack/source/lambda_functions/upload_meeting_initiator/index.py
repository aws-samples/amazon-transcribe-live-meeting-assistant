# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
Upload Meeting Initiator — AppSync Lambda resolver for the `createUploadMeeting` mutation.

When a signed-in user requests to upload a pre-recorded meeting file, this Lambda:

1. Validates the request (a supported media content type, the meeting time,
   diarization args).
2. Decides the transcription language: the request's ``languageCode`` when set,
   else the Configuration page's Amazon Transcribe settings, refused here when an
   upload cannot use them.
3. Generates the meeting's ``callId`` from the meeting topic, the time and a random
   suffix. The id is always made here; a ``callId`` in the request is not used.
4. Generates a presigned S3 ``PutObject`` URL scoped to the pending-uploads prefix
   (``lma-uploads-pending/<callId>/<filename>``) on the existing recordings bucket.
5. Persists an ``UploadJob`` row in the EventSourcing DynamoDB table so downstream
   Lambdas (upload_meeting_processor / upload_meeting_finalizer, Stage 2 & 3) can
   look up the caller-supplied metadata and the language when the S3 object
   notification fires.
6. Returns the ``callId``, presigned URL, bucket, key and language to the UI so the
   browser can PUT the file directly to S3 (bypassing API Gateway / Lambda payload
   limits).

The actual transcription / event emission happens in later stages of the pipeline;
this Lambda only sets up the upload handoff.
"""

import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import boto3
import botocore.session
import lma_media_types as media_types  # configuration layer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from lma_config import (  # configuration layer
    IDENTIFY_MODES,
    MEETING_CONSENT,
    TRANSCRIPTION,
    ConfigurationError,
    ConfigurationStore,
    ConfigurationTableNotConfigured,
    offered_settings,
    shipped_setting_defaults,
    upload_options_problem,
)
from lma_config.transcribe_options import language_options
from lma_consent import rules as consent_rules  # configuration layer

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
S3_BUCKET_NAME = os.environ["S3_BUCKET_NAME"]
UPLOADS_PENDING_PREFIX = os.environ.get("UPLOADS_PENDING_PREFIX", "lma-uploads-pending/")
UPLOAD_URL_TTL_SECONDS = int(os.environ.get("UPLOAD_URL_TTL_SECONDS", "900"))  # 15 min
UPLOAD_JOB_TTL_DAYS = int(os.environ.get("UPLOAD_JOB_TTL_DAYS", "14"))
EVENT_SOURCING_TABLE = os.environ["EVENT_SOURCING_TABLE"]
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")

# Upper bounds on user-provided values.
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(5 * 1024 * 1024 * 1024)))  # 5 GiB
MIN_SPEAKERS = 2
MAX_SPEAKERS = 30

# How many new meeting ids to try before giving up, and the answer then: the
# same for every caller, naming no id.
CALL_ID_ATTEMPTS = 3
UPLOAD_NOT_STARTED = "The upload could not be started. Try again."

# The media formats Amazon Transcribe accepts as StartTranscriptionJob's
# MediaFormat, and the content types an upload is accepted with (each names one
# of them). An upload is keyed with its format as the extension and the format is
# stored on the UploadJob row for Stage 2 to pass.
SUPPORTED_MEDIA_FORMATS = media_types.SUPPORTED_MEDIA_FORMATS
CONTENT_TYPE_MEDIA_FORMATS = media_types.CONTENT_TYPE_MEDIA_FORMATS

# How far ahead of this function's clock a meetingDateTime may be, for a client
# whose clock is ahead or in another day, and the earliest one accepted.
MEETING_TIME_MAX_AHEAD = timedelta(days=1)
MEETING_TIME_EARLIEST = datetime(1970, 1, 1, tzinfo=timezone.utc)

# The languages a batch transcription job accepts as LanguageCode: the enum in
# the Amazon Transcribe service model of the botocore this function runs with.
# A languageCode outside it would be refused by StartTranscriptionJob after the
# file is uploaded, so it is refused here instead. The list is only as current as
# the runtime's botocore (requirements.txt does not pin boto3/botocore): a batch
# language the service added after that botocore was built is refused for an API
# caller's languageCode. Languages set on the Configuration page are not checked
# against it.
BATCH_LANGUAGE_CODES = frozenset(
    botocore.session.get_session().get_service_model("transcribe").shape_for("LanguageCode").enum
)

# ---------------------------------------------------------------------------
# Logging / clients
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# signature_version=s3v4 is required for presigned URLs on KMS-encrypted buckets.
# The regional endpoint matters for the browser PUT: a URL on the global
# endpoint (<bucket>.s3.amazonaws.com) gets a 307 redirect to the regional one
# for a bucket outside us-east-1 until its DNS settles (up to a day after it is
# created), and a browser does not follow a redirect on a CORS request, so the
# upload fails as a network error.
#
# Without an addressing style botocore presigns on that global endpoint, so the
# style is set to virtual, and us-east-1 is asked for its regional endpoint too.
# The host itself is left to botocore's endpoint rules, which give each
# partition its own DNS suffix (amazonaws.com.cn in China, for one); no
# endpoint_url is set, since one would fix the suffix for every partition.
s3_client = boto3.client(
    "s3",
    region_name=AWS_REGION,
    config=Config(
        signature_version="s3v4",
        s3={"addressing_style": "virtual", "us_east_1_regional_endpoint": "regional"},
    ),
)
ddb = boto3.resource("dynamodb")
job_table = ddb.Table(EVENT_SOURCING_TABLE)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class ValidationError(Exception):
    """Raised when the mutation input is malformed or fails authorization."""


class ConfigurationUnavailableError(Exception):
    """Raised when the Amazon Transcribe settings cannot be read.

    The upload is refused rather than transcribed in a language the deployment
    may not have chosen; the caller can try again.
    """


class UploadRefusedError(Exception):
    """The deployment's Meeting Consent settings refuse uploaded recordings."""


#: The answer to an upload on a deployment whose Meeting Consent › Uploaded
#: recordings setting is Refuse uploads.
UPLOAD_REFUSED_MESSAGE = (
    "Uploading a recording is turned off on this deployment (Meeting Consent › Uploaded "
    "recordings: Refuse uploads)."
)


# The setting names an upload reads from the Transcription section.
_TRANSCRIPTION_SETTINGS = (
    "languageCode",
    "languageOptions",
    "preferredLanguage",
    "customVocabularyName",
    "customLanguageModelName",
)
_STORE: ConfigurationStore | None = None


def _transcription_settings() -> dict:
    """The active profile's Transcription settings, read now.

    The section's cache tier is immediate, so a change saved on the
    Configuration page applies to the next upload. A setting the section does
    not hold, or holds a value no longer offered, is the shipped default.
    """
    global _STORE  # noqa: PLW0603 -- one store per process
    shipped = shipped_setting_defaults()[TRANSCRIPTION.name]
    try:
        if _STORE is None:
            _STORE = ConfigurationStore()
        values = _STORE.get_section(TRANSCRIPTION.name).values
    except ConfigurationTableNotConfigured:
        # A function deployed without the table name; every deployed copy has it.
        logger.warning(
            "CONFIGURATION_TABLE_NAME is unset; using the shipped Transcription defaults"
        )
        values = {}
    except (ClientError, BotoCoreError, ConfigurationError) as error:
        logger.exception("could not read the Transcription settings")
        raise ConfigurationUnavailableError(
            "The Amazon Transcribe settings could not be read; try the upload again."
        ) from error
    offered = offered_settings(TRANSCRIPTION.name, values)
    return {
        setting: offered[setting] if offered.get(setting) is not None else shipped.get(setting)
        for setting in _TRANSCRIPTION_SETTINGS
    }


def _uploads_refused() -> bool:
    """Whether Meeting Consent › Uploaded recordings refuses uploads, read now.

    The section's cache tier is immediate. Settings that cannot be read refuse
    the upload rather than allow it, as the consent resolver does.
    """
    global _STORE  # noqa: PLW0603 -- one store per process
    try:
        if _STORE is None:
            _STORE = ConfigurationStore()
        values = _STORE.get_section(MEETING_CONSENT.name).values
    except ConfigurationTableNotConfigured:
        # A function deployed without the table name: the shipped defaults,
        # which allow uploads. Every deployed copy is given the table.
        return False
    except (ClientError, BotoCoreError, ConfigurationError) as error:
        logger.exception("could not read the Meeting Consent settings")
        raise ConfigurationUnavailableError(
            "The Meeting Consent settings could not be read; try the upload again."
        ) from error
    settings = consent_rules.effective_settings(offered_settings(MEETING_CONSENT.name, values))
    return settings.get("uploadedRecordings") == "refuse"


def _transcription_language(requested_language_code: str | None) -> dict:
    """How the upload's language is decided, as the UploadJob row records it.

    - ``LanguageCode``: the language the job runs in, when one is set.
    - ``LanguageIdentification``: identify-language or identify-multiple-languages,
      with ``LanguageOptions`` the candidate languages, when it is identified.
    - ``LanguageSource``: REQUEST when the caller set ``languageCode``, which wins
      and is not checked against the settings; else CONFIGURATION.

    Raises:
        ValidationError: the settings combine options an upload cannot use.
    """
    if requested_language_code:
        return {"LanguageCode": requested_language_code, "LanguageSource": "REQUEST"}
    settings = _transcription_settings()
    problem = upload_options_problem(settings)
    if problem:
        raise ValidationError(
            "The Amazon Transcribe settings on the Configuration page cannot be used "
            f"for an upload: {problem}"
        )
    language_code = str(settings["languageCode"]).strip()
    if language_code in IDENTIFY_MODES:
        return {
            "LanguageIdentification": language_code,
            "LanguageOptions": language_options(settings["languageOptions"]),
            "LanguageSource": "CONFIGURATION",
        }
    return {"LanguageCode": language_code, "LanguageSource": "CONFIGURATION"}


def _applied_language(language: dict) -> str:
    """The language the response announces: a language code or an identify mode."""
    return language.get("LanguageCode") or language["LanguageIdentification"]


def _slugify(value: str, fallback: str = "meeting") -> str:
    """Produce an S3-key-safe slug."""
    if not value:
        return fallback
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-_.")
    return slug[:64] or fallback


def _split_media_extension(base: str) -> tuple[str, str | None]:
    """Split ``base`` into a name and a supported media format. Only an extension
    that names one (media_types.EXTENSION_MEDIA_FORMATS, in any case: a format's
    own, or ``mov`` for mp4) counts; anything else after the last dot
    ("Weekly 1.5 sync", "notes.txt") stays part of the name."""
    if "." in base:
        stem, ext = base.rsplit(".", 1)
        media_format = media_types.media_format_for_extension(ext)
        if media_format:
            return stem, media_format
    return base, None


def _media_format(filename: str, content_type: str) -> str | None:
    """The upload's media format: the file name's extension when it is a
    supported one, else the format the content type names. Every accepted
    content type names one, so an accepted upload always has a format."""
    _, ext = _split_media_extension(os.path.basename(filename or ""))
    if ext:
        return ext
    return media_types.media_format_for(content_type)


#: The answer to an upload whose type is not one of the supported media types.
UNSUPPORTED_TYPE_MESSAGE = (
    "This file type is not supported. Upload a wav, mp3, m4a, mp4, mov, flac, ogg, amr "
    "or webm file (contentType must be one of the supported media types)."
)

#: A media type in the audio or video family, without parameters or spaces.
_MEDIA_FAMILY_TYPE = re.compile(r"(audio|video)/[a-z0-9][a-z0-9.+-]*")


def _accepted_content_type(requested_type: str, filename: str) -> str:
    """The content type the upload is signed for and the response returns.

    A listed media type is accepted as itself, without parameters. Browsers
    report some files under other types, so an ``audio/`` or ``video/`` type
    for a file whose name ends in a supported format is accepted as that
    format's usual type. Anything else raises ValidationError.
    """
    content_type = media_types.base_content_type(requested_type)
    if content_type in CONTENT_TYPE_MEDIA_FORMATS:
        return content_type
    _, ext = _split_media_extension(os.path.basename(filename))
    if ext and _MEDIA_FAMILY_TYPE.fullmatch(content_type):
        return media_types.FORMAT_CONTENT_TYPES[ext]
    raise ValidationError(UNSUPPORTED_TYPE_MESSAGE)


def _sanitize_filename(name: str, media_format: str | None) -> str:
    """Strip any path components the browser may have included and restrict the
    name to a conservative character set, then end it with ``media_format`` as
    the extension. The extension is never derived from what is left of the name
    after the restriction, so a name the set cannot carry (one in a non-Latin
    script, say) loses the name, not the format: ``recording.<format>``."""
    stem, _ = _split_media_extension(os.path.basename(name or ""))
    ext = f".{media_format}" if media_format else ""
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).lstrip("._").rstrip(".") or "recording"
    return stem[: 128 - len(ext)] + ext


def _get_username(event: dict) -> str:
    identity = event.get("identity") or {}
    username = identity.get("username") or identity.get("sub")
    if not username:
        raise ValidationError("Caller identity is missing — Cognito auth required.")
    return username


def _get_user_groups(event: dict) -> list:
    identity = event.get("identity") or {}
    return list(identity.get("groups") or [])


def _check_meeting_date_time(value: object) -> None:
    """Accept an ISO-8601 meetingDateTime from 1970-01-01T00:00:00Z up to
    MEETING_TIME_MAX_AHEAD past now; raise ValidationError otherwise.

    The value becomes the meeting's CreatedAt, which the meeting list is
    ordered and queried by. A time without an offset is read as UTC.
    """
    if not isinstance(value, str):
        raise ValidationError("meetingDateTime must be an ISO-8601 timestamp")
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as err:
        raise ValidationError("meetingDateTime must be an ISO-8601 timestamp") from err
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    latest = datetime.now(timezone.utc) + MEETING_TIME_MAX_AHEAD
    if when < MEETING_TIME_EARLIEST or when > latest:
        raise ValidationError(
            "meetingDateTime must be between 1970-01-01T00:00:00Z and one day from now"
        )


def _parse_and_validate_input(arguments: dict) -> dict:
    """Return a normalized dict of safe input values. Raise ValidationError on
    anything malformed."""
    raw = arguments.get("input") or {}

    meeting_topic = (raw.get("meetingTopic") or "").strip()
    if not meeting_topic:
        raise ValidationError("meetingTopic is required")
    if len(meeting_topic) > 200:
        raise ValidationError("meetingTopic must be 200 characters or fewer")

    # localSpeakerName and remoteSpeakerName are the documented names; agentId
    # and fromNumber are their older names, still accepted.
    agent_id = (raw.get("localSpeakerName") or "").strip() or (raw.get("agentId") or "").strip()
    if not agent_id:
        raise ValidationError("localSpeakerName (or agentId) is required")
    if len(agent_id) > 200:
        raise ValidationError("localSpeakerName (or agentId) must be 200 characters or fewer")

    # The name the transcript shows for the other participants when none is given:
    # the placeholder the UI and the WebSocket server use.
    from_number = (
        (raw.get("remoteSpeakerName") or "").strip()
        or (raw.get("fromNumber") or "").strip()
        or "Other Participant"
    )
    to_number = (raw.get("toNumber") or "").strip() or "System"

    requested_type = raw.get("contentType")
    if not isinstance(requested_type, str) or not requested_type.strip():
        raise ValidationError("contentType is required")
    content_type = _accepted_content_type(requested_type, raw.get("filename") or "")

    media_format = _media_format(raw.get("filename") or "", content_type)
    filename = _sanitize_filename(raw.get("filename") or "", media_format)
    if not filename:
        raise ValidationError("filename is required")

    file_size = raw.get("fileSize")
    if file_size is not None:
        try:
            file_size = int(file_size)
        except (TypeError, ValueError) as err:
            raise ValidationError("fileSize must be an integer") from err
        if file_size <= 0:
            raise ValidationError("fileSize must be positive")
        if file_size > MAX_FILE_BYTES:
            raise ValidationError(f"fileSize exceeds the {MAX_FILE_BYTES} byte limit")

    enable_diarization = bool(raw.get("enableDiarization"))
    max_speakers = raw.get("maxSpeakers")
    if max_speakers is None:
        max_speakers = 4
    try:
        max_speakers = int(max_speakers)
    except (TypeError, ValueError) as err:
        raise ValidationError("maxSpeakers must be an integer") from err
    if not (MIN_SPEAKERS <= max_speakers <= MAX_SPEAKERS):
        raise ValidationError(f"maxSpeakers must be between {MIN_SPEAKERS} and {MAX_SPEAKERS}")

    meeting_date_time = raw.get("meetingDateTime")
    if meeting_date_time:
        _check_meeting_date_time(meeting_date_time)

    language_code = (raw.get("languageCode") or "").strip() or None
    if language_code and language_code not in BATCH_LANGUAGE_CODES:
        raise ValidationError(
            f"languageCode {language_code[:20]!r} is not a language Amazon Transcribe can "
            "transcribe a recording in (for example en-US)"
        )

    if (raw.get("callId") or "").strip():
        # The meeting's id is always chosen here (_build_call_id) and returned
        # as callId; a value in the request is not used.
        logger.info("The request's callId is not used; the upload gets an id of its own")

    return {
        "meetingTopic": meeting_topic,
        "agentId": agent_id,
        "fromNumber": from_number,
        "toNumber": to_number,
        "filename": filename,
        "contentType": content_type,
        "mediaFormat": media_format,
        "fileSize": file_size,
        "enableDiarization": enable_diarization,
        "maxSpeakers": max_speakers,
        "meetingDateTime": meeting_date_time,
        "languageCode": language_code,
    }


def _build_call_id(meeting_topic: str) -> str:
    """A new meeting id: the topic's slug, the UTC time and a random suffix.

    Always made here, never taken from the request, so an upload's id names
    only the meeting this request creates.
    """
    slug = _slugify(meeting_topic)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    short = uuid.uuid4().hex[:8]
    return f"{slug}-{stamp}-{short}"


def _build_object_key(call_id: str, filename: str) -> str:
    return f"{UPLOADS_PENDING_PREFIX}{call_id}/{filename}"


def _generate_presigned_put_url(object_key: str, content_type: str) -> str:
    params = {
        "Bucket": S3_BUCKET_NAME,
        "Key": object_key,
        "ContentType": content_type,
    }
    try:
        return s3_client.generate_presigned_url(
            "put_object",
            Params=params,
            ExpiresIn=UPLOAD_URL_TTL_SECONDS,
            HttpMethod="PUT",
        )
    except ClientError as err:
        logger.error("Failed to generate presigned URL: %s", err)
        raise


def _write_upload_job(
    call_id: str,
    owner: str,
    groups: list,
    normalized: dict,
    object_key: str,
    language: dict,
) -> bool:
    """Persist the upload-job metadata so downstream Lambdas can look it up.

    Uses the existing EventSourcing DynamoDB table with a dedicated PK/SK
    namespace (``uj#<callId>``) so it never collides with meeting records
    (``c#...``) or meeting-list shards (``cls#...``). Returns False, writing
    nothing, when a row for ``call_id`` already exists.
    """
    now = datetime.now(timezone.utc)
    expires_at = int((now + timedelta(days=UPLOAD_JOB_TTL_DAYS)).timestamp())
    pk = f"uj#{call_id}"

    item = {
        "PK": pk,
        "SK": pk,
        "RecordType": "UploadJob",
        "CallId": call_id,
        "Status": "PENDING_UPLOAD",
        "Owner": owner,
        "OwnerGroups": groups,
        "MeetingTopic": normalized["meetingTopic"],
        "AgentId": normalized["agentId"],
        "FromNumber": normalized["fromNumber"],
        "ToNumber": normalized["toNumber"],
        "Filename": normalized["filename"],
        "ContentType": normalized["contentType"],
        # Always one of SUPPORTED_MEDIA_FORMATS: every accepted content type
        # names one. Stage 3 names the promoted recording after it.
        "MediaFormat": normalized.get("mediaFormat"),
        "FileSize": normalized.get("fileSize"),
        "EnableDiarization": normalized["enableDiarization"],
        "MaxSpeakers": normalized["maxSpeakers"],
        # The language as decided when the upload started, so a settings change
        # saved during the upload does not change it.
        "LanguageCode": language.get("LanguageCode"),
        "LanguageIdentification": language.get("LanguageIdentification"),
        "LanguageOptions": language.get("LanguageOptions"),
        "LanguageSource": language.get("LanguageSource"),
        "MeetingDateTime": normalized.get("meetingDateTime"),
        "PendingObjectBucket": S3_BUCKET_NAME,
        "PendingObjectKey": object_key,
        "CreatedAt": now.isoformat(),
        "UpdatedAt": now.isoformat(),
        "ExpiresAfter": expires_at,
    }
    # DynamoDB disallows None values.
    item = {k: v for k, v in item.items() if v is not None}

    try:
        job_table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        logger.error("Failed to write UploadJob row: %s", err)
        raise
    return True


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
def lambda_handler(event, context):  # noqa: ARG001
    """AppSync direct-Lambda resolver invocation.

    Expected event shape (from the pass-through APPSYNC_JS resolver in
    ``createUploadMeeting.js``):

    .. code-block:: json

        {
          "arguments": { "input": { ... } },
          "identity":  { "username": "...", "sub": "...", "groups": [...] },
          "info":      { "fieldName": "createUploadMeeting", ... }
        }
    """
    logger.debug("Event: %s", json.dumps(event, default=str))

    field_name = (event.get("info") or {}).get("fieldName")
    if field_name != "createUploadMeeting":
        raise ValidationError(f"Unexpected fieldName: {field_name}")

    try:
        owner = _get_username(event)
        groups = _get_user_groups(event)
        normalized = _parse_and_validate_input(event.get("arguments") or {})
        language = _transcription_language(normalized["languageCode"])
    except ValidationError as err:
        logger.warning("Validation error: %s", err)
        raise
    if _uploads_refused():
        logger.info("Upload refused for %s: Meeting Consent refuses uploaded recordings", owner)
        raise UploadRefusedError(UPLOAD_REFUSED_MESSAGE)

    # A new id for each attempt: one already in use (which the random suffix
    # makes all but impossible) is never reused, and the caller is not told.
    for _attempt in range(CALL_ID_ATTEMPTS):
        call_id = _build_call_id(normalized["meetingTopic"])
        object_key = _build_object_key(call_id, normalized["filename"])
        if _write_upload_job(call_id, owner, groups, normalized, object_key, language):
            break
        logger.warning("Upload job id %s is already in use; making another", call_id)
    else:
        raise ValidationError(UPLOAD_NOT_STARTED)
    upload_url = _generate_presigned_put_url(object_key, normalized["contentType"])

    result = {
        "callId": call_id,
        "uploadUrl": upload_url,
        "uploadBucket": S3_BUCKET_NAME,
        "uploadKey": object_key,
        "contentType": normalized["contentType"],
        "expiresInSeconds": UPLOAD_URL_TTL_SECONDS,
        "transcriptionLanguage": _applied_language(language),
    }
    logger.info(
        "Created upload job callId=%s owner=%s key=%s diarize=%s maxSpeakers=%s language=%s (%s)",
        call_id,
        owner,
        object_key,
        normalized["enableDiarization"],
        normalized["maxSpeakers"],
        result["transcriptionLanguage"],
        language["LanguageSource"],
    )
    return result
