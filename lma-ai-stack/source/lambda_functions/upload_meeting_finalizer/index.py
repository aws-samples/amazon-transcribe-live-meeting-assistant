# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
Upload Meeting Finalizer — Stage 3 of the upload pipeline.

Triggered by an EventBridge rule on ``Transcribe Job State Change`` events for
jobs in the ``COMPLETED`` (or ``FAILED``) states. Only reacts to jobs tagged
with ``lma:source=upload_meeting_processor`` (set by Stage 2) so it ignores any
other Transcribe traffic in the account.

When a job completes successfully the finalizer:

1. Looks up the UploadJob row ``uj#<callId>``.
2. Downloads the transcript JSON written by Amazon Transcribe to
   ``s3://<bucket>/lma-transcripts/<callId>.transcribe.json``.
3. For each utterance in ``results.audio_segments[]`` (or falls back to building
   them from ``results.items[]`` if Transcribe's preferred representation isn't
   present) emits an ``ADD_TRANSCRIPT_SEGMENT`` event onto ``CallDataStream``
   with the shape the existing ``call_event_processor`` expects from the live
   websocket transcriber. Every segment is on the ``REMOTE`` channel: an
   uploaded recording has no local microphone. With diarization
   (``ShowSpeakerLabels=True``) the utterance's Speaker label is ``spk_N``, so
   the UI can still show distinct speakers.
4. Copies the media file from ``lma-uploads-pending/<callId>/...`` to
   ``lma-audio-recordings/<callId>.<format>`` (matching the filename LMA's player
   expects), with the format Stage 1 validated and that format's content type
   as its only metadata, and removes the pending copy.
5. Emits ``ADD_S3_RECORDING_URL`` pointing at the promoted file, then ``END``
   so the existing summary orchestrator fires Bedrock and the meeting status
   flips to ``ENDED`` in the UI.
6. Updates the UploadJob row to ``COMPLETED`` (or ``FAILED`` on the error
   branch, with the reason from Transcribe).

