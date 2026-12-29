# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
Tool 3: get_meeting_summary
Retrieve AI-generated meeting summary from DynamoDB
"""

import json
import logging
import os
import re
from typing import Any, Dict, Optional

import boto3

from tools.url_helper import get_meeting_url

logger = logging.getLogger()

# A picture of a key frame in a summary, which only the meeting page can show;
# an MCP client gets its alt text (docs/meeting-video.md).
KEYFRAME_IMAGE = re.compile(r"!\[([^\]\n]*)\]\(keyframe:[A-Za-z0-9_-]{1,64}\)")
# A file the chat section lists, which only the meeting page opens; an MCP
# client gets the file's name (docs/transcript-summarization.md). The name is
# Markdown escaped, so it may hold an escaped "]".
ATTACHMENT_LINK = re.compile(r"\[((?:\\.|[^\]\\\n])*)\]\(attachment:[A-Za-z0-9_-]{1,64}\)")


def keyframe_images_as_text(text: Any) -> Any:
    """A summary's key-frame pictures as their alt text, and its listed files as their names."""
    if not isinstance(text, str):
        return text
    text = KEYFRAME_IMAGE.sub(lambda match: f"({match.group(1)})", text)
    return ATTACHMENT_LINK.sub(lambda match: match.group(1), text)


def execute(
    meeting_id: str,
    include_action_items: bool = True,
    include_topics: bool = True,
    user_id: str = None,
    is_admin: bool = False,
) -> Dict[str, Any]:
    """
    Get AI-generated meeting summary from DynamoDB.
    Enforces user-based access control.

    Args:
        meeting_id: Meeting ID (CallId)
        include_action_items: Include action items in response
        include_topics: Include key topics in response
        user_id: User ID for access control
        is_admin: Whether user is admin

    Returns:
        Dict with meeting summary, action items, and topics
    """
    if not meeting_id:
        raise ValueError("Meeting ID is required")

    # Check permissions
    if not can_access_meeting(meeting_id, user_id, is_admin):
        raise PermissionError(f"Access denied to meeting {meeting_id}")

    # Query DynamoDB for meeting data
    dynamodb = boto3.resource("dynamodb")
    table_name = os.environ.get("CALLS_TABLE")
    table = dynamodb.Table(table_name)

    try:
        # Get meeting metadata (LMA stores with PK = SK = "c#{CallId}")
        response = table.get_item(Key={"PK": f"c#{meeting_id}", "SK": f"c#{meeting_id}"})

        meeting = response.get("Item", {})

        if not meeting:
            raise ValueError(f"Meeting {meeting_id} not found")

        # Build response (LMA uses CallSummaryText field)
        result = {
            "meetingId": meeting_id,
            "meetingName": meeting.get("MeetingTopic", meeting.get("CallId", "")),
            "startTime": meeting.get("CreatedAt", ""),
            "endTime": meeting.get("UpdatedAt", ""),
            "duration": meeting.get("TotalConversationDurationMillis", 0)
            / 1000,  # Convert to seconds
            "participants": meeting.get("Participants", []),
            "owner": meeting.get("Owner", meeting.get("AgentId", "")),
            "status": meeting.get("Status", "UNKNOWN"),
            "summary": keyframe_images_as_text(
                meeting.get("CallSummaryText", meeting.get("Summary", "No summary available"))
            ),
        }

        # Add action items if requested
        if include_action_items:
            result["actionItems"] = parse_action_items(meeting)

        # Add topics if requested
        if include_topics:
            result["topics"] = parse_topics(meeting)

        result["meetingUrl"] = get_meeting_url(meeting_id)

        logger.info(f"Retrieved summary for meeting {meeting_id}")
        return result

    except Exception as e:
        logger.error(f"Error retrieving meeting summary: {e}")
        raise ValueError(f"Failed to retrieve summary: {str(e)}")


def can_access_meeting(meeting_id: str, user_id: str, is_admin: bool) -> bool:
    """
    Check if user has permission to access meeting: getCall's rule -- an
    Admin, the meeting's owner, or a user it is shared with (tools/access.py).
    """
    if is_admin:
        return True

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


