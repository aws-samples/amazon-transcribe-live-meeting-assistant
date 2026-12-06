# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The {retention} placeholder's sentences, for each combination of the retention settings."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lma_consent import advance, retention, rules  # noqa: E402


def text(
    transcript=None, scope="everything", recordings=None, meeting=90, transcript_days=90, audio=90
):
    return retention.retention_text(
        transcript_delay=transcript,
        scope=scope,
        recording_delay=recordings,
        meeting_days=meeting,
        transcript_days=transcript_days,
        recording_days=audio,
    )


#: The sentences for each combination, with every period 90 days.
CASES = [
    (
        "nothing deleted",
        dict(),
        "The summary, the notes, the transcript, the recordings and the shared files are kept "
        "for 90 days, unless the meeting is deleted sooner.",
    ),
    (
        "transcript alone, 15 minutes, recordings kept",
        dict(transcript=15, scope="raw_content"),
        "The transcript and the chat lines in it are deleted 15 minutes after the summary is written. "
        "The summary, the notes, the recordings, the shared files and the links shared in the chat "
        "are kept for 90 days, unless the meeting is deleted sooner.",
    ),
    (
        "everything, 15 minutes, recordings kept",
        dict(transcript=15),
        "The transcript, the chat lines in it, the notes and the shared files are deleted 15 minutes after the summary "
        "is written. The summary and the recordings are kept for 90 days, unless the meeting is "
        "deleted sooner.",
    ),
    (
        "everything, immediately",
        dict(transcript=0),
        "The transcript, the chat lines in it, the notes and the shared files are deleted as soon as the summary is "
        "written. The summary and the recordings are kept for 90 days, unless the meeting is "
        "deleted sooner.",
    ),
    (
        "transcript alone, immediately",
        dict(transcript=0, scope="raw_content"),
        "The transcript and the chat lines in it are deleted as soon as the summary is written. "
        "The summary, the notes, the recordings, the shared files and the links shared in the chat "
        "are kept for 90 days, unless the meeting is deleted sooner.",
    ),
    (
        "recordings alone, immediately",
        dict(recordings=0),
        "The recordings are deleted as soon as the summary is written. The summary, the notes, "
        "the transcript and the shared files are kept for 90 days, unless the meeting is deleted "
        "sooner.",
    ),
    (
        "both at the same time",
        dict(transcript=30, scope="raw_content", recordings=30),
        "The transcript, the chat lines in it and the recordings are deleted 30 minutes after the summary is written. "
        "The summary, the notes, the shared files and the links shared in the chat are kept for "
        "90 days, unless the meeting is deleted sooner.",
    ),
    (
        "both, everything, at the same time",
        dict(transcript=0, recordings=0),
        "The transcript, the chat lines in it, the notes, the shared files and the recordings are deleted as soon as "
        "the summary is written. The summary is kept for 90 days, unless the meeting is deleted "
        "sooner.",
    ),
    (
        "both at different times, the earlier first",
        dict(transcript=15, scope="raw_content", recordings=0),
        "The recordings are deleted as soon as the summary is written. The transcript and the chat lines in it are deleted "
        "15 minutes after the summary is written. The summary, the notes, the shared files and the "
        "links shared in the chat are kept for 90 days, unless the meeting is deleted sooner.",
    ),
    (
        "the scope says nothing while the transcript is kept",
        dict(scope="raw_content", recordings=60),
        "The recordings are deleted 60 minutes after the summary is written. The summary, the "
        "notes, the transcript and the shared files are kept for 90 days, unless the meeting is "
        "deleted sooner.",
    ),
]


