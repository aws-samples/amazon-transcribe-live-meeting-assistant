# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A live meeting's page on a laptop's screen, in the web UI.

One probe run (laptop_layout_probe.py) opens a synthetic meeting in progress
with an agenda, a checklist and 24 transcript lines at 1280x800, 1366x768 and
1440x900, as its owner: the side navigation starts closed, the agenda and the
checklist are one line with their progress, the newest transcript line is in
the window without scrolling, the page hardly shifts while it loads, and the
speakers are filtered with one multiselect; the agenda opened from the line,
and the side navigation opened, are both remembered across a reload.

Opt-in: runs only with ``LMA_TEST_LAPTOP_LAYOUT=1``, and needs a Cognito test
user and Playwright's Chromium (``pip install -r integ-tests/requirements.txt
-r integ-tests/requirements-video.txt`` and ``python -m playwright install
chromium``). About two minutes. Self-cleaning.
"""

from __future__ import annotations

import importlib
import json
import os

import cognito_test_user
import pytest
from laptop_layout_probe import SIZES

ENABLED = os.environ.get("LMA_TEST_LAPTOP_LAYOUT", "") not in ("", "0", "false")
#: Cumulative layout shift a page may show while it loads; 0.1 is the "good" threshold of Core Web Vitals.
MAX_LAYOUT_SHIFT = 0.05

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_LAPTOP_LAYOUT=1"),
]

SIZE_KEYS = [f"{width}x{height}" for width, height in SIZES]


@pytest.fixture(scope="module")
def observed(client):
    for module in ("playwright", "pycognito"):
        try:
            importlib.import_module(module)
        except ImportError:
            pytest.fail(
                f"LMA_TEST_LAPTOP_LAYOUT is set but {module} is missing "
                "(pip install -r integ-tests/requirements.txt -r integ-tests/requirements-video.txt)"
            )
    if not cognito_test_user.available(client.region):
        pytest.fail(
            "LMA_TEST_LAPTOP_LAYOUT is set but there is no Cognito test user — "
            f"{cognito_test_user.describe_sources()}"
        )
    from laptop_layout_probe import run_probe

    result = run_probe(client.stack_name, region=client.region)
    print(json.dumps(result, indent=1, default=str))
    return result


@pytest.mark.parametrize("size", SIZE_KEYS)
def test_the_newest_transcript_line_is_in_the_window_without_scrolling(observed, size) -> None:
    seen = observed[size]
    assert seen["rows"] >= 20, seen
    assert seen["scrolled"] == 0, seen
    assert seen["newest_in_window"] is True, seen
    assert seen["rows_in_window"] >= 2, seen


@pytest.mark.parametrize("size", SIZE_KEYS)
def test_the_side_navigation_starts_closed_on_a_meeting_page(observed, size) -> None:
    assert observed[size]["nav_open"] is False, observed[size]


@pytest.mark.parametrize("size", SIZE_KEYS)
def test_the_agenda_and_checklist_are_one_line_with_their_progress(observed, size) -> None:
    seen = observed[size]
    assert seen["agenda_part"] == "Agenda 3 items · 1. Launch date", seen
    assert seen["checklist_part"] == "Checklist 1 of 3 covered · Next: Every tier has a price", seen


@pytest.mark.parametrize("size", SIZE_KEYS)
def test_the_page_hardly_shifts_while_it_loads(observed, size) -> None:
    assert observed[size]["layout_shift"] <= MAX_LAYOUT_SHIFT, observed[size]


@pytest.mark.parametrize("size", SIZE_KEYS)
def test_the_speakers_are_filtered_with_one_multiselect(observed, size) -> None:
    assert observed[size]["speaker_select"] is True, observed[size]


def test_the_agenda_opened_from_the_line_is_remembered(observed) -> None:
    assert observed["agenda_open_after_reload"] is True, observed
    assert observed["agenda_folded_again"] is True, observed


def test_the_side_navigation_opened_on_a_meeting_page_is_remembered(observed) -> None:
    assert observed["nav_open_after_reload"] is True, observed
    assert observed["nav_closed_again"] is True, observed


def _assistant(observed) -> dict:
    if "assistant" not in observed:
        pytest.skip("the stack has no meeting assistant chat")
    return observed["assistant"]


def test_the_start_of_the_newest_answer_is_in_view(observed) -> None:
    seen = _assistant(observed)
    assert seen.get("answer_timed_out") is not True, seen
    assert seen["answer_start_in_view"] is True, seen


def test_a_short_answer_is_shown_whole_at_1440x900(observed) -> None:
    seen = _assistant(observed)
    assert seen["answer_whole_in_view"] is True, seen


def test_the_chat_buttons_are_not_repeated_under_the_answers(observed) -> None:
    assert _assistant(observed)["rows_of_buttons_in_messages"] == 0, observed["assistant"]


def test_the_conversation_is_kept_across_a_reload(observed) -> None:
    assert _assistant(observed)["question_after_reload"] is True, observed["assistant"]
