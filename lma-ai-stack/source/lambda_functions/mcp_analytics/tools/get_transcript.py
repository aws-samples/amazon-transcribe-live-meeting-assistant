# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
Tool 2: get_meeting_transcript

``format: text`` and ``format: srt`` return the whole transcript from its file
in S3, with speaker attribution. ``format: json`` returns it page by page, as
segments read from the EventSourcing table, with a ``nextToken`` to read on
from, so it can be read while the meeting runs (tools/transcript_pages.py).
"""

import json
import logging
import os
import re
from typing import Any, Dict, Optional

import boto3

from tools.url_helper import get_meeting_url

logger = logging.getLogger()


def execute(  # pylint: disable=too-many-arguments,redefined-builtin
    meeting_id: str,
    format: str = "text",
    user_id: str = None,
    is_admin: bool = False,
    next_token: Any = None,
    max_segments: Any = None,
    include_assistant: bool = False,
) -> Dict[str, Any]:
    """
    Retrieve full meeting transcript from S3.
    Enforces user-based access control.

    Args:
        meeting_id: Meeting ID (CallId)
        format: Output format - 'json', 'text', or 'srt'
        user_id: User ID for access control
        is_admin: Whether user is admin

    Returns:
        Dict with transcript in requested format
    """
    if not meeting_id:
        raise ValueError("Meeting ID is required")

    if format == "json":
        # Imported here: this module's own tests load it without the package.
        # pylint: disable=import-outside-toplevel
        from tools import transcript_pages
        from tools.access import Caller

        answer = transcript_pages.execute(
            Caller(user_id=user_id or "", is_admin=bool(is_admin)),
            meeting_id,
            next_token=next_token,
            max_segments=max_segments,
            include_assistant=include_assistant,
        )
        answer["meetingUrl"] = get_meeting_url(answer["meetingId"])
        return answer

    # Check permissions
    if not can_access_meeting(meeting_id, user_id, is_admin):
        raise PermissionError(f"Access denied to meeting {meeting_id}")

    document = read_transcript_document(meeting_id)
    if document is None:
        raise ValueError(f"Transcript not found for meeting {meeting_id}")
    transcript_data = {"text": document}

    # Format based on requested format
    if format == "text":
        result = {
            "meetingId": meeting_id,
            "format": "text",
            "transcript": format_as_text(transcript_data),
        }
    elif format == "srt":
        result = {
            "meetingId": meeting_id,
            "format": "srt",
            "transcript": format_as_srt(transcript_data),
        }
    else:
        raise ValueError(f"Invalid format: {format}. Must be 'json', 'text', or 'srt'")

    result["meetingUrl"] = get_meeting_url(meeting_id)
    return result


def posixify_filename(filename: str) -> str:
    """The file name the summary step gives a meeting's documents (bedrock_summary_lambda)."""
    posix_filename = re.sub(r"[^a-zA-Z0-9_.]", "_", filename)
    posix_filename = re.sub(r"^_+", "", posix_filename)
    return re.sub(r"_+$", "", posix_filename)


def _document_call_id(s3: Any, bucket: str, key: str) -> Optional[str]:
    """The CallId the summary step recorded in a document's ``.metadata.json``, or None."""
    try:
        body = s3.get_object(Bucket=bucket, Key=f"{key}.metadata.json")["Body"].read()
        attributes = json.loads(body).get("metadataAttributes") or {}
    except Exception as e:  # noqa: BLE001 - absent, unreadable or not JSON
        logger.info("No readable metadata for %s: %s", key, e)
        return None
    call_id = attributes.get("CallId")
    return call_id if isinstance(call_id, str) else None


def read_transcript_document(meeting_id: str) -> Optional[str]:
    """The text of the meeting's transcript document, or None when it has none.

    The summary step stores the document as ``<prefix><name>-TRANSCRIPT.txt``,
    where ``name`` is the meeting id turned into a file name, and records the
    meeting's id as it is in the ``.metadata.json`` beside it. Two meeting ids
    can make the same file name, so the document is returned only when its
    metadata names exactly ``meeting_id``, the meeting the caller was allowed
    to read.
    """
    s3 = boto3.client("s3")
    bucket = os.environ.get("RECORDINGS_BUCKET")
    prefix = os.environ.get("TRANSCRIPT_PREFIX", "lma-transcripts/")
    key = f"{prefix}{posixify_filename(meeting_id)}-TRANSCRIPT.txt"
    if _document_call_id(s3, bucket, key) != meeting_id:
        logger.info("No transcript document recorded for this meeting at %s", key)
        return None
    try:
        return s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("Error reading %s: %s", key, e)
        return None


def can_access_meeting(meeting_id: str, user_id: str, is_admin: bool) -> bool:
    """
    Check if user has permission to access meeting: getCall's rule -- an
    Admin, the meeting's owner, or a user it is shared with (tools/access.py).
    """
    if is_admin:
        return True

    # Query DynamoDB to check ownership
    dynamodb = boto3.resource("dynamodb")
    table_name = os.environ.get("CALLS_TABLE")
    table = dynamodb.Table(table_name)

    try:
        response = table.get_item(Key={"PK": f"c#{meeting_id}", "SK": f"c#{meeting_id}"})

        meeting = response.get("Item", {})
        # Imported here: this module's own tests load it without the package.
        from tools.access import Caller, can_read  # pylint: disable=import-outside-toplevel

        return can_read(meeting, Caller(user_id=user_id or ""))

    except Exception as e:
        logger.error(f"Error checking meeting access: {e}")
        return False


def format_as_text(transcript_data: Dict[str, Any]) -> str:
    """
    Format transcript as readable text with speaker attribution.

    Handles two formats:
    1. Plain text (already formatted): {'text': 'Speaker: content...'}
    2. JSON segments: {'segments': [...]}
    """
    # If already plain text, return as-is
    if "text" in transcript_data and isinstance(transcript_data["text"], str):
        return transcript_data["text"]

    # Otherwise format from segments
    lines = []
    segments = transcript_data.get("segments", transcript_data.get("Segments", []))

    for segment in segments:
        # Handle different transcript formats
        speaker = segment.get("SegmentSpeaker", segment.get("speaker", "Unknown"))
        text = segment.get("SegmentText", segment.get("text", ""))

        # Format timestamp
        start_time = segment.get("SegmentStartTime", segment.get("startTime", 0))
        timestamp = format_timestamp(start_time)

        lines.append(f"[{timestamp}] {speaker}: {text}")

    return "\n".join(lines)


def format_as_srt(transcript_data: Dict[str, Any]) -> str:
    """
    Format transcript as SRT subtitle format.

    Format:
    1
    00:00:00,000 --> 00:00:05,000
    Speaker: Text
    """
    lines = []
    segments = transcript_data.get("segments", transcript_data.get("Segments", []))

    for i, segment in enumerate(segments, 1):
        speaker = segment.get("SegmentSpeaker", segment.get("speaker", "Unknown"))
        text = segment.get("SegmentText", segment.get("text", ""))
        start_time = segment.get("SegmentStartTime", segment.get("startTime", 0))
        end_time = segment.get("SegmentEndTime", segment.get("endTime", start_time + 5))

        # SRT format
        lines.append(str(i))
        lines.append(f"{format_srt_timestamp(start_time)} --> {format_srt_timestamp(end_time)}")
        lines.append(f"{speaker}: {text}")
        lines.append("")  # Blank line between subtitles

    return "\n".join(lines)


def format_timestamp(seconds: float) -> str:
    """Format seconds as HH:MM:SS"""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as SRT timestamp: HH:MM:SS,mmm"""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds % 1) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
