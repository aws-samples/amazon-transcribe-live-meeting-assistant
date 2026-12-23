# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Which published messages a subscriber receives, as AppSync's resolvers decided.

``subscription_map.json`` gives each subscription field a family:

* A (``subscription.js``) -- an Admin receives every message; anyone else a
  message whose ``Owner`` is them or whose published SharedWith (``"[a, b]"``)
  has them as a whole entry. ``appsync_filter`` returns the filter
  subscription.js set, which lma-ai-stack/test holds to the one AppSync
  rendered; ``matches`` applies the same rule to a message.
* B (``meetingAccess.js``) -- the meeting was checked when subscribing; a chat
  message is delivered only to the person who asked (``Requester``), for an
  Admin as for anyone else.
* C (``participantTranscriptSubscription.js``) -- a Participant's transcript:
  the meeting, not an assistant channel, and the Participant a SharedWith entry.
* D (``unshareCallSubscription.js``) -- an unshare notice, matched on a whole
  SharedWith entry (AppSync matched a substring of the text).

As in AppSync, every argument the subscriber gave is also matched against the
message field of the same name; for chat (family B) and C the resolver's own
filter names them.
"""

from __future__ import annotations

from typing import Any, Mapping

from lma_access import shared_with_entries

SEPARATORS = ("[", "]", ",")
ASSISTANT_CHANNELS = ("AGENT_ASSISTANT", "CHAT_ASSISTANT")


def _has_separator(username: Any) -> bool:
    return isinstance(username, str) and any(s in username for s in SEPARATORS)


def appsync_filter(identity: Mapping[str, Any] | None) -> dict | None:
    """The filter ``subscription.js`` sets for ``identity`` (None for an Admin)."""
    identity = identity or {}
    groups = identity.get("groups")
    if isinstance(groups, list) and "Admin" in groups:
        return None
    username = identity.get("username")
    rules: list = [{"Owner": {"eq": username}}]
    if isinstance(username, str) and not _has_separator(username):
        rules += [
            {"SharedWith": {"eq": f"[{username}]"}},
            {"SharedWith": {"beginsWith": f"[{username}, "}},
            {"SharedWith": {"contains": f", {username}, "}},
            {"SharedWith": {"contains": f", {username}]"}},
        ]
    return {"or": rules}


def chat_filter(arguments: Mapping[str, Any], username: str) -> dict:
    """The filter ``meetingAccess.js`` sets on a chat subscription."""
    found = {"Requester": {"eq": username}}
    if arguments.get("CallId"):
        found["CallId"] = {"eq": arguments["CallId"]}
    if arguments.get("MessageId"):
        found["MessageId"] = {"eq": arguments["MessageId"]}
    return found


def is_owner_or_entry(message: Mapping[str, Any], username: str | None) -> bool:
    """Family A's rule: the message's Owner, or a whole entry of its SharedWith."""
    if not isinstance(username, str) or not username:
        return False
    if message.get("Owner") == username:
        return True
    return username in shared_with_entries(message.get("SharedWith"))


def _arguments_match(arguments: Mapping[str, Any], message: Mapping[str, Any]) -> bool:
    for name, value in (arguments or {}).items():
        if value is None:
            continue
        if message.get(name) != value:
            return False
    return True


def matches(
    plan: Mapping[str, Any], subscription: Mapping[str, Any], message: Mapping[str, Any]
) -> bool:
    """Whether ``message`` (the published, projected item) reaches ``subscription``.

    ``plan`` is the field's entry of ``subscription_map.json``; ``subscription``
    holds the subscriber's ``Username``, ``Role`` and ``Args``.
    """
    if not isinstance(message, Mapping):
        return False
    family = plan.get("family")
    username = subscription.get("Username")
    role = subscription.get("Role")
    arguments = subscription.get("Args") or {}
    if not _arguments_match(arguments, message):
        return False
    if family == "A":
        return role == "Admin" or is_owner_or_entry(message, username)
    if family == "B":
        if plan.get("requester"):
            return isinstance(username, str) and message.get("Requester") == username
        return True
    if family == "C":
        if message.get("Channel") in ASSISTANT_CHANNELS:
            return False
        return isinstance(username, str) and username in shared_with_entries(
            message.get("SharedWith")
        )
    if family == "D":
        return isinstance(username, str) and username in shared_with_entries(
            message.get("SharedWith")
        )
    return False


def apply_appsync_filter(rules: Mapping[str, Any] | None, message: Mapping[str, Any]) -> bool:
    """AppSync's filter operators on a message (eq, ne, beginsWith, contains,
    notContains, in, notIn; ``or`` of groups, and the fields of a group ANDed),
    for holding ``matches`` to the filters the resolvers set."""
    if rules is None:
        return True
    if "or" in rules:
        groups = rules["or"]
        rest = {k: v for k, v in rules.items() if k != "or"}
        return apply_appsync_filter(rest, message) and any(
            apply_appsync_filter(group, message) for group in groups
        )
    for name, condition in rules.items():
        value = message.get(name)
        for op, operand in condition.items():
            if op == "eq" and value != operand:
                return False
            if op == "ne" and value == operand:
                return False
            if op == "beginsWith" and not (isinstance(value, str) and value.startswith(operand)):
                return False
            if op == "contains" and not (isinstance(value, str) and operand in value):
                return False
            if op == "notContains" and isinstance(value, str) and operand in value:
                return False
            if op == "in" and value not in operand:
                return False
            if op == "notIn" and value in operand:
                return False
    return True
