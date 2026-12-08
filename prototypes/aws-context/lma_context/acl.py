"""Map LMA's meeting access model onto document ACLs for AWS Context.

LMA grants read access to a meeting to its ``Owner`` and to every entry of its
``SharedWith`` list (plus the Admin group, which LMA itself handles). Both hold
email addresses, and the user pool's ``email`` attribute is verified and not
mutable, so they are the same identifier a Bedrock Managed Knowledge Base
matches a document ACL against.

The mapping is therefore one ``USER``/``ALLOW`` entry per reader. Everyone else
is denied by default: a Managed Knowledge Base document returns only to
principals its ACL allows, and a document published with no ACL is never
returned to anyone.

Deliberate choices, each a question for the issue:

* The Admin group is not mapped. An LMA Admin reads every meeting inside LMA;
  that standing does not follow them into other applications.
* Participant accounts (guests) are left out by default, so content leaves the
  deployment only for its Users and Admins. ``include_participants=True`` mirrors
  LMA exactly.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable

# Context write paths (CreateChangeSet, PutTrace) take at most 100 ACL entries.
# The Managed Knowledge Base document limit is not documented yet; use the same
# bound until it is confirmed.
MAX_ACL_ENTRIES = 100

PARTICIPANT_ROLE = "Participant"

_EMAIL = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")


class AclTooLarge(ValueError):
    """The meeting has more readers than one document ACL can name."""


def normalize_email(value: object) -> str:
    """The address lower-cased and trimmed, or "" when it is not an address."""
    if not isinstance(value, str):
        return ""
    candidate = value.strip().lower()
    return candidate if _EMAIL.match(candidate) else ""


def shared_with_entries(value: object) -> list[str]:
    """The entries of a stored SharedWith value: a list, or a comma-separated string.

    LMA rows hold SharedWith as a comma-separated string; the GraphQL input and
    some older rows use a list, and a published value can look like "[a, b]".
    """
    if value is None:
        return []
    if isinstance(value, str):
        parts: Iterable[object] = value.strip().strip("[]").split(",")
    elif isinstance(value, (list, tuple, set)):
        parts = value
    else:
        return []
    return [email for email in (normalize_email(p) for p in parts) if email]


def meeting_readers(
    record: dict,
    *,
    include_participants: bool = False,
    role_of: Callable[[str], str] | None = None,
) -> list[str]:
    """The addresses allowed to read a meeting's published content, owner first.

    An empty list means the meeting must not be published, or, if it was, must
    be removed: it has no owner LMA can name.
    """
    owner = normalize_email(record.get("Owner"))
    if not owner:
        return []
    readers = [owner]
    for email in shared_with_entries(record.get("SharedWith")):
        if email in readers:
            continue
        if not include_participants:
            if role_of is None:
                # The role cannot be checked, so the entry is left out.
                continue
            if role_of(email) == PARTICIPANT_ROLE:
                continue
        readers.append(email)
    if len(readers) > MAX_ACL_ENTRIES:
        raise AclTooLarge(f"{len(readers)} readers; one document ACL names at most {MAX_ACL_ENTRIES}")
    return readers


def inline_acl(readers: list[str]) -> list[dict]:
    """The ACL as IngestKnowledgeBaseDocuments takes it inline (lower-case field names)."""
    return [{"name": email, "type": "USER", "access": "ALLOW"} for email in readers]


def acl_digest(readers: list[str]) -> str:
    """A stable digest of a reader set, to tell whether a published ACL is current."""
    canonical = json.dumps(sorted(readers), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
