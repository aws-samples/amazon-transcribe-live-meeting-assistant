# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A client of the LMA realtime WebSocket API (protocol v1), for the integration tests.

The client offers two subprotocols: ``lma-realtime`` and
``lma-realtime.id-token.<ID token>``; the server answers ``lma-realtime`` alone.
Frames are JSON:

* client: ``{"action": "subscribe", "id", "field", "args"}``,
  ``{"action": "unsubscribe", "id"}``, ``{"action": "ping"}``;
* server: ``ack`` (with a ``cursor``), ``data`` (``data``, or ``batch`` of
  ``{"seq", "data"}``), ``stub``, ``error``, ``complete``, ``pong``, ``reauth``.

``Realtime`` keeps every frame it has read, so a test can wait for an
acknowledgement while data frames arrive, and then look at both.

``Subscriber`` is one user's connection for tests written as the web UI
subscribes: ``start(name, document, variables)`` takes the GraphQL
subscription document the UI sends (its field and arguments are read from it),
and ``received[name]`` collects every message delivered to it, batches
unpacked. ``changes_since`` asks the REST API what was published after a
cursor, as a client catching up or polling does.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

import lma_api_http

SUBPROTOCOL = "lma-realtime"
TOKEN_PREFIX = "lma-realtime.id-token."


def offered(token: str | None) -> list[str]:
    return [SUBPROTOCOL] + ([TOKEN_PREFIX + token] if token else [])


async def handshake_status(url: str, protocols: list[str], timeout: float = 20) -> int:
    """101 when the handshake succeeds, otherwise the HTTP status of the refusal."""
    import websockets  # pylint: disable=import-outside-toplevel

    try:
        async with websockets.connect(
            url, subprotocols=protocols, open_timeout=timeout
        ):
            return 101
    except websockets.exceptions.InvalidStatus as error:
        return error.response.status_code