#: Section titles (a summary section's key, or a heading inside a section) whose
#: list is the meeting's action items, and those whose list is its topics, compared
#: without case or punctuation; a title that ends in one of them ("Discussion
#: Topics") matches too. The shipped templates name ACTIONS and ACTION ITEMS
#: sections, and a "Key Topics" heading in DETAILS.
ACTION_TITLES = frozenset(
    {"actions", "action items", "action item", "next steps", "follow ups", "follow up items"}
)
TOPIC_TITLES = frozenset({"topics", "key topics", "key points", "main topics"})
# A list item: "- x", "* x", "• x", "1. x" or "1) x".
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.+)$")
# A numbered item written as a bold line, as the shipped ACTIONS section writes it:
# "**1. Title**" or "**1.[Title**]". The number is followed by a space or "[", so a
# bold line that starts with a figure ("**1.5 million users**") is not an item.
_BOLD_NUMBERED = re.compile(r"^\s*\*\*\s*\d+\s*[.)](?=\s|\[)\s*\[?(.+?)\]?\s*$")
_MARKDOWN_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_LINE = re.compile(r"^\s*\*\*([^*]+?)\*\*\s*:?\s*$")
_PLAIN_HEADING = re.compile(r"^\s*([A-Za-z][^:*#•]{0,60}):\s*$")


def _title_key(title: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", title.lower()).split())


def _titled(title: str, titles: frozenset) -> bool:
    """Whether a title is one of ``titles``, or ends in one of them."""
    key = _title_key(title)
    return key in titles or any(key.endswith(" " + known) for known in titles)


def _heading_of(line: str) -> Optional[str]:
    """The title a line heads a part of a section with, or None."""
    if _BOLD_NUMBERED.match(line):
        return None
    for pattern in (_MARKDOWN_HEADING, _BOLD_LINE, _PLAIN_HEADING):
        match = pattern.match(line)
        if match:
            return match.group(1).strip().rstrip(":")
    return None


def _plain(text: str) -> str:
    """An item's text without Markdown emphasis."""
    return " ".join(text.replace("**", "").replace("__", "").split()).strip(" []")


def _items(lines: list) -> list:
    found = []
    for line in lines:
        match = _BOLD_NUMBERED.match(line) or _LIST_ITEM.match(line)
        if match:
            text = _plain(match.group(1))
            if text:
                found.append(text)
    return found


def summary_sections(meeting: Dict[str, Any]) -> list:
    """``[(title, text)]``: the meeting's summary as the summarizer stored it.

    A summary of several sections is stored as a JSON object of section title to
    Markdown; one of a single section, or written by another summarizer, as text.
    """
    text = meeting.get("CallSummaryText", meeting.get("Summary", ""))
    if not isinstance(text, str) or not text.strip():
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return [(str(k), v) for k, v in parsed.items() if isinstance(v, str)]
    return [("", text)]


def listed_under(meeting: Dict[str, Any], titles: frozenset) -> list:
    """The list items of the summary's part titled with one of ``titles``.

    A section with such a title is read whole first; when it has no list items, or
    there is none, the part of any section under such a heading, up to the next
    heading.
    """
    sections = summary_sections(meeting)
    for title, text in sections:
        if _titled(title, titles):
            items = _items(text.splitlines())
            if items:
                return items
    for _title, text in sections:
        lines = text.splitlines()
        for index, line in enumerate(lines):
            heading = _heading_of(line)
            if heading is None or not _titled(heading, titles):
                continue
            part = []
            for following in lines[index + 1 :]:
                if _heading_of(following) is not None:
                    break
                part.append(following)
            items = _items(part)
            if items:
                return items
    return []


def parse_action_items(meeting: Dict[str, Any]) -> list:
    """The meeting's action items.

    The structured ones a summary profile lists (``ActionItems``) when the meeting
    holds any; otherwise the items of the summary's action items section, by title.
    """
    structured = meeting.get("ActionItems")
    if isinstance(structured, list) and structured:
        return structured
    return listed_under(meeting, ACTION_TITLES)


def parse_topics(meeting: Dict[str, Any]) -> list:
    """The meeting's key topics: a ``Topics`` list when the meeting holds one,
    otherwise the items of the summary's topics section or heading."""
    topics = meeting.get("Topics")
    if isinstance(topics, list) and topics:
        return topics
    return listed_under(meeting, TOPIC_TITLES)
