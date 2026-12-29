# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""get_meeting_summary lists the action items and topics of a summary as the
summarizer stores it: a JSON object of section title to Markdown."""

import importlib.util
import json
import os
import sys
import types
from pathlib import Path

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

HERE = Path(__file__).resolve().parent


def _load():
    # As test_get_summary_keyframes: loaded from its file under its own name.
    helper = types.ModuleType("tools.url_helper")
    helper.get_meeting_url = lambda meeting_id: f"https://example.com/#/calls/{meeting_id}"
    sys.modules.setdefault("tools", types.ModuleType("tools"))
    sys.modules["tools.url_helper"] = helper
    spec = importlib.util.spec_from_file_location(
        "mcp_get_summary_sections_under_test", HERE / "tools" / "get_summary.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


get_summary = _load()

# The shape the shipped Transcript Summary prompts produce (SUMMARY, DETAILS and
# ACTIONS sections), shortened from a summary the summarizer wrote.
SHIPPED = json.dumps(
    {
        "SUMMARY": "**Summary**\n\nMaria and Daniel set the launch date.\n\n"
        "**Action items**\n- Daniel: own the release checklist.\n"
        "- Maria: share a draft by March 5th.",
        "DETAILS": "**Participants**\n\n- Maria Lopez\n- Daniel Kim\n\n**Key Topics**\n\n"
        "- **Launch date and scope:** The launch is set for March 17th.\n"
        "- **Campaign budget:** The budget is $50,000.",
        "ACTIONS": "**1. Own and manage the release checklist**\n\nPrepare the checklist.\n\n"
        "**Owner:** Mobile engineering lead\n\n**Due Date:** TBD\n\n"
        "**2. Write the press release draft**\n\nWrite it and share a draft.\n\n"
        "**Owner:** Product marketing lead\n\n**Due Date:** March 5th",
    }
)


def test_action_items_are_the_items_of_the_actions_section():
    assert get_summary.parse_action_items({"CallSummaryText": SHIPPED}) == [
        "Own and manage the release checklist",
        "Write the press release draft",
    ]


def test_topics_are_the_items_under_the_key_topics_heading():
    assert get_summary.parse_topics({"CallSummaryText": SHIPPED}) == [
        "Launch date and scope: The launch is set for March 17th.",
        "Campaign budget: The budget is $50,000.",
    ]


def test_without_an_actions_section_the_action_items_heading_of_a_section_is_read():
    summary = json.loads(SHIPPED)["SUMMARY"]
    assert get_summary.parse_action_items(
        {"CallSummaryText": json.dumps({"S": summary, "T": "x"})}
    ) == [
        "Daniel: own the release checklist.",
        "Maria: share a draft by March 5th.",
    ]


def test_a_summary_of_one_section_in_plain_text_is_read_by_its_headings():
    text = "Overview\n\nAction Items:\n- Send the budget\n• Book the room\nKey Topics:\n- Budget\n"
    meeting = {"CallSummaryText": text}
    assert get_summary.parse_action_items(meeting) == ["Send the budget", "Book the room"]
    assert get_summary.parse_topics(meeting) == ["Budget"]


def test_structured_action_items_come_first_and_an_empty_list_falls_back_to_the_summary():
    structured = [{"Text": "Send the budget", "Owner": "Dana"}]
    assert (
        get_summary.parse_action_items({"CallSummaryText": SHIPPED, "ActionItems": structured})
        == structured
    )
    # A later summary that lists none clears the stored list to [].
    assert get_summary.parse_action_items({"CallSummaryText": SHIPPED, "ActionItems": []})[0] == (
        "Own and manage the release checklist"
    )


def test_a_summary_with_no_such_sections_lists_nothing():
    for text in ("", "An error occurred.", json.dumps({"SUMMARY": "Short meeting."}), None):
        meeting = {"CallSummaryText": text}
        assert get_summary.parse_action_items(meeting) == []
        assert get_summary.parse_topics(meeting) == []


def test_a_titled_section_without_items_falls_back_to_a_heading_elsewhere():
    summary = json.dumps(
        {
            "ACTIONS": "Nothing was assigned in writing.",
            "NOTES": "**Action Items**\n- Book the room",
        }
    )
    assert get_summary.parse_action_items({"CallSummaryText": summary}) == ["Book the room"]


def test_a_bold_line_that_starts_with_a_figure_is_not_a_numbered_item():
    summary = json.dumps(
        {
            "ACTIONS": "**1.5 million users**\n\nSign-ups this quarter.\n\n"
            "**2)3 regions**\n\n**1. Send the budget**\n\n**2.[Book the room**]",
        }
    )
    assert get_summary.parse_action_items({"CallSummaryText": summary}) == [
        "Send the budget",
        "Book the room",
    ]


def test_a_heading_that_ends_in_a_known_title_is_read():
    text = (
        "Discussion Topics:\n- Budget\n- Hiring\n\nFollow-up items:\n- Send the budget\n"
        "Transactions:\n- Not an action\n"
    )
    meeting = {"CallSummaryText": text}
    assert get_summary.parse_topics(meeting) == ["Budget", "Hiring"]
    assert get_summary.parse_action_items(meeting) == ["Send the budget"]
