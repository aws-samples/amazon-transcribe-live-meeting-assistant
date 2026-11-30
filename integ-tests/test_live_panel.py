# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting page's Live panel, in the web UI.

One probe run (live_panel_probe.py) applies the Retrospective playbook to a
synthetic meeting in progress, publishes guidance and a `meeting` notification
to it, and drives its page in headless Chromium as the Cognito test user, at
1500 and 1000 pixels: the status line, guidance in the panel and not in the
Notifications drawer, a live arrival marked New, the quick actions, Ask the
assistant, Dismiss, the Live tab's mark, the chat frame in dark mode, the
status line's parts opening their controls in place, the Live tab's sections
and the Summary tab without them, a link to the Whiteboards tab opening the
Live tab, and the panel starting below the row of tabs on a narrow page; at 800
pixels, scrolled, the row of tabs stays below the top navigation and the panel
below the row.

Opt-in: runs only with ``LMA_TEST_LIVE_PANEL=1``, and needs a Cognito test user
and Playwright's Chromium (``pip install -r integ-tests/requirements.txt
-r integ-tests/requirements-video.txt`` and ``python -m playwright install
chromium``). About two minutes. Self-cleaning.
"""

from __future__ import annotations

import importlib
import json
import os

import cognito_test_user
import pytest
from live_panel_probe import BEFORE_TITLE, LIVE_HEADLINE, MEETING_TITLE

ENABLED = os.environ.get("LMA_TEST_LIVE_PANEL", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_LIVE_PANEL=1"),
]


@pytest.fixture(scope="module")
def observed(client):
    for module in ("playwright", "pycognito"):
        try:
            importlib.import_module(module)
        except ImportError:
            pytest.fail(
                f"LMA_TEST_LIVE_PANEL is set but {module} is missing "
                "(pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt)"
            )
    if not cognito_test_user.available(client.region):
        pytest.fail(
            "LMA_TEST_LIVE_PANEL is set but there is no Cognito test user — "
            f"{cognito_test_user.describe_sources()}"
        )
    from live_panel_probe import run_probe

    result = run_probe(client.stack_name, region=client.region)
    print(json.dumps(result, indent=1, default=str))
    return result


def test_the_panel_is_open_with_the_playbook_and_guidance_in_its_status_line(observed) -> None:
    wide = observed["wide"]
    assert wide["title"].strip().startswith("Live panel"), wide
    assert observed["playbook"] == "Retrospective", observed
    assert "Retrospective" in wide["status"], wide["status"]
    assert "Guidance on" in wide["status"], wide["status"]
    assert "assistant on" in wide["status"], wide["status"]


def test_guidance_is_in_the_panel_and_other_notifications_are_in_the_drawer(observed) -> None:
    wide = observed["wide"]
    assert BEFORE_TITLE in wide["cards_before"], wide
    assert wide["panel_text_has_meeting_notice"] is False, wide
    assert wide["drawer_has_meeting_notice"] is True, wide
    assert wide["drawer_has_guidance"] is False, wide


def test_guidance_that_arrives_while_the_page_is_open_comes_first_marked_new(observed) -> None:
    wide = observed["wide"]
    # A warning from the last ten minutes is shown first.
    # A fact check is headed by what its sources say.
    assert wide["cards_after"][0] == LIVE_HEADLINE, wide["cards_after"]
    assert wide["live_card_new"] is True, wide
    assert wide["drawer_opened_by_itself"] is False, wide


def test_the_playbooks_quick_actions_lead_the_chats_one_row_of_buttons(observed) -> None:
    assert observed["wide"]["quick_actions"] == observed["playbook_quick_actions"], observed
    assert observed["wide"]["quick_actions"], observed
    assert observed["wide"]["quick_actions_first"] is True, observed
    assert observed["wide"]["panel_quick_action_row"] == 0, observed


def test_ask_the_assistant_attaches_the_card_to_the_next_question(observed) -> None:
    assert observed["wide"]["ask_context_label"] == f"Guidance: {BEFORE_TITLE}"


def test_dismiss_removes_the_card(observed) -> None:
    assert BEFORE_TITLE not in observed["wide"]["cards_after_dismiss"], observed["wide"]


def test_the_live_tab_is_marked_while_the_assistant_keeps_the_whiteboards(observed) -> None:
    assert observed["wide"]["live_tab_live"] is True, observed["wide"]


def test_the_status_line_opens_live_guidance_in_place(observed) -> None:
    wide = observed["wide"]
    assert wide["guidance_popover_switch_on"] is True, wide
    assert wide["guidance_popover_mute"] is True, wide
    # The tab shown does not change: the control is in the panel.
    assert wide["tab_with_popover"] == wide["tab_before_status"], wide


def test_escape_closes_a_status_control_and_gives_the_focus_back(observed) -> None:
    wide = observed["wide"]
    assert wide["guidance_popover_closed"] is True, wide
    assert wide["focus_on_part"] == "guidance", wide
    assert wide["panel_open_after_escape"] is True, wide


def test_the_owner_changes_or_removes_the_playbook_from_the_status_line(observed) -> None:
    buttons = observed["wide"]["playbook_popover_buttons"]
    assert "Change" in buttons and "Remove" in buttons, buttons


def test_the_live_tab_holds_the_playbook_guidance_and_whiteboards_in_order(observed) -> None:
    wide = observed["wide"]
    assert wide["live_tab_order"] == ["playbook", "guidance", "whiteboards"], wide
    assert wide["summary_has_live_panels"] is False, wide


def test_a_link_to_the_whiteboards_tab_opens_the_live_tab(observed) -> None:
    assert observed["wide"]["old_link_tab"].startswith("Live"), observed["wide"]


def test_the_chat_follows_the_page_into_dark_mode(observed) -> None:
    assert observed["wide"]["frame_dark"] is True, observed["wide"]


def test_on_a_narrow_page_the_panel_starts_below_the_tabs(observed) -> None:
    narrow = observed["narrow"]
    assert narrow["overlay"] is True, narrow
    assert narrow["panel_top"] >= narrow["tabs_bottom"], narrow


def test_scrolled_at_800_pixels_the_tabs_stay_below_the_top_navigation(observed) -> None:
    narrow = observed["narrow"]
    assert narrow["scrolled"] is True, narrow
    assert narrow["scrolled_tabs_top"] >= narrow["scrolled_nav_bottom"] - 1, narrow
    assert narrow["scrolled_panel_top"] >= narrow["scrolled_tabs_bottom"], narrow
    # The panel keeps its place in the page: scrolling does not make the page longer.
    assert narrow["height_after_scroll"] <= narrow["height_before_scroll"] + 2, narrow