class Realtime:
    def __init__(self, socket) -> None:
        self.socket = socket
        self.frames: list[dict] = []

    @classmethod
    async def open(cls, url: str, token: str, client: str = "ui") -> Realtime:
        import websockets  # pylint: disable=import-outside-toplevel

        socket = await websockets.connect(
            f"{url}?client={client}", subprotocols=offered(token), open_timeout=20
        )
        return cls(socket)

    @property
    def answered_subprotocol(self) -> str | None:
        return self.socket.subprotocol

    def response_header(self, name: str) -> str | None:
        return self.socket.response.headers.get(name)

    async def send(self, frame: dict) -> None:
        await self.socket.send(json.dumps(frame))

    async def _read(self, timeout: float) -> dict | None:
        try:
            raw = await asyncio.wait_for(self.socket.recv(), timeout=timeout)
        except TimeoutError:
            return None
        frame = json.loads(raw)
        self.frames.append(frame)
        return frame

    async def wait_for(
        self, predicate: Callable[[dict], bool], timeout: float = 15
    ) -> dict | None:
        for frame in self.frames:
            if predicate(frame):
                return frame
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            frame = await self._read(left)
            if frame is None:
                return None
            if predicate(frame):
                return frame
        return None

    async def subscribe(
        self, sub_id: str, field: str, args: dict | None = None
    ) -> dict | None:
        """The ``ack`` or ``error`` answering the subscription."""
        await self.send(
            {"action": "subscribe", "id": sub_id, "field": field, "args": args or {}}
        )
        return await self.wait_for(
            lambda f: f.get("id") == sub_id and f.get("type") in ("ack", "error")
        )

    async def unsubscribe(self, sub_id: str) -> dict | None:
        await self.send({"action": "unsubscribe", "id": sub_id})
        return await self.wait_for(
            lambda f: f.get("id") == sub_id and f.get("type") in ("complete", "error")
        )

    async def ping(self) -> dict | None:
        await self.send({"action": "ping"})
        return await self.wait_for(lambda f: f.get("type") == "pong")

    async def drain(self, seconds: float) -> None:
        """Read whatever arrives for ``seconds``."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            if await self._read(left) is None:
                return

    def data(self, sub_id: str) -> list[Any]:
        """Every message delivered to a subscription, batches unpacked."""
        found: list[Any] = []
        for frame in self.frames:
            if frame.get("id") != sub_id or frame.get("type") != "data":
                continue
            if "batch" in frame:
                found.extend(item.get("data") for item in frame["batch"])
            else:
                found.append(frame.get("data"))
        return found

    def of(self, sub_id: str, kind: str) -> list[dict]:
        return [
            f for f in self.frames if f.get("id") == sub_id and f.get("type") == kind
        ]

    async def close(self) -> None:
        await self.socket.close()


class SubscriptionRefused(RuntimeError):
    """The server answered a subscription with an ``error`` frame, or not at all."""


class Subscriber:
    """One user's realtime connection and what each of its subscriptions received."""

    def __init__(self, url: str, token: str, label: str = "", client: str = "ui") -> None:
        self.url, self.token, self.label, self.client = url, token, label, client
        self.received: dict[str, list] = {}
        self.completed: dict[str, str] = {}
        self.stubs: dict[str, list] = {}
        self.errors: list = []
        self.closed = False
        self.connection: Realtime | None = None

    async def connect(self) -> None:
        self.connection = await Realtime.open(self.url, self.token, self.client)

    async def start(self, name: str, document: str, variables: dict | None = None) -> dict:
        """Subscribe ``name`` to the field and arguments of a GraphQL subscription
        document; the ``ack`` (with its cursor). Raises SubscriptionRefused."""
        root = lma_api_http._root(document, variables)  # pylint: disable=protected-access
        if root.operation != "subscription":
            raise ValueError(f"{root.name} is not a subscription")
        self.received[name] = []
        self.connection.frames = [f for f in self.connection.frames if f.get("id") != name]
        answer = await self.connection.subscribe(name, root.name, root.arguments)
        self._keep_all()
        if not answer or answer.get("type") != "ack":
            raise SubscriptionRefused(f"{self.label or 'subscriber'} could not subscribe to {name}: {answer}")
        return answer

    def _keep(self, frame: dict) -> None:
        kind, name = frame.get("type"), frame.get("id")
        if kind == "data" and name in self.received:
            if "batch" in frame:
                self.received[name].extend(item.get("data") for item in frame["batch"])
            else:
                self.received[name].append(frame.get("data"))
        elif kind == "stub" and name in self.received:
            self.stubs.setdefault(name, []).append(frame.get("ref"))
        elif kind == "complete" and name:
            self.completed[name] = str(frame.get("reason") or "")
        elif kind == "error":
            self.errors.append(frame)

    def _keep_all(self) -> None:
        for frame in self.connection.frames:
            self._keep(frame)
        self.connection.frames.clear()

    async def listen(self, seconds: float, until: Callable[[], bool] | None = None) -> None:
        """Collect what arrives for ``seconds``, or until ``until()`` holds."""
        import websockets  # pylint: disable=import-outside-toplevel

        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not (until and until()):
            try:
                frame = await self.connection._read(min(1.0, max(deadline - time.monotonic(), 0.01)))  # pylint: disable=protected-access
            except websockets.exceptions.ConnectionClosed:
                self.closed = True
                return
            if frame is not None:
                self._keep_all()

    async def close(self) -> None:
        if self.connection is not None:
            await self.connection.close()


def changes_since(
    api_base_url: str,
    token: str,
    *,
    call_id: str | None = None,
    scope: str | None = None,
    since: str | None = None,
    fields: list[str] | None = None,
) -> tuple[int, Any]:
    """``POST <ApiBaseUrl>/op/changesSince`` with the user's ID token: (status,
    body). A body's ``items[].data`` / ``stub`` are AWSJSON text; ``changes``
    parses them."""
    arguments: dict[str, Any] = {"Since": since}
    if call_id:
        arguments["CallId"] = call_id
    if scope:
        arguments["Scope"] = scope
    if fields:
        arguments["Fields"] = fields
    status, _, raw = lma_api_http.http(
        "POST",
        f"{api_base_url.rstrip('/')}/op/changesSince",
        {"Content-Type": "application/json", "Authorization": token},
        json.dumps({"arguments": arguments}).encode(),
    )
    try:
        body = json.loads(raw or b"null")
    except json.JSONDecodeError:
        body = None
    return status, body


def changes(body: Any) -> list[dict]:
    """The items of a changesSince answer, ``data`` and ``stub`` parsed from JSON text."""
    found = []
    for item in (body or {}).get("items") or [] if isinstance(body, dict) else []:
        entry = dict(item)
        for key in ("data", "stub"):
            if isinstance(entry.get(key), str):
                try:
                    entry[key] = json.loads(entry[key])
                except json.JSONDecodeError:
                    pass
        found.append(entry)
    return found
