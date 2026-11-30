# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting page as its owner, a user it is shared with, and a Participant.

One probe run (meeting_page_roles_probe.py) with three throwaway users and a
synthetic meeting: the owner shares it from the Share dialog (Enter adds an
address, Submit shares with one still typed, the dialog closes and the header
says what the share did); the user it is shared with is offered Download and
Copy link but not Share or Delete meeting; a Participant's link to the
meeting's own page opens their page of it; the skip link and the "/" shortcut
move the focus; the theme chosen in the user menu is applied and remembered;
and once the meeting has ended it opens on the Summary tab.

Opt-in: runs only with ``LMA_TEST_MEETING_PAGE_ROLES=1``, and needs Playwright's
Chromium (``pip install -r integ-tests/requirements.txt
-r integ-tests/requirements-video.txt`` and ``python -m playwright install
chromium``). About three minutes. Self-cleaning: the meeting is deleted and the
users removed.
"""

from __future__ import annotations

import importlib
import json
import os

import pytest

ENABLED = os.environ.get("LMA_TEST_MEETING_PAGE_ROLES", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_MEETING_PAGE_ROLES=1"),
]


@pytest.fixture(scope="module")
def observed(client):
    for module in ("playwright", "pycognito"):
        try:
            importlib.import_module(module)
        except ImportError:
            pytest.fail(
                f"LMA_TEST_MEETING_PAGE_ROLES is set but {module} is missing "
                "(pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt)"
            )
    from meeting_page_roles_probe import run_probe

    result = run_probe(client.stack_name, region=client.region)
    print(json.dumps(result, indent=1, default=str))
    return result


def test_every_page_showed_the_transcript_and_the_users_were_removed(observed) -> None:
    assert observed["owner_line"] is True, observed
    assert observed["cohost_line"] is True, observed
    assert observed["users_left"] == [], observed


def test_the_share_dialog_adds_on_enter_shares_what_is_typed_and_closes_with_a_notice(observed) -> None:
    assert observed["share_says_access"] is True, observed
    assert observed["enter_added"] is True, observed
    assert observed["share_notice"], observed
    assert observed["share_dialog_closed"] is True, observed


def test_a_user_it_is_shared_with_is_offered_neither_share_nor_delete(observed) -> None:
    assert observed["cohost_share_button"] is False, observed
    assert observed["cohost_download_button"] is True, observed
    assert "Copy link to this meeting" in observed["cohost_more_items"], observed
    assert "Delete meeting" not in observed["cohost_more_items"], observed


def test_a_participants_link_to_the_meetings_own_page_opens_their_page_of_it(observed) -> None:
    assert observed["participant_live_line"] is True, observed
    assert observed["participant_live_path"].startswith("#/shared-meetings/"), observed
    assert observed["participant_live_path"].endswith(observed["call_id"]), observed


def test_the_skip_link_is_the_first_stop_and_moves_the_focus_to_the_main_content(observed) -> None:
    assert observed["first_tab_stop"] == "Skip to main content", observed
    assert observed["skip_focus"] is True, observed


def test_slash_puts_the_focus_in_the_assistants_question_box(observed) -> None:
    if "slash_focus" not in observed:
        pytest.skip("the stack has no meeting assistant chat")
    assert observed["slash_focus"] is True, observed


def test_the_theme_chosen_in_the_user_menu_is_applied_and_remembered(observed) -> None:
    assert observed["dark_after_choice"] is True, observed
    assert observed["dark_after_reload"] is True, observed
    assert observed["dark_after_system"] is False, observed


def test_an_ended_meeting_opens_on_its_summary(observed) -> None:
    assert observed["owner_ended_tab"] == "Summary", observed
    assert observed["participant_ended_tab"] == "Summary", observed


def test_a_meetings_page_shows_no_welcome_message_and_the_meeting_list_shows_it(observed) -> None:
    assert observed["welcome_on_meeting_page"] == 0, observed
    assert observed["welcome_on_meeting_list"] is True, observed


def test_the_agenda_is_above_a_live_transcript_and_on_the_summary_alone_once_ended(observed) -> None:
    assert observed["live_agenda_part"] == 1, observed
    assert observed["ended_summary_agenda"] is True, observed
    assert observed["ended_transcript_agenda"] == 0, observed