If the Transcribe job FAILED, or its transcript cannot be read, this function
emits ``END`` so the meeting moves out of the "in progress" state in the UI,
with a ``FailureReason`` that the meeting page shows: a short sentence chosen by
``lma_upload_failures``, never the service's own text. The UploadJob row is
marked ``FAILED`` with the service's text as ``ErrorMessage`` beside it.
"""

from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.exceptions import ClientError

# pylint: disable=import-error
from lma_channels import REMOTE  # configuration layer
from lma_media_types import SUPPORTED_MEDIA_FORMATS, stored_content_type  # configuration layer
from lma_metering import MeteringWriter  # configuration layer
from lma_upload_failures import TRANSCRIPT_UNREADABLE, job_failure_reason  # configuration layer

# pylint: enable=import-error

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
EVENT_SOURCING_TABLE = os.environ["EVENT_SOURCING_TABLE"]
CALL_DATA_STREAM_NAME = os.environ["CALL_DATA_STREAM_NAME"]
S3_BUCKET_NAME = os.environ["S3_BUCKET_NAME"]
UPLOADS_PENDING_PREFIX = os.environ.get("UPLOADS_PENDING_PREFIX", "lma-uploads-pending/")
RECORDINGS_PREFIX = os.environ.get("RECORDINGS_PREFIX", "lma-audio-recordings/")
TRANSCRIPTS_PREFIX = os.environ.get("TRANSCRIPTS_PREFIX", "lma-transcripts/")
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")

# ---------------------------------------------------------------------------
# Logging / clients
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

ddb = boto3.resource("dynamodb")
job_table = ddb.Table(EVENT_SOURCING_TABLE)
kinesis_client = boto3.client("kinesis", region_name=AWS_REGION)
transcribe_client = boto3.client("transcribe", region_name=AWS_REGION)
s3_client = boto3.client("s3", region_name=AWS_REGION)

# The batch job's seconds, for the meeting cost estimate. Inert when
# METERING_TABLE_NAME is unset.
METERING = MeteringWriter(source="upload-meeting-finalizer")

#: Amazon Transcribe batch bills at least this many seconds per job.
BATCH_MINIMUM_SECONDS = 15


def transcribed_seconds(transcript_json: dict) -> float:
    """How far into the media the transcript reaches: the last item's end time.

    The job's own media duration is not in the transcript or the job record, so
    this is the closest figure to hand. It stops at the last word, so trailing
    silence -- which is billed -- is not counted, and the estimate says so.
    """
    items = (transcript_json.get("results") or {}).get("items") or []
    end = 0.0
    for item in items:
        try:
            end = max(end, float(item.get("end_time") or 0.0))
        except (TypeError, ValueError):
            continue
    return end


def meter_batch_job(call_id: str, transcript_json: dict) -> None:
    seconds = transcribed_seconds(transcript_json)
    METERING.record(
        call_id,
        "Transcription",
        "transcribe/batch",
        {"seconds": max(BATCH_MINIMUM_SECONDS, math.ceil(seconds)), "requests": 1},
        details={
            "engine": "amazon-transcribe-batch",
            "duration": "to the last transcribed word",
            "minimum": f"{BATCH_MINIMUM_SECONDS}s per job",
        },
    )


#: The LanguageIdentification Stage 1 records for single-language identification.
SINGLE_LANGUAGE_IDENTIFICATION = "identify-language"


def identified_language(job: dict, transcription_job: dict) -> str | None:
    """The one language Transcribe identified for the whole recording, or None.

    Only single-language identification names one language for the whole job
    (``TranscriptionJob.LanguageCode``), and its output names none per word, so
    every segment is given it. Multiple-language identification names a language
    per word, which ``_segment_language`` reads for each segment. None for an
    upload that named its language: the meeting's TranscriptionLanguage already
    says which, as for a streaming meeting in a fixed language.
    """
    if (job.get("LanguageIdentification") or "").strip() != SINGLE_LANGUAGE_IDENTIFICATION:
        return None
    return _language(transcription_job.get("LanguageCode"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_upload_job(call_id: str) -> dict | None:
    pk = f"uj#{call_id}"
    resp = job_table.get_item(Key={"PK": pk, "SK": pk}, ConsistentRead=True)
    return resp.get("Item")


def _mark_job(call_id: str, status: str, extra: dict | None = None) -> None:
    """Mirror of the processor's marker helper (best-effort, doesn't raise)."""
    pk = f"uj#{call_id}"
    set_parts = ["#status = :status", "UpdatedAt = :now"]
    expression_names: dict[str, str] = {"#status": "Status"}
    expression_values: dict[str, Any] = {":status": status, ":now": _now_iso()}
    if extra:
        for i, (key, value) in enumerate(extra.items()):
            placeholder = f"#k{i}"
            valuekey = f":v{i}"
            set_parts.append(f"{placeholder} = {valuekey}")
            expression_names[placeholder] = key
            expression_values[valuekey] = value
    try:
        job_table.update_item(
            Key={"PK": pk, "SK": pk},
            UpdateExpression="SET " + ", ".join(set_parts),
            ExpressionAttributeNames=expression_names,
            ExpressionAttributeValues=expression_values,
        )
    except ClientError as err:
        logger.error("DDB update_item failed for uj#%s: %s", call_id, err)


def _put_kinesis(partition_key: str, payload: dict) -> None:
    kinesis_client.put_record(
        StreamName=CALL_DATA_STREAM_NAME,
        PartitionKey=partition_key,
        Data=json.dumps(payload, default=str).encode("utf-8"),
    )


def _fetch_transcript_json(bucket: str, key: str) -> dict:
    """Read the Transcribe output JSON from S3 (written to our predictable
    path because the Stage 2 processor set OutputBucketName + OutputKey)."""
    resp = s3_client.get_object(Bucket=bucket, Key=key)
    return json.loads(resp["Body"].read())


def _build_segments(
    transcript_json: dict,
    enable_diarization: bool,
    job_language: str | None = None,
) -> list[dict]:
    """Turn a Transcribe output JSON into a list of segment dicts in the shape
    ``call_event_processor`` consumes.

    Prefers ``results.audio_segments[]``, which Transcribe produces as
    sentence-like chunks. With diarization enabled each chunk carries a
    ``speaker_label`` (e.g. ``spk_0``). Falls back to a single glued segment
    from ``results.transcripts[]`` if ``audio_segments`` is absent.

    ``job_language`` is the language single-language identification found for
    the whole recording; a segment whose output names no language of its own
    is given it as ``LanguageCode``.
    """
    results = transcript_json.get("results") or {}
    audio_segments = results.get("audio_segments") or []

    if not audio_segments:
        transcripts = results.get("transcripts") or []
        text = " ".join(t.get("transcript", "") for t in transcripts).strip()
        if not text:
            return []
        segment = {
            "SegmentId": "seg-0",
            "Transcript": text,
            "StartTime": 0.0,
            "EndTime": 0.0,
            "Speaker": "spk_0",
        }
        if job_language:
            segment["LanguageCode"] = job_language
        return [segment]

    items_by_id = _items_by_id(results)
    segments = []
    for i, seg in enumerate(audio_segments):
        transcript = (seg.get("transcript") or "").strip()
        if not transcript:
            continue
        try:
            start = float(seg.get("start_time") or 0.0)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = float(seg.get("end_time") or 0.0)
        except (TypeError, ValueError):
            end = 0.0
        speaker_label = seg.get("speaker_label") or "spk_0"
        segment = {
            "SegmentId": f"seg-{i:05d}",
            "Transcript": transcript,
            "StartTime": start,
            "EndTime": end,
            "Speaker": speaker_label,
        }
        language_code = _segment_language(seg, items_by_id) or job_language
        if language_code:
            segment["LanguageCode"] = language_code
        segments.append(segment)
    return segments


def _language(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _items_by_id(results: dict) -> dict:
    """The transcript's words keyed by id, for the ones that name a language."""
    return {
        item.get("id"): code
        for item in results.get("items") or []
        if isinstance(item, dict) and (code := _language(item.get("language_code")))
    }


