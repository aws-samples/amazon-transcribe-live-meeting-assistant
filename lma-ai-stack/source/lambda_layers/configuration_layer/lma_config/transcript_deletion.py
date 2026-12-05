# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Whether, and how soon, a meeting's transcript is deleted once it is summarized.

The Retention section's ``transcriptDeletionAfterSummary`` setting. It has no
stack parameter: the configuration seeder ships it set to ``off`` in the
deployment's baseline (``configuration_seeder/defaults/Retention.json``), and
an Admin changes it on the Configuration page. Read by the transcript deletion
function, which acts on it, and by every writer of transcript segments, which
gives each segment a short expiry while deletion is on so that DynamoDB's own
expiry still removes it if the deletion never ran.
"""

import logging
from typing import TYPE_CHECKING, Any, Mapping, Optional

from .parameters import _shared_store

if TYPE_CHECKING:
    from .store import ConfigurationStore

LOGGER = logging.getLogger(__name__)

SECTION = "retention"
SETTING = "transcriptDeletionAfterSummary"

#: Each choice, as minutes after the summary is written; None is off.
DELAY_MINUTES = {
    "off": None,
    "immediately": 0,
    "after_15_minutes": 15,
    "after_30_minutes": 30,
    "after_60_minutes": 60,
}

#: How long the deletion waits for a summary that has not arrived, counted from
#: the end of the meeting, before the chosen delay starts counting anyway.
SUMMARY_WAIT_MINUTES = 60

#: The longest a transcript segment is given to live while deletion is on: the
#: expiry DynamoDB applies if the scheduled deletion never ran. Long enough
#: that a segment written at the start of a long meeting is still there when
#: the meeting is summarized.
SEGMENT_EXPIRY_LIMIT_DAYS = 2.0


def deletion_delay_minutes(*, store: Optional["ConfigurationStore"] = None) -> Optional[int]:
    """Minutes after the summary at which the transcript is deleted, or None when off.

    The section's resolved value: an Admin's choice, else the shipped ``off``.
    With no configuration table named, off. A value that is not one of the
    choices is read as off and logged; the schema refuses to save one.

    Raises:
        The store's errors when the section cannot be read, so that a caller
        deciding whether to delete does not take an unreadable setting for off.
    """
    reader = store if store is not None else _shared_store()
    if reader is None:
        return None
    choice = reader.get_section(SECTION).values.get(SETTING, "off")
    if choice not in DELAY_MINUTES:
        LOGGER.warning(
            "%s › %s is %r, which is not a choice; reading it as off", SECTION, SETTING, choice
        )
        return None
    return DELAY_MINUTES[choice]


# ── what the deletion removes ──────────────────────────────────────────────

#: The Retention section's ``transcriptDeletionScope`` setting: what a
#: transcript deletion removes.
SCOPE_SETTING = "transcriptDeletionScope"
#: The transcript and everything drawn from it: its segments and files, live
#: guidance, whiteboards, chat attachments, assistant conversation attachments
#: and prepared archives. The shipped choice.
SCOPE_EVERYTHING = "everything"
#: The transcript itself: its segments and files, and live guidance. The
#: whiteboards, chat attachments, assistant conversation attachments and the
#: links shared in the meeting chat are kept.
SCOPE_RAW_CONTENT = "raw_content"
SCOPES = (SCOPE_EVERYTHING, SCOPE_RAW_CONTENT)

#: The meeting record's attribute naming the scope a deletion ran with. A
#: meeting whose transcript was deleted without it, by an earlier version, was
#: deleted with everything.
MEETING_SCOPE_FIELD = "TranscriptDeletionScope"


def deletion_scope(*, store: Optional["ConfigurationStore"] = None) -> str:
    """What a transcript deletion run now removes: one of SCOPES.

    The section's resolved value: an Admin's choice, else the shipped
    ``everything``. With no configuration table named, ``everything``. A value
    that is not one of the choices is read as ``everything`` and logged.

    Raises:
        The store's errors when the section cannot be read.
    """
    reader = store if store is not None else _shared_store()
    if reader is None:
        return SCOPE_EVERYTHING
    choice = reader.get_section(SECTION).values.get(SCOPE_SETTING, SCOPE_EVERYTHING)
    if choice not in SCOPES:
        LOGGER.warning(
            "%s › %s is %r, which is not a choice; reading it as %s",
            SECTION,
            SCOPE_SETTING,
            choice,
            SCOPE_EVERYTHING,
        )
        return SCOPE_EVERYTHING
    return choice


def recorded_scope(meeting: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The scope the meeting's transcript was deleted with, or None while it is kept.

    ``meeting`` is the meeting record as a plain mapping. A deletion that
    recorded no scope, or one that is not a choice, removed everything.
    """
    if not meeting or not meeting.get("TranscriptDeletedAt"):
        return None
    scope = meeting.get(MEETING_SCOPE_FIELD)
    return scope if scope in SCOPES else SCOPE_EVERYTHING


def drawn_content_deleted(meeting: Optional[Mapping[str, Any]]) -> bool:
    """Whether what is drawn from the meeting's transcript was deleted with it.

    True once the transcript was deleted with the ``everything`` scope: the
    whiteboards, chat attachments and assistant conversation attachments are
    gone. False while the transcript is kept, and after a ``raw_content``
    deletion, which keeps them.
    """
    return recorded_scope(meeting) == SCOPE_EVERYTHING


# The names the package exports them under.
TRANSCRIPT_DELETION_SCOPES = SCOPES
TRANSCRIPT_SCOPE_EVERYTHING = SCOPE_EVERYTHING
TRANSCRIPT_SCOPE_RAW_CONTENT = SCOPE_RAW_CONTENT
