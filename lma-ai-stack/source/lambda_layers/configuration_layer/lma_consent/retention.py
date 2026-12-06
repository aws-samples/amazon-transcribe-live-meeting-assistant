#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The ``{retention}`` placeholder: what a meeting keeps, for how long, and what is deleted.

The consent texts (Meeting Consent › notifyNoticeText, optInNoticeText and
advanceConsentText) may say ``{retention}`` where the deployment's retention
should be described. It is filled with sentences built here, and only here,
from the Retention section and the stack's retention periods:

* ``transcriptDeletionAfterSummary`` and ``transcriptDeletionScope``: whether,
  how soon after the summary, and with what, the transcript is deleted;
* ``recordingDeletionAfterSummary``: the same for the recordings;
* ``meetingRecordExpirationInDays`` and ``transcriptionExpirationInDays`` (the
  section's values, at most the MeetingRecordExpirationInDays and
  TranscriptionExpirationInDays stack parameters, which a function also has as
  MEETING_RECORD_EXPIRATION_IN_DAYS and TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS),
  and AudioRecordingExpirationInDays (AUDIO_RECORDING_EXPIRATION_IN_DAYS), which
  has no setting.

The meeting consent resolver fills the meeting notices with them and gives them
to the capture clients that fill a notice themselves (``RetentionText``); the
advance consent resolver fills the text a person agrees to. A client that has
no ``RetentionText`` fills ``{retention}`` with nothing.

The sentences say one thing each, without semicolons, in plain words: what is
deleted and when, then what is kept and for how long. What is kept is named
as a participant knows it: the summary, the notes (the whiteboards), the
transcript, the recordings and the shared files (the chat attachments), and,
once only the transcript itself is deleted, the links shared in the chat, which
are then kept on the meeting record. The summary and those links are kept with
the meeting record. The notes, the transcript and the
shared files are kept for the transcript's period, at most the meeting
record's. The recordings are kept for the recordings' period.

Pure Python with no dependencies, like the rest of this layer.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

#: The Retention section's deletion choices, as minutes after the summary; None
#: is off. The same as lma_config.transcript_deletion.DELAY_MINUTES, which
#: test_retention.py holds them to.
DELAY_MINUTES: Dict[str, Optional[int]] = {
    "off": None,
    "immediately": 0,
    "after_15_minutes": 15,
    "after_30_minutes": 30,
    "after_60_minutes": 60,
}
SCOPE_EVERYTHING = "everything"
SCOPE_RAW_CONTENT = "raw_content"

#: What is kept, in the order the sentences name it.
SUMMARY = "the summary"
NOTES = "the notes"
TRANSCRIPT = "the transcript"
RECORDINGS = "the recordings"
SHARED_FILES = "the shared files"
#: Kept on the meeting record when only the transcript itself is deleted: the
#: addresses shared in the chat, with who shared them (ChatLinks).
CHAT_LINKS = "the links shared in the chat"
#: Said with the transcript when it is deleted: its chat lines go with it.
CHAT_LINES = "the chat lines in it"
_SINGULAR = {SUMMARY, TRANSCRIPT}

#: The environment variables holding the stack's retention periods.
MEETING_DAYS_ENV = "MEETING_RECORD_EXPIRATION_IN_DAYS"
TRANSCRIPT_DAYS_ENV = "TRANSCRIPTION_RECORD_EXPIRATION_IN_DAYS"
RECORDING_DAYS_ENV = "AUDIO_RECORDING_EXPIRATION_IN_DAYS"

#: The placeholder, in the consent texts.
PLACEHOLDER = "{retention}"


def _days(value: Any) -> Optional[float]:
    try:
        days = float(value)
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def period(days: Optional[float]) -> str:
    """A retention period in words: "90 days", "1 day", "12 hours"."""
    if days is None:
        return "the period this deployment sets"
    if days < 1:
        hours = max(1, round(days * 24))
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    if float(days).is_integer():
        whole = int(days)
        return "1 day" if whole == 1 else f"{whole} days"
    return f"{days:g} days"


def _listed(items: Sequence[str]) -> str:
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _sentence(items: Sequence[str], verb_phrase: str) -> str:
    plural = len(items) > 1 or items[0] not in _SINGULAR
    text = f"{_listed(items)} {'are' if plural else 'is'} {verb_phrase}."
    return text[0].upper() + text[1:]


def _when(minutes: int) -> str:
    if minutes == 0:
        return "deleted as soon as the summary is written"
    return f"deleted {minutes} minutes after the summary is written"


def _smaller(first: Optional[float], second: Optional[float]) -> Optional[float]:
    known = [d for d in (first, second) if d is not None]
    return min(known) if known else None