def _segment_language(seg: dict, items_by_id: dict) -> str | None:
    """The language Transcribe identified for one utterance, or None.

    Only a job run with multiple-language identification names a language per
    word (``results.items[].language_code``); an utterance (``audio_segments``)
    lists the ids of its words, and takes the language most of them are in. A
    ``language_code`` on the utterance itself is used first. A job run in a
    fixed language or with single-language identification names none here; for
    single-language identification the caller gives the segment the job's
    identified language instead, and in a fixed language it carries none.
    """
    own = _language(seg.get("language_code"))
    if own:
        return own
    counts: dict[str, int] = {}
    for item_id in seg.get("items") or []:
        code = items_by_id.get(item_id)
        if code:
            counts[code] = counts.get(code, 0) + 1
    if not counts:
        return None
    # The most frequent; ties go to the language heard first in the utterance.
    return max(counts, key=lambda code: counts[code])


def _promoted_format(job: dict, pending_key: str) -> str:
    """The format the promoted recording is named and stored as: the one Stage 1
    recorded on the row, else the pending key's extension when it is a
    supported format, else ``bin`` (stored as ``application/octet-stream``).
    A row without a format is one Stage 1 wrote before every accepted upload
    had one: before it recorded the format, or for a type that named none."""
    recorded = str(job.get("MediaFormat") or "").strip().lower()
    if recorded in SUPPORTED_MEDIA_FORMATS:
        return recorded
    name = pending_key.rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext if ext in SUPPORTED_MEDIA_FORMATS else "bin"


