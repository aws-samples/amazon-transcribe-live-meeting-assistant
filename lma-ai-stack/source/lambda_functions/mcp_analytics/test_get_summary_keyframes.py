# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An MCP client gets each key-frame picture in a summary as its alt text."""

import importlib.util
import os
import sys
import types
from pathlib import Path

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

HERE = Path(__file__).resolve().parent


def _load():
    # Loaded from its file under its own name: test_jsonrpc replaces the
    # ``tools`` package in sys.modules, so an ordinary import could get that.
    helper = types.ModuleType("tools.url_helper")
    helper.get_meeting_url = lambda meeting_id: f"https://example.com/#/calls/{meeting_id}"
    sys.modules.setdefault("tools", types.ModuleType("tools"))
    sys.modules["tools.url_helper"] = helper
    spec = importlib.util.spec_from_file_location(
        "mcp_get_summary_under_test", HERE / "tools" / "get_summary.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


get_summary = _load()


def test_key_frame_pictures_become_their_alt_text():
    text = '{"SCREEN SHARE SUMMARY": "**[00:30] Budget**\\n\\n![Slide at 00:30](keyframe:0000030000-ab12cd)"}'
    assert get_summary.keyframe_images_as_text(text) == (
        '{"SCREEN SHARE SUMMARY": "**[00:30] Budget**\\n\\n(Slide at 00:30)"}'
    )


def test_other_images_and_links_are_left_alone():
    text = "![chart](https://example.com/c.png) [keyframe:x](keyframe:x)"
    assert get_summary.keyframe_images_as_text(text) == text
    assert get_summary.keyframe_images_as_text(None) is None


def test_the_chat_section_and_its_links_reach_an_mcp_client_unchanged():
    summary = {
        "SUMMARY": "Budget agreed.",
        "CHAT & SHARED LINKS": (
            "- **Deck**: Alice shared the deck.\n\n"
            "**Links shared**\n- [00:20] Alice: `https://example.com/deck`"
        ),
    }
    import json

    text = json.dumps(summary)
    assert get_summary.keyframe_images_as_text(text) == text
    assert json.loads(get_summary.keyframe_images_as_text(text)) == summary


def test_a_file_the_chat_section_lists_reaches_an_mcp_client_as_its_name():
    import json

    summary = {
        "CHAT, LINKS & FILES": (
            "**Files shared**\n- [00:20] Alice: [deck\\_v2.pdf](attachment:0000020000-aa): Q3 plan"
        )
    }
    text = get_summary.keyframe_images_as_text(json.dumps(summary))
    assert "attachment:" not in text
    assert json.loads(text) == {
        "CHAT, LINKS & FILES": "**Files shared**\n- [00:20] Alice: deck\\_v2.pdf: Q3 plan"
    }


def test_a_failed_meeting_read_is_raised_as_an_internal_failure(monkeypatch):
    """Not a refusal written for the caller: the tool call is answered with the
    generic message and a reference (index.execute_tool_call)."""
    from unittest.mock import MagicMock

    import pytest

    boto3 = MagicMock()
    boto3.resource.return_value.Table.return_value.get_item.side_effect = RuntimeError(
        "backend detail x.y"
    )
    monkeypatch.setattr(get_summary, "boto3", boto3)
    with pytest.raises(Exception) as caught:
        get_summary.execute("meeting-1", user_id="admin", is_admin=True)
    assert not isinstance(caught.value, (ValueError, PermissionError))