def retention_text(
    *,
    transcript_delay: Optional[int],
    scope: str,
    recording_delay: Optional[int],
    meeting_days: Optional[float],
    transcript_days: Optional[float],
    recording_days: Optional[float],
    shared_files: bool = True,
) -> str:
    """The sentences ``{retention}`` is filled with.

    ``shared_files`` is whether the meeting's chat attachments are captured
    (Virtual Participant › Capture chat attachments); without it there are no
    shared files to keep or delete, and the sentences do not name them. With
    the ``raw_content`` scope the links shared in the chat are named as kept,
    for the meeting record's period, since the deletion keeps them as data.

    ``transcript_delay`` and ``recording_delay`` are minutes after the summary
    (0 for immediately), or None when that deletion is off. ``scope`` is what
    the transcript deletion removes: with ``everything`` the notes and the
    shared files go with the transcript. A period that is not known is "the
    period this deployment sets".
    """
    with_transcript = [TRANSCRIPT, CHAT_LINES]
    if transcript_delay is not None and scope != SCOPE_RAW_CONTENT:
        with_transcript += [NOTES, SHARED_FILES] if shared_files else [NOTES]
    deleted: List[Tuple[int, List[str]]] = []
    if transcript_delay is not None:
        deleted.append((transcript_delay, list(with_transcript)))
    if recording_delay is not None:
        same = [entry for entry in deleted if entry[0] == recording_delay]
        if same:
            same[0][1].append(RECORDINGS)
        else:
            deleted.append((recording_delay, [RECORDINGS]))
    deleted.sort(key=lambda entry: entry[0])
    gone = {item for _minutes, items in deleted for item in items}

    transcript_period = _smaller(transcript_days, meeting_days)
    periods = {
        SUMMARY: meeting_days,
        NOTES: transcript_period,
        TRANSCRIPT: transcript_period,
        RECORDINGS: recording_days,
        SHARED_FILES: transcript_period,
        CHAT_LINKS: meeting_days,
    }
    groups: List[Tuple[Optional[float], List[str]]] = []
    kinds = (SUMMARY, NOTES, TRANSCRIPT, RECORDINGS) + ((SHARED_FILES,) if shared_files else ())
    if transcript_delay is not None and scope == SCOPE_RAW_CONTENT:
        # The deletion keeps the chat's links as data before the chat lines go.
        kinds += (CHAT_LINKS,)
    for item in kinds:
        if item in gone:
            continue
        days = periods[item]
        for group_days, items in groups:
            if group_days == days:
                items.append(item)
                break
        else:
            groups.append((days, [item]))

    sentences = [_sentence(items, _when(minutes)) for minutes, items in deleted]
    if len(groups) == 1:
        days, items = groups[0]
        sentences.append(
            _sentence(items, f"kept for {period(days)}, unless the meeting is deleted sooner")
        )
    else:
        sentences += [_sentence(items, f"kept for {period(days)}") for days, items in groups]
        sentences.append("Each is deleted sooner if the meeting is deleted.")
    return " ".join(sentences)


def retention_text_from(
    values: Optional[Mapping[str, Any]],
    env: Optional[Mapping[str, str]] = None,
    shared_files: bool = True,
) -> str:
    """The ``{retention}`` sentences for the Retention section's resolved ``values``.

    A choice that is not one of the section's is read as off, and a scope that
    is not one as everything, as the deletion reads them. A period is the
    section's, at most the stack parameter's in the environment (``env``, by
    default the process's), as every writer of those records applies it.
    """
    values = values or {}
    env = os.environ if env is None else env
    scope = values.get("transcriptDeletionScope")
    return retention_text(
        transcript_delay=DELAY_MINUTES.get(str(values.get("transcriptDeletionAfterSummary"))),
        scope=scope if scope == SCOPE_RAW_CONTENT else SCOPE_EVERYTHING,
        recording_delay=DELAY_MINUTES.get(str(values.get("recordingDeletionAfterSummary"))),
        meeting_days=_smaller(
            _days(values.get("meetingRecordExpirationInDays")), _days(env.get(MEETING_DAYS_ENV))
        ),
        transcript_days=_smaller(
            _days(values.get("transcriptionExpirationInDays")),
            _days(env.get(TRANSCRIPT_DAYS_ENV)),
        ),
        recording_days=_days(env.get(RECORDING_DAYS_ENV)),
        shared_files=shared_files,
    )


_EMPTY_PLACEHOLDER = re.compile(r" ?\{retention\}")


def fill(text: str, retention: str) -> str:
    """``text`` with ``{retention}`` filled in.

    With no sentences to fill it with, the placeholder is removed with the
    space before it, so no gap is left. Every client that fills a notice
    applies the same rule.
    """
    if retention:
        return text.replace(PLACEHOLDER, retention)
    return _EMPTY_PLACEHOLDER.sub("", text)