def _promote_media_file(
    bucket: str, pending_key: str, call_id: str, job: dict | None = None
) -> tuple[str, str]:
    """Copy the uploaded media from ``lma-uploads-pending/...`` to
    ``lma-audio-recordings/<callId>.<format>`` and delete the pending copy.

    The extension is the upload's validated media format (``_promoted_format``),
    and the copy is stored with that format's content type and no other
    metadata: the object's metadata is replaced, not copied.

    Returns (new_key, new_s3_url).
    """
    job = job or {}
    media_format = _promoted_format(job, pending_key)
    new_key = f"{RECORDINGS_PREFIX}{call_id}.{media_format}"
    content_type = stored_content_type(media_format, job.get("ContentType"))

    logger.info("Copying s3://%s/%s → s3://%s/%s", bucket, pending_key, bucket, new_key)
    s3_client.copy_object(
        Bucket=bucket,
        CopySource={"Bucket": bucket, "Key": pending_key},
        Key=new_key,
        MetadataDirective="REPLACE",
        ContentType=content_type,
    )
    # Best effort: if the delete fails, the 7-day lifecycle rule cleans up.
    try:
        s3_client.delete_object(Bucket=bucket, Key=pending_key)
    except ClientError as err:
        logger.warning("Could not delete pending object %s: %s", pending_key, err)

    return new_key, f"s3://{bucket}/{new_key}"


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
def lambda_handler(event, context):  # noqa: ARG001
    """EventBridge handler for `Transcribe Job State Change`.

    The event shape:

    {
      "source": "aws.transcribe",
      "detail-type": "Transcribe Job State Change",
      "detail": {
        "TranscriptionJobName": "<callId>",
        "TranscriptionJobStatus": "COMPLETED" | "FAILED",
        "FailureReason": "..."      # only on FAILED
      }
    }
    """
    logger.info("event=%s", json.dumps(event, default=str))

    detail = event.get("detail") or {}
    job_name = detail.get("TranscriptionJobName")
    job_status = detail.get("TranscriptionJobStatus")
    failure_reason = detail.get("FailureReason")
    if not job_name or not job_status:
        logger.warning("Missing TranscriptionJobName or status — nothing to do")
        return {"ok": False, "reason": "missing fields"}

    # Only handle jobs Stage 2 started (tagged lma:source=upload_meeting_processor).
    try:
        resp = transcribe_client.get_transcription_job(TranscriptionJobName=job_name)
    except ClientError as err:
        logger.warning("get_transcription_job(%s) failed: %s", job_name, err)
        return {"ok": False, "reason": str(err)}

    tj = resp["TranscriptionJob"]
    tags = tj.get("Tags") or []
    is_ours = any(
        t.get("Key") == "lma:source" and t.get("Value") == "upload_meeting_processor" for t in tags
    )
    if not is_ours:
        logger.info(
            "Job %s is not from upload_meeting_processor (tags=%s) — skipping",
            job_name,
            tags,
        )
        return {"ok": True, "skipped": "not-ours"}

    call_id = job_name  # Stage 2 sets TranscriptionJobName == CallId.

    job = _get_upload_job(call_id)
    if not job:
        logger.warning("No UploadJob row uj#%s — skipping", call_id)
        return {"ok": True, "skipped": "no-job-row"}

    bucket = job.get("PendingObjectBucket") or S3_BUCKET_NAME
    pending_key = job.get("PendingObjectKey")
    enable_diarization = bool(job.get("EnableDiarization"))

    # --- FAILED branch: surface the failure, emit END so UI moves on ---
    if job_status == "FAILED":
        logger.error("Transcribe job %s FAILED: %s", job_name, failure_reason)
        user_reason = job_failure_reason(failure_reason)
        _mark_job(
            call_id,
            "FAILED",
            extra={
                "ErrorMessage": (failure_reason or "Transcribe job failed")[:1024],
                "FailureReason": user_reason,
            },
        )
        _emit_end_event(job, call_id, failure_reason=user_reason)
        return {"ok": False, "reason": failure_reason or "FAILED"}

    if job_status != "COMPLETED":
        logger.info("Ignoring intermediate status %s for %s", job_status, job_name)
        return {"ok": True, "ignored": job_status}

    # --- COMPLETED branch: happy path ---
    transcript_key = f"{TRANSCRIPTS_PREFIX}{call_id}.transcribe.json"
    try:
        transcript_json = _fetch_transcript_json(bucket, transcript_key)
    except ClientError as err:
        logger.exception("Could not read transcript JSON: %s", err)
        _mark_job(
            call_id,
            "FAILED",
            extra={
                "ErrorMessage": f"Could not read transcript JSON: {err}"[:1024],
                "FailureReason": TRANSCRIPT_UNREADABLE,
            },
        )
        _emit_end_event(job, call_id, failure_reason=TRANSCRIPT_UNREADABLE)
        return {"ok": False, "reason": str(err)}

    # The meeting's TranscriptionLanguage stays the identify mode START recorded;
    # the languages heard reach its DetectedLanguages through each segment's
    # LanguageCode, as they do for a streaming meeting.
    language = identified_language(job, tj)
    if language:
        logger.info("Transcribe identified %s for %s", language, call_id)
    segments = _build_segments(transcript_json, enable_diarization, language)
    logger.info("Emitting %d transcript segment(s) for %s", len(segments), call_id)
    meter_batch_job(call_id, transcript_json)

    now = _now_iso()
    for seg in segments:
        event_record = {
            "EventType": "ADD_TRANSCRIPT_SEGMENT",
            "CallId": call_id,
            # An uploaded recording has no local microphone: every speaker is
            # on REMOTE, told apart by the Speaker label when diarized.
            "Channel": REMOTE,
            "SegmentId": seg["SegmentId"],
            "StartTime": seg["StartTime"],
            "EndTime": seg["EndTime"],
            "Transcript": seg["Transcript"],
            "IsPartial": False,  # batch mode only produces final segments.
            "Speaker": seg["Speaker"],
            "CreatedAt": now,
            "UpdatedAt": now,
        }
        if seg.get("LanguageCode"):
            event_record["LanguageCode"] = seg["LanguageCode"]
        _put_kinesis(call_id, event_record)

    # Promote media from pending → audio-recordings and emit the URL.
    recording_s3_url = None
    if pending_key:
        try:
            _, recording_s3_url = _promote_media_file(bucket, pending_key, call_id, job)
        except ClientError as err:
            logger.exception("Could not promote media file: %s", err)

    if recording_s3_url:
        # No UpdatedAt, as in _emit_end_event: the END below can be applied first,
        # and a stamp from here would then be refused on every redelivery.
        _put_kinesis(
            call_id,
            {
                "EventType": "ADD_S3_RECORDING_URL",
                "CallId": call_id,
                "RecordingUrl": recording_s3_url,
                "CreatedAt": _now_iso(),
            },
        )

    # END event — triggers existing summary orchestrator.
    _emit_end_event(job, call_id)

    _mark_job(
        call_id,
        "COMPLETED",
        extra={
            "TranscriptKey": transcript_key,
            "RecordingS3Url": recording_s3_url or "",
            "SegmentCount": len(segments),
        },
    )
    logger.info("Finalized callId=%s with %d segments", call_id, len(segments))
    return {"ok": True, "segments": len(segments), "recordingUrl": recording_s3_url}


