# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who made an administrative change, and when: a log line and an audit entry.

The User Management page's account changes (``createUser``, ``setUserRole``,
``deleteUser``, ``setUserAccountNames``), the Participant accounts an Admin or
a meeting's owner creates from a meeting page (``createParticipantAccounts``,
one entry per account), the MCP server changes
(``installMCPServer``, ``updateMCPServer``, ``uninstallMCPServer``,
``updateMCPServerCredentials``, ``importMCPServerLibrary``, and an MCP
server's OAuth sign-in, ``handleOAuthCallback``) and the meeting
assistant skill changes (``createSkill``, ``updateSkill``, ``deleteSkill``,
``importSkill``, ``importSkillLibrary``), and the custom vocabulary
suggestion decisions (``acceptVocabularySuggestions``,
``rejectVocabularySuggestions``) each call :func:`record` once the change is
made. It does two things:

* It logs one line at INFO, ``admin action: {...}``, whose JSON names the
  action, the actor, the target and the time, in the function's own log group.
* When the function is given the meetings table (``EVENT_SOURCING_TABLE``), it
  writes the same entry there, under ``PK = admaudit#<YYYY-MM>`` and ``SK =
  <time>#<id>``, expiring with the meeting records' retention
  (``ExpiresAfter``, from ``MEETING_RECORD_EXPIRATION_IN_DAYS``). Each
  function's role may write only under ``admaudit#``.

The actor is the identity the configuration store records as a revision's
``CreatedBy`` and a profile's ``UpdatedBy`` (docs/configuration-store.md): the
caller's email address, or their Cognito username where the token carries none,
read from the identity block AppSync builds from the verified token and never
from the request. An IAM-signed caller (the LMA SDK and CLI) is named by its
principal's ARN.

An entry holds only what the caller passes as ``details``, and never a field
named in :data:`WITHHELD_DETAILS` (an MCP server's credentials, whatever a
caller passes): those are dropped before anything is logged or written.

:func:`record` never raises. The change has already been made when it is
called, so a write that fails is logged as a warning and the change is
answered as made; the log line is written first, so it is there either way.

Pure Python with the boto3 that ships with the Lambda runtime.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

LOGGER = logging.getLogger(__name__)

#: How every audit entry's partition key starts; each function's role may write
#: only under it.
AUDIT_PREFIX = "admaudit#"
#: The fields a details mapping may never carry into a log line or an entry.
WITHHELD_DETAILS = frozenset(
    {"AuthConfig", "ImportedAuth", "ImportedAuthSettings", "password", "Password", "Secret"}
)
#: The longest text kept for any one value.
MAX_TEXT = 256
#: The most values kept in a list.
MAX_LIST = 50
#: The actor recorded when the identity block names nobody.
UNKNOWN_ACTOR = "unknown"
#: How :func:`reference` records a value that holds a URL.
URL_REFERENCE_PREFIX = "endpoint-sha256:"
_URL = re.compile(r"https?://", re.IGNORECASE)


def reference(value: Any) -> str:
    """``value`` as an entry may hold it as a target or a name: never a URL.

    An MCP server's id can be its own endpoint URL (the MCP Servers page and the
    library import use the endpoint as the id of a server with no registry
    name), and so can its name, and an endpoint URL can carry a key. A value
    holding ``http://`` or ``https://`` is recorded as :data:`URL_REFERENCE_PREFIX`
    and the first 16 hex digits of its SHA-256 digest, which matches it to the
    server's record (hash the record's ServerId) without holding the URL. Any
    other value is returned as text.
    """
    text = "" if value is None else str(value)
    if _URL.search(text):
        return URL_REFERENCE_PREFIX + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return text


def actor_of(event: Mapping[str, Any]) -> str:
    """Who made the request, from the AppSync identity block only.

    The configuration store's identity (configuration_revisions_resolver
    ``_caller``): the email address, else the Cognito username, else the
    subject. An IAM-signed request is named by its principal's ARN.
    """
    identity = event.get("identity") or {}
    if not isinstance(identity, Mapping):
        return UNKNOWN_ACTOR
    claims = identity.get("claims") or {}
    if identity.get("userArn") and not claims:
        return str(identity["userArn"])[:MAX_TEXT]
    return str(
        claims.get("email")
        or claims.get("cognito:username")
        or identity.get("username")
        or claims.get("sub")
        or UNKNOWN_ACTOR
    )[:MAX_TEXT]


def _clean(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(v) for v in list(value)[:MAX_LIST] if not isinstance(v, (dict, list))]
    return str(value)[:MAX_TEXT]


def clean_details(details: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """``details`` with withheld fields dropped and every value made a short scalar or list."""
    if not details:
        return {}
    return {
        str(key): _clean(value)
        for key, value in details.items()
        if str(key) not in WITHHELD_DETAILS and not isinstance(value, Mapping)
    }


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _attribute(value: Any) -> Dict[str, Any]:
    """A cleaned value in DynamoDB's attribute form."""
    if value is None:
        return {"NULL": True}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    if isinstance(value, list):
        return {"L": [_attribute(v) for v in value]}
    return {"S": str(value)}


_CLIENT: Any = None


def default_client() -> Any:
    """The DynamoDB client entries are written with, made once per container."""
    global _CLIENT  # pylint: disable=global-statement
    if _CLIENT is None:
        import boto3  # pylint: disable=import-outside-toplevel

        _CLIENT = boto3.client("dynamodb")
    return _CLIENT


def record(  # pylint: disable=too-many-arguments
    action: str,
    target: str,
    actor: str,
    *,
    details: Optional[Mapping[str, Any]] = None,
    table: str = "",
    expiration_days: Optional[float] = None,
    client: Any = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Log an administrative change and, with ``table``, keep it as an audit entry.

    ``action`` is a dotted name such as ``user.set_role``; ``target`` names what
    was changed (an account's username, an MCP server's id, a skill's id). The
    answer is the entry as logged, with ``Stored`` saying whether it was
    written to the table.
    """
    moment = now or datetime.now(timezone.utc)
    audit_id = f"{moment.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(6)}"
    entry: Dict[str, Any] = {
        "AuditId": audit_id,
        "Action": str(action)[:MAX_TEXT],
        "Actor": str(actor or UNKNOWN_ACTOR)[:MAX_TEXT],
        "Target": str(target or "")[:MAX_TEXT],
        "At": _iso(moment),
    }
    cleaned = clean_details(details)
    if cleaned:
        entry["Details"] = cleaned
    LOGGER.info("admin action: %s", json.dumps(entry, sort_keys=True))
    entry["Stored"] = False
    if not table:
        return entry
    item: Dict[str, Any] = {
        "PK": {"S": f"{AUDIT_PREFIX}{moment.astimezone(timezone.utc).strftime('%Y-%m')}"},
        "SK": {"S": f"{entry['At']}#{audit_id}"},
        "AuditId": {"S": audit_id},
        "Action": {"S": entry["Action"]},
        "Actor": {"S": entry["Actor"]},
        "Target": {"S": entry["Target"]},
        "At": {"S": entry["At"]},
    }
    if cleaned:
        item["Details"] = {"M": {k: _attribute(v) for k, v in cleaned.items()}}
    if expiration_days is not None and expiration_days > 0:
        item["ExpiresAfter"] = {"N": str(int(moment.timestamp() + expiration_days * 86400))}
    try:
        client = client or default_client()
        client.put_item(TableName=table, Item=item, ConditionExpression="attribute_not_exists(PK)")
    except Exception:  # pylint: disable=broad-except
        # The change is made; only its audit entry is missing, and the log line
        # above still names it.
        LOGGER.warning("Could not keep the audit entry %s of %s", audit_id, entry["Action"])
        return entry
    entry["Stored"] = True
    return entry
