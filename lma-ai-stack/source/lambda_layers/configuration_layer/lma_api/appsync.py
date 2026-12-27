# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the ports of the AppSync resolvers (``lma_api.ops``) are written against.

Each port is a Python function per template, taking the same context the
template read (``Context``: ``arguments``, ``identity``, ``stash``, ``prev``,
``result``, ``error``, ...) and returning the value the template rendered: for a
request template, the DynamoDB request document AppSync would have sent (in
AppSync's form, typed values and all), and for a response template the field's
value. So each port can be compared with what AppSync's evaluate API renders
for the same context (the fixtures in lma-ai-stack/test/fixtures/appsync_evaluated).

``util`` here is the part of ``$util`` / ``util`` the templates use, with the
same outputs: ``to_dynamodb`` gives ``{"N": 5}`` and ``{"NULL": None}`` as
AppSync does, the clock and ``auto_id`` can be fixed for tests, and
``error``/``unauthorized`` raise ``AppSyncError``, which carries the message and
type ``$util.error`` names. ``EarlyReturn`` is ``#return`` and
``runtime.earlyReturn``.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable


class AppSyncError(Exception):
    """``$util.error(message, type, data, info)``: the field fails with this error."""

    def __init__(
        self,
        message: str,
        error_type: str | None = None,
        data: Any = None,
        info: Any = None,
        status: int | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.data = data
        self.info = info
        #: The REST status, when the error's source states it (a backend's
        #: ``statusCode``); otherwise the dispatcher reads it from ``error_type``.
        self.status = status


class EarlyReturn(Exception):
    """``#return(value)`` / ``runtime.earlyReturn(value)``: skip the data source."""

    def __init__(self, value: Any = None):
        super().__init__("early return")
        self.value = value


class Context:
    """The resolver context a template reads (``$ctx`` / ``ctx``)."""

    def __init__(
        self,
        arguments: dict | None = None,
        identity: dict | None = None,
        *,
        source: Any = None,
        stash: dict | None = None,
        prev: dict | None = None,
        result: Any = None,
        error: dict | None = None,
        info: dict | None = None,
        request: dict | None = None,
        env: dict | None = None,
    ) -> None:
        #: Not part of AppSync's context: the values the templates' !Sub filled
        #: in (table names, MeetingRecordExpirationInDays), from Runtime.config.
        self.env = env if env is not None else {}
        self.arguments = arguments if arguments is not None else {}
        self.identity = identity
        self.source = source
        self.stash = stash if stash is not None else {}
        self.prev = prev if prev is not None else {}
        self.result = result
        self.error = error
        self.info = info if info is not None else {}
        self.request = request if request is not None else {"headers": {}}

    @property
    def args(self) -> dict:
        return self.arguments

    @classmethod
    def from_dict(cls, data: dict) -> "Context":
        return cls(
            data.get("arguments") if "arguments" in data else data.get("args"),
            data.get("identity"),
            source=data.get("source"),
            stash=dict(data.get("stash") or {}),
            prev=data.get("prev"),
            result=data.get("result"),
            error=data.get("error"),
            info=data.get("info"),
            request=data.get("request"),
        )

    def to_dict(self) -> dict:
        return {
            "arguments": self.arguments,
            "identity": self.identity,
            "source": self.source,
            "stash": self.stash,
            "prev": self.prev,
            "result": self.result,
            "error": self.error,
            "info": self.info,
            "request": self.request,
        }


class _Util:
    """The ``$util`` functions the templates use."""

    def __init__(self) -> None:
        self._now: Callable[[], float] = time.time
        self._auto_id: Callable[[], str] = lambda: str(uuid.uuid4())

    # ── test hooks ──────────────────────────────────────────────────────────
    def fix_clock(self, now: Callable[[], float] | float | None) -> None:
        """Fix the clock (``None`` restores the real one)."""
        if now is None:
            self._now = time.time
        elif callable(now):
            self._now = now
        else:
            self._now = lambda: float(now)

    def fix_auto_id(self, make: Callable[[], str] | None) -> None:
        self._auto_id = make or (lambda: str(uuid.uuid4()))

    # ── errors ──────────────────────────────────────────────────────────────
    @staticmethod
    def error(message: Any, error_type: str | None = None, data: Any = None, info: Any = None):
        raise AppSyncError(str(message), error_type, data, info)

    @staticmethod
    def unauthorized():
        raise AppSyncError("Unauthorized", "Unauthorized")

    # ── time and ids ────────────────────────────────────────────────────────
    def now_epoch_seconds(self) -> int:
        return int(self._now())

    def now_epoch_millis(self) -> int:
        return int(self._now() * 1000)

    def now_iso8601(self) -> str:
        return self.epoch_millis_to_iso(self.now_epoch_millis())

    @staticmethod
    def epoch_millis_to_iso(millis: int) -> str:
        moment = datetime.fromtimestamp(millis / 1000, tz=timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(millis) % 1000:03d}Z"

    def auto_id(self) -> str:
        return self._auto_id()

    # ── values ──────────────────────────────────────────────────────────────
    @staticmethod
    def is_null(value: Any) -> bool:
        return value is None

    @staticmethod
    def is_null_or_blank(value: Any) -> bool:
        return value is None or (isinstance(value, str) and value.strip() == "")

    @staticmethod
    def is_null_or_empty(value: Any) -> bool:
        return value is None or (isinstance(value, str) and value == "")

    @staticmethod
    def default_if_null(value: Any, default: Any) -> Any:
        return default if value is None else value

    @staticmethod
    def default_if_null_or_blank(value: Any, default: Any) -> Any:
        return default if _Util.is_null_or_blank(value) else value

    @staticmethod
    def default_if_null_or_empty(value: Any, default: Any) -> Any:
        return default if _Util.is_null_or_empty(value) else value

    @staticmethod
    def is_string(value: Any) -> bool:
        return isinstance(value, str)

    @staticmethod
    def is_list(value: Any) -> bool:
        return isinstance(value, (list, tuple))

    @staticmethod
    def is_map(value: Any) -> bool:
        return isinstance(value, dict)

    @staticmethod
    def is_number(value: Any) -> bool:
        return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)

    @staticmethod
    def matches(pattern: str, text: Any) -> bool:
        """Java's ``String.matches``: the whole text matches the pattern."""
        return isinstance(text, str) and re.fullmatch(pattern, text, flags=re.S) is not None

    # ── DynamoDB values ─────────────────────────────────────────────────────
    @staticmethod
    def to_dynamodb(value: Any) -> dict:
        """``$util.dynamodb.toDynamoDB``: a value in DynamoDB's typed JSON."""
        if value is None:
            return {"NULL": None}
        if isinstance(value, bool):
            return {"BOOL": value}
        if isinstance(value, str):
            return {"S": value}
        if isinstance(value, Decimal):
            value = int(value) if value == value.to_integral_value() else float(value)
        if isinstance(value, (int, float)):
            return {"N": value}
        if isinstance(value, dict):
            return {"M": {k: _Util.to_dynamodb(v) for k, v in value.items()}}
        if isinstance(value, (list, tuple)):
            return {"L": [_Util.to_dynamodb(v) for v in value]}
        if isinstance(value, (set, frozenset)):
            return {"SS": sorted(value)}
        raise TypeError(f"cannot convert {type(value).__name__} to a DynamoDB value")

    @staticmethod
    def to_map_values(values: dict) -> dict:
        """``$util.dynamodb.toMapValues``: each value of a map in typed JSON."""
        return {k: _Util.to_dynamodb(v) for k, v in (values or {}).items()}

    @staticmethod
    def to_string_set(values: Any) -> dict:
        return {"SS": list(values)}

    @staticmethod
    def to_string(value: str) -> dict:
        return {"S": value}


util = _Util()


def java_split(text: str, separator: str) -> list:
    """Java's ``String.split`` with a literal one-character separator: trailing
    empty strings are dropped (leading ones kept)."""
    parts = text.split(separator)
    while parts and parts[-1] == "":
        parts.pop()
    return parts if parts else ([""] if text == "" else [])


def java_trim(text: str) -> str:
    """Java's ``String.trim``: characters up to U+0020 removed from both ends."""
    start, end = 0, len(text)
    while start < end and ord(text[start]) <= 0x20:
        start += 1
    while end > start and ord(text[end - 1]) <= 0x20:
        end -= 1
    return text[start:end]


def interpolate(value: Any, reference: str) -> str:
    """``value`` as VTL renders it inside a string (``"c#${ctx.args.CallId}"``).

    A null reference renders as its own text (``${ctx.args.CallId}``), which is
    what AppSync's VTL does; ``reference`` is that text. Booleans render as
    ``true``/``false``, other values as their text.
    """
    if value is None:
        return reference
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
