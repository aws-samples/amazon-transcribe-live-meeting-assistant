# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may read a meeting, by the rule the AppSync resolvers apply.

One Python copy of the access rule of ``getCall.response.vtl`` and
``meetingAccess.js``, for the REST dispatcher (``lma_api``) and the realtime
publisher (``lma_realtime``):

* a backend role (IAM credentials of an assumed role) may read any meeting;
* an Admin may read any meeting;
* any other signed-in caller may read a meeting they own or that is shared
  with them, by a whole canonical SharedWith entry;
* a Participant reads a meeting as a SharedWith entry only, never as its owner
  (``meetingAccess.js``, the chat and Participant subscriptions).

``shared_with_entries`` below is the same text as in every Lambda that reads
SharedWith; ``lma-ai-stack/test/test_shared_with_access.py`` holds the copies
to one another and to the templates' rule.
"""

from __future__ import annotations

from typing import Any, Mapping

# BEGIN shared_with_entries -- one text in every Lambda that reads SharedWith;
# lma-ai-stack/test/test_shared_with_access.py holds the copies to it.
# The entries of a SharedWith value, read as the AppSync resolvers read them
# (the "SharedWith entries" VTL block and sharedWithEntries in the JS
# resolvers): a list, tuple or set holds one entry per string element, and a
# string -- comma-separated or "[a, b]" -- is split at every "[", "]" and ",".
# Those three characters only ever separate entries, so a list element that
# contains one is not an entry. Each entry is put in its canonical form
# (canonical_recipient) and empty ones dropped; membership is then a
# comparison of whole canonical entries.
#: The Unicode categories canonical_recipient removes from both ends of an
#: entry: separators (Zs, Zl, Zp), control (Cc) and format (Cf) characters, the
#: classes the templates' [\p{Z}\p{Cc}\p{Cf}] names.
RECIPIENT_LAYOUT_CATEGORIES = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})


def canonical_recipient(text: str) -> str:
    """``text`` without separator, control or format characters at either end."""
    import unicodedata

    start, end = 0, len(text)
    while start < end and unicodedata.category(text[start]) in RECIPIENT_LAYOUT_CATEGORIES:
        start += 1
    while end > start and unicodedata.category(text[end - 1]) in RECIPIENT_LAYOUT_CATEGORIES:
        end -= 1
    return text[start:end]


def shared_with_entries(value: object) -> list:
    """The canonical, non-empty entries of a SharedWith value."""
    if isinstance(value, str):
        parts = value.replace("[", ",").replace("]", ",").split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = [
            part
            for part in value
            if isinstance(part, str) and not any(separator in part for separator in "[],")
        ]
    else:
        return []
    entries = [canonical_recipient(part) for part in parts]
    return [entry for entry in entries if entry]


# END shared_with_entries


def published_shared_with(value: object) -> object:
    """SharedWith as every published message carries it: ``"[a, b]"``.

    The "SharedWith published" block of the templates and ``publishedSharedWith``
    in the JS resolvers: the canonical entries, joined by ``", "`` inside
    brackets. A value with no entries is returned as it is.
    """
    entries = shared_with_entries(value)
    if not entries:
        return value
    return "[" + ", ".join(entries) + "]"


def is_backend_role(identity: Mapping[str, Any] | None) -> bool:
    """An IAM caller with the credentials of an assumed role (a Lambda, a task)."""
    arn = (identity or {}).get("userArn")
    return isinstance(arn, str) and ":assumed-role/" in arn


def groups(identity: Mapping[str, Any] | None) -> list:
    found = (identity or {}).get("groups")
    return [g for g in found if isinstance(g, str)] if isinstance(found, list) else []


def is_admin(identity: Mapping[str, Any] | None) -> bool:
    return "Admin" in groups(identity)


def is_participant(identity: Mapping[str, Any] | None) -> bool:
    return "Participant" in groups(identity) and not is_admin(identity)


def username(identity: Mapping[str, Any] | None) -> str | None:
    name = (identity or {}).get("username")
    return name if isinstance(name, str) and name else None


def is_shared_with(meeting: Mapping[str, Any] | None, name: str | None) -> bool:
    if not meeting or not name:
        return False
    return name in shared_with_entries(meeting.get("SharedWith"))


def is_owner(meeting: Mapping[str, Any] | None, name: str | None) -> bool:
    return bool(meeting) and bool(name) and meeting.get("Owner") == name


def can_read_meeting(
    identity: Mapping[str, Any] | None,
    meeting: Mapping[str, Any] | None,
    *,
    participant_as_entry_only: bool = False,
) -> bool:
    """Whether ``identity`` may read ``meeting`` (a meeting row, or None).

    getCall's rule (``participant_as_entry_only=False``): a backend role, an
    Admin, the owner or a SharedWith entry. meetingAccess.js's rule
    (``participant_as_entry_only=True``) is the same, except that a Participant
    is admitted as a SharedWith entry only.
    """
    if is_backend_role(identity) or is_admin(identity):
        return True
    name = username(identity)
    if meeting is None or name is None:
        return False
    if is_shared_with(meeting, name):
        return True
    if participant_as_entry_only and is_participant(identity):
        return False
    return is_owner(meeting, name)