@pytest.mark.parametrize("settings, expected", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_each_combination_reads_as_its_sentences(settings, expected):
    assert text(**settings) == expected


def test_different_periods_are_each_said_and_the_meeting_deletion_once():
    assert text(meeting=90, transcript_days=30, audio=60) == (
        "The summary is kept for 90 days. The notes, the transcript and the shared files are "
        "kept for 30 days. The recordings are kept for 60 days. Each is deleted sooner if the "
        "meeting is deleted."
    )


def test_what_follows_the_transcript_is_kept_no_longer_than_the_meeting_record():
    assert text(meeting=30, transcript_days=90, audio=30) == (
        "The summary, the notes, the transcript, the recordings and the shared files are kept "
        "for 30 days, unless the meeting is deleted sooner."
    )


def test_periods_read_as_days_or_hours():
    assert retention.period(1) == "1 day"
    assert retention.period(90.0) == "90 days"
    assert retention.period(1.5) == "1.5 days"
    assert retention.period(0.5) == "12 hours"
    assert retention.period(1 / 24) == "1 hour"
    assert retention.period(0.001) == "1 hour"
    assert retention.period(None) == "the period this deployment sets"


def test_each_sentence_says_one_thing_in_plain_words():
    for _name, settings, _expected in CASES:
        sentences = text(**settings)
        assert ";" not in sentences
        assert "  " not in sentences
        assert sentences.endswith(".")


def test_the_settings_are_read_from_the_section_and_the_stack():
    values = {
        "transcriptDeletionAfterSummary": "after_15_minutes",
        "transcriptDeletionScope": "raw_content",
        "recordingDeletionAfterSummary": "off",
        "meetingRecordExpirationInDays": 90,
        "transcriptionExpirationInDays": 90,
    }
    env = {"AUDIO_RECORDING_EXPIRATION_IN_DAYS": "90"}
    assert retention.retention_text_from(values, env) == (
        "The transcript and the chat lines in it are deleted 15 minutes after the summary is written. "
        "The summary, the notes, the recordings, the shared files and the links shared in the chat are kept for 90 days, unless the meeting is deleted sooner."
    )


def test_a_period_the_section_does_not_hold_is_the_stack_parameter():
    env = {
        "MEETING_RECORD_EXPIRATION_IN_DAYS": "30",
        "TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS": "7",
        "AUDIO_RECORDING_EXPIRATION_IN_DAYS": "30",
    }
    assert retention.retention_text_from({}, env) == (
        "The summary and the recordings are kept for 30 days. The notes, the transcript and the "
        "shared files are kept for 7 days. Each is deleted sooner if the meeting is deleted."
    )


def test_a_period_is_the_sections_at_most_the_stack_parameters():
    env = {
        "MEETING_RECORD_EXPIRATION_IN_DAYS": "90",
        "TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS": "30",
        "AUDIO_RECORDING_EXPIRATION_IN_DAYS": "90",
    }
    values = {"meetingRecordExpirationInDays": 60, "transcriptionExpirationInDays": 45}
    assert retention.retention_text_from(values, env) == (
        "The summary is kept for 60 days. The notes, the transcript and the shared files are "
        "kept for 30 days. The recordings are kept for 90 days. Each is deleted sooner if the "
        "meeting is deleted."
    )


def test_an_unknown_choice_is_off_and_an_unknown_scope_everything():
    values = {
        "transcriptDeletionAfterSummary": "soon",
        "recordingDeletionAfterSummary": "immediately",
        "transcriptDeletionScope": "part",
    }
    env = dict.fromkeys(
        ("MEETING_RECORD_EXPIRATION_IN_DAYS", "TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS"), "90"
    )
    assert retention.retention_text_from(values, env).startswith(
        "The recordings are deleted as soon as the summary is written. The summary, the notes, "
        "the transcript and the shared files are kept for 90 days"
    )
    values["transcriptDeletionAfterSummary"] = "immediately"
    assert retention.retention_text_from(values, env).startswith(
        "The transcript, the chat lines in it, the notes, the shared files and the recordings are deleted"
    )


def test_no_period_known_says_the_deployment_sets_it():
    assert retention.retention_text_from({}, {}) == (
        "The summary, the notes, the transcript, the recordings and the shared files are kept "
        "for the period this deployment sets, unless the meeting is deleted sooner."
    )


def test_the_choices_are_the_configuration_layers():
    from lma_config import transcript_deletion

    assert retention.DELAY_MINUTES == transcript_deletion.DELAY_MINUTES
    assert (retention.SCOPE_EVERYTHING, retention.SCOPE_RAW_CONTENT) == transcript_deletion.SCOPES


# ── filling the placeholder ─────────────────────────────────────────────────

SENTENCES = text(transcript=15, scope="raw_content")


def test_a_notice_fills_the_placeholder():
    notice = rules.render_notice(
        "{LMA_USER} records {meeting}. {retention} Reply {consent_phrase}.",
        lma_user="Ana",
        meeting="Sync",
        consent_phrase="I agree",
        retention=SENTENCES,
    )
    assert notice == f"Ana records Sync. {SENTENCES} Reply I agree."


def test_a_notice_with_no_sentences_leaves_no_placeholder_and_no_gap():
    notice = rules.render_notice("Kept. {retention} Reply.", lma_user="Ana")
    assert notice == "Kept. Reply."
    assert rules.render_notice("{retention}") == ""
    assert rules.render_notice("Start {retention}") == "Start"


def test_a_name_holding_the_placeholder_is_kept_as_written():
    notice = rules.render_notice("{LMA_USER}: {retention}", lma_user="{retention}", retention="")
    assert notice == "{retention}:"
    filled = rules.render_notice("{LMA_USER}: {retention}", lma_user="{retention}", retention="K.")
    assert filled == "{retention}: K."


def test_the_advance_consent_text_fills_the_placeholder():
    template = "I agree that {organizer} may record {scope}. {retention} I can withdraw it."
    filled = advance.render_text(
        template, organizer="ana@example.com", meeting_name="", scope="it", retention=SENTENCES
    )
    assert filled == f"I agree that ana@example.com may record it. {SENTENCES} I can withdraw it."
    empty = advance.render_text(template, organizer="ana@example.com", meeting_name="", scope="it")
    assert empty == "I agree that ana@example.com may record it. I can withdraw it."


def test_the_fill_rule_removes_one_space_before_an_empty_placeholder():
    assert retention.fill("a {retention} b", "") == "a b"
    assert retention.fill("a{retention}b", "") == "ab"
    assert retention.fill("a {retention} b", "X.") == "a X. b"


def test_shared_files_are_named_only_when_chat_attachments_are_captured():
    common = dict(meeting_days=90, transcript_days=90, recording_days=90)
    for delay, scope in (
        (None, retention.SCOPE_EVERYTHING),
        (15, retention.SCOPE_RAW_CONTENT),
        (0, retention.SCOPE_EVERYTHING),
    ):
        without = retention.retention_text(
            transcript_delay=delay, scope=scope, recording_delay=None, shared_files=False, **common
        )
        assert "shared files" not in without, (delay, scope)
        with_files = retention.retention_text(
            transcript_delay=delay, scope=scope, recording_delay=None, shared_files=True, **common
        )
        assert "the shared files" in with_files, (delay, scope)
    assert retention.retention_text(
        transcript_delay=15,
        scope=retention.SCOPE_RAW_CONTENT,
        recording_delay=None,
        shared_files=False,
        **common,
    ) == (
        "The transcript and the chat lines in it are deleted 15 minutes after the summary is written. "
        "The summary, the notes, the recordings and the links shared in the chat are kept for 90 days, unless the meeting is deleted sooner."
    )