def _emit_end_event(job: dict, call_id: str, failure_reason: str | None = None) -> None:
    """Emit an END event on Kinesis. Reuses the same AgentId fallback path as
    the START event so the Owner attribution lines up.

    ``failure_reason``, when the meeting could not be transcribed, is one of
    ``lma_upload_failures``' sentences; it is stored on the meeting record as
    ``FailureReason`` with the ENDED status, and the meeting page shows it.

    NOTE: ``UpdatedAt`` is intentionally omitted. ``updateCall.request.vtl``
    enforces ``existing.UpdatedAt < incoming.UpdatedAt``, and the
    ADD_TRANSCRIPT_SEGMENT events emitted just before END can bump the call
    row's UpdatedAt to a timestamp after anything we could stamp here,
    causing a ``condition failure`` and leaving the meeting "In Progress".
    Omitting the field lets the VTL fall back to ``$util.time.nowISO8601()``
    at resolver execution time, which is guaranteed to be newer than
    anything already persisted.
    """
    owner = job.get("Owner") or job.get("AgentId") or "system@lma.aws"
    now = _now_iso()
    event = {
        "EventType": "END",
        "CallId": call_id,
        "CustomerPhoneNumber": job.get("FromNumber") or "Other Participant",
        "SystemPhoneNumber": job.get("ToNumber") or "System",
        "AgentId": owner,
        "CreatedAt": now,
    }
    if failure_reason:
        event["FailureReason"] = failure_reason
    _put_kinesis(call_id, event)
