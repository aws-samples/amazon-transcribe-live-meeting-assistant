# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the browser-driven probes share about how the web UI talks to the API.

* ``new_context(browser, **kwargs)``: a Playwright browser context, with the
  web UI's realtime mode chosen by ``LMA_REALTIME_MODE`` (``poll`` or
  ``websocket``): the context sets ``localStorage['lma.realtimeMode']`` before
  any page script runs, which the UI's realtime client reads when it starts.
  Unset, the UI uses the mode the stack configured. ``make
  integ-tests-poll-mode`` runs the meeting-page probes with ``poll``.
* ``api_operation(url, body)``: the API field a request from the page calls,
  whether the page uses the REST API (``POST <apiBaseUrl>/op/<field>``) or
  AppSync (a GraphQL body), so a probe can list what a page asked for.
* ``SocketLog``: the WebSocket connections a page opened, with the number of
  frames each received, so a probe can tell which realtime endpoint delivered
  the page's live updates.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

REALTIME_MODE_ENV = "LMA_REALTIME_MODE"
REALTIME_MODE_KEY = "lma.realtimeMode"
REALTIME_MODES = ("poll", "websocket")

_OPERATION = re.compile(r"^\s*(?:query|mutation|subscription)\s+\w*\s*(?:\([^)]*\))?\s*\{\s*(?:\w+\s*:\s*)?(\w+)")
_REST_PATH = re.compile(r"/op/([A-Za-z_][A-Za-z0-9_]*)$")


def realtime_mode() -> str | None:
    """The realtime mode ``LMA_REALTIME_MODE`` asks for, or None (the stack's own)."""
    value = (os.environ.get(REALTIME_MODE_ENV) or "").strip().lower()
    if not value:
        return None
    if value not in REALTIME_MODES:
        raise ValueError(f"{REALTIME_MODE_ENV}={value!r} is not one of {', '.join(REALTIME_MODES)}")
    return value


def init_script(mode: str) -> str:
    """The script that sets the UI's realtime mode before the page's own scripts run."""
    return (
        "try { window.localStorage.setItem("
        f"{json.dumps(REALTIME_MODE_KEY)}, {json.dumps(mode)}"
        ") } catch (e) { /* a page without storage (about:blank) */ }"
    )


def prepare(context, mode: str | None = None):
    """Apply the realtime mode (``mode``, else ``LMA_REALTIME_MODE``) to a context."""
    chosen = mode or realtime_mode()
    if chosen:
        context.add_init_script(init_script(chosen))
    return context


def new_context(browser, mode: str | None = None, **kwargs):
    """``browser.new_context(**kwargs)``, prepared with the realtime mode."""
    return prepare(browser.new_context(**kwargs), mode)


def api_operation(url: str, body: str | None) -> str | None:
    """The field a POST from the page calls: ``<field>`` of ``.../op/<field>``
    (REST, including ``/iam/op``), or the first root field of a GraphQL body; else None."""
    path = urlparse(url).path
    match = _REST_PATH.search(path)
    if match:
        return match.group(1)
    if "graphql" not in url:
        return None
    try:
        query = json.loads(body or "").get("query", "")
    except (ValueError, AttributeError):
        return None
    found = _OPERATION.match(query or "")
    return found.group(1) if found else None


@dataclass
class Socket:
    url: str
    received: int = 0
    sent: list = field(default_factory=list)
    closed: bool = False
    closed_at: float | None = None
    #: (time, type, subscription id) of each frame received, for diagnosis.
    frames: list = field(default_factory=list)

    def note(self, payload) -> None:
        self.received += 1
        kind, sub_id = "?", None
        try:
            message = json.loads(payload) if isinstance(payload, str) else None
        except ValueError:
            message = None
        if isinstance(message, dict):
            kind, sub_id = str(message.get("type")), message.get("id")
        self.frames.append((time.time(), kind, sub_id))

    @property
    def host(self) -> str:
        return urlparse(self.url).hostname or ""


@dataclass
class SocketLog:
    """Every WebSocket a page opens; attach with ``SocketLog().attach(page)``."""

    sockets: list = field(default_factory=list)

    def attach(self, page) -> SocketLog:
        def opened(ws) -> None:
            entry = Socket(ws.url)
            self.sockets.append(entry)
            ws.on("framereceived", entry.note)
            ws.on("framesent", lambda payload: entry.sent.append(payload if isinstance(payload, str) else ""))

            def on_close(_ws) -> None:
                entry.closed, entry.closed_at = True, time.time()

            ws.on("close", on_close)

        page.on("websocket", opened)
        return self

    def to(self, url: str) -> list:
        """The sockets opened to ``url``'s host."""
        host = urlparse(url).hostname or ""
        return [s for s in self.sockets if s.host == host]

    def subscribed_fields(self, url: str) -> list:
        """The fields the page subscribed to on the sockets to ``url``'s host."""
        found = []
        for socket in self.to(url):
            for frame in socket.sent:
                try:
                    message = json.loads(frame)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("action") == "subscribe":
                    found.append(message.get("field"))
        return found
