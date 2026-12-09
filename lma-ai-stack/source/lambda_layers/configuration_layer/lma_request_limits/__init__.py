# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A per-caller daily limit on the requests that start model calls for the person who asks.

Four requests are counted, together, against the signed-in user who makes them:

* a question to the meeting assistant from the meeting page's chat
  (``sendChatMessage``, strands_chat_interface);
* a question through the MCP server's ``ask_meeting_assistant`` tool
  (mcp_analytics);
* a summary regeneration (``regenerateCallSummary``, and the MCP
  ``regenerate_meeting_summary`` tool, which invokes the same function with the
  caller's identity; summary_regenerator);
* an on-demand agenda derivation (``deriveCallAgenda``, agenda_deriver).

A request spoken in the meeting with the wake phrase, the end-of-meeting summary
and the automatic agenda pass are made for nobody in particular, and are not
counted.

The limits are two settings of the Configuration page's Meeting Assistant
section: ``dailyRequestsPerUser`` (shipped as 200) for a User or a Participant
and ``dailyRequestsPerAdmin`` (shipped as 0) for an Admin. 0 means no limit.

The count is one item a caller a UTC day in the meeting table
(``EventSourcingTable``), beside the participant account counts the user
management function keeps there: ``PK = usr#<username>``,
``SK = assistant-requests#<YYYY-MM-DD>``, holding ``RequestCount`` and an
``ExpiresAfter`` two days on, after which the table's time to live removes it.
Each counting function's role may update only the ``usr#`` partitions. A
request is counted with one conditional update, so concurrent requests cannot
together pass the limit; a request refused is not counted.

A count that cannot be written for any other reason (a throttled table, a
permission missing on a deployment updated out of order) lets the request
through and logs a warning: the limit bounds ordinary use, and an outage of the
counter should not take the meeting assistant down with it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

LOGGER = logging.getLogger(__name__)

#: The configuration section and settings holding the limits.
SECTION = "meeting_assist"
USER_SETTING = "dailyRequestsPerUser"
ADMIN_SETTING = "dailyRequestsPerAdmin"
#: The limits when the configuration cannot be read: the shipped defaults.
DEFAULT_USER_LIMIT = 200
DEFAULT_ADMIN_LIMIT = 0
MAX_LIMIT = 100000

#: The count's key and attribute.
PK_PREFIX = "usr#"
SK_PREFIX = "assistant-requests#"
COUNT_ATTRIBUTE = "RequestCount"
#: How long a day's count is kept: two days, then the table's TTL removes it.
KEEP_SECONDS = 2 * 86400


class DailyLimitReached(Exception):
    """The caller has made the day's limit of requests; ``str()`` is the refusal."""

    def __init__(self, limit: int, now: float) -> None:
        self.limit = limit
        self.resets_at = next_reset(now)
        super().__init__(refusal_text(limit, now))


@dataclass(frozen=True)
class Reservation:
    """One counted request, to give back with :func:`release` if it was not made."""

    username: str
    day: str
    counted: bool


NOT_COUNTED = Reservation(username="", day="", counted=False)


def day_of(now: float) -> str:
    """The UTC day ``now`` falls in, as the count's sort key names it."""
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def count_key(username: str, day: str) -> dict:
    """The low-level DynamoDB key of a caller's count for ``day``."""
    return {"PK": {"S": f"{PK_PREFIX}{username}"}, "SK": {"S": f"{SK_PREFIX}{day}"}}


def next_reset(now: float) -> datetime:
    """The next 00:00 UTC after ``now``, when the count starts again."""
    moment = datetime.fromtimestamp(now, timezone.utc)
    return (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def refusal_text(limit: int, now: float) -> str:
    """What a caller over the limit is told: the limit, and when the count starts again."""
    left = max(
        0, int((next_reset(now) - datetime.fromtimestamp(now, timezone.utc)).total_seconds())
    )
    hours, minutes = divmod((left + 59) // 60, 60)
    wait = f"{hours} h {minutes} min" if hours else f"{minutes} min"
    noun = "request" if limit == 1 else "requests"
    return (
        f"You have made {limit} meeting assistant, summary and agenda {noun} today, the most "
        f"one person may make in a day. The count starts again at 00:00 UTC, in {wait}."
    )


def _bounded(value: Any, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return fallback
    return min(max(value, 0), MAX_LIMIT)


def daily_limit(is_admin: bool, *, read: Optional[Callable[..., Any]] = None) -> int:
    """The caller's daily limit from the Meeting Assistant section; 0 for no limit.

    Read where it is used, so a saved change applies on the section's cache tier
    (about five minutes). The shipped default when the configuration cannot be read.
    """
    setting, fallback = (
        (ADMIN_SETTING, DEFAULT_ADMIN_LIMIT) if is_admin else (USER_SETTING, DEFAULT_USER_LIMIT)
    )
    try:
        if read is None:
            # pylint: disable-next=import-outside-toplevel
            from lma_config import read_setting as read
        return _bounded(read(SECTION, setting, default=fallback), fallback)
    except Exception:  # pylint: disable=broad-except -- see the module docstring
        LOGGER.warning(
            "could not read %s › %s; using %s", SECTION, setting, fallback, exc_info=True
        )
        return fallback


def reserve(
    client: Any,
    table: str,
    username: Optional[str],
    is_admin: bool,
    *,
    now: Optional[float] = None,
    read: Optional[Callable[..., Any]] = None,
) -> Reservation:
    """Count one request against the caller's UTC day.

    Raises :class:`DailyLimitReached` when the day's limit has been made.
    Nothing is counted for a caller with no username (the backend acting on
    its own), with no limit set, or with no table named.
    """
    if not username or not table:
        return NOT_COUNTED
    limit = daily_limit(is_admin, read=read)
    if limit <= 0:
        return NOT_COUNTED
    moment = time.time() if now is None else now
    day = day_of(moment)
    try:
        client.update_item(
            TableName=table,
            Key=count_key(username, day),
            UpdateExpression="ADD #count :one SET #expires = :expires",
            ConditionExpression="attribute_not_exists(#count) OR #count < :limit",
            ExpressionAttributeNames={"#count": COUNT_ATTRIBUTE, "#expires": "ExpiresAfter"},
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":limit": {"N": str(limit)},
                ":expires": {"N": str(int(moment) + KEEP_SECONDS)},
            },
        )
    except Exception as error:  # pylint: disable=broad-except -- see the module docstring
        code = getattr(error, "response", {}).get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            LOGGER.info("Daily request limit (%d) reached for a caller", limit)
            raise DailyLimitReached(limit, moment) from error
        LOGGER.warning(
            "could not count a request against the daily limit (%s); it is let through",
            code or type(error).__name__,
        )
        return NOT_COUNTED
    return Reservation(username=username, day=day, counted=True)


def release(client: Any, table: str, reservation: Reservation) -> None:
    """Give back a request counted for one that was not made. Best effort; never raises."""
    if not reservation.counted or not table:
        return
    try:
        client.update_item(
            TableName=table,
            Key=count_key(reservation.username, reservation.day),
            UpdateExpression="ADD #count :minus",
            ConditionExpression="#count > :zero",
            ExpressionAttributeNames={"#count": COUNT_ATTRIBUTE},
            ExpressionAttributeValues={":minus": {"N": "-1"}, ":zero": {"N": "0"}},
        )
    except Exception:  # pylint: disable=broad-except -- see the docstring
        LOGGER.warning(
            "could not give back a request counted against the daily limit", exc_info=True
        )


__all__ = [
    "ADMIN_SETTING",
    "COUNT_ATTRIBUTE",
    "DEFAULT_ADMIN_LIMIT",
    "DEFAULT_USER_LIMIT",
    "DailyLimitReached",
    "KEEP_SECONDS",
    "NOT_COUNTED",
    "PK_PREFIX",
    "Reservation",
    "SECTION",
    "SK_PREFIX",
    "USER_SETTING",
    "count_key",
    "daily_limit",
    "day_of",
    "next_reset",
    "refusal_text",
    "release",
    "reserve",
]
