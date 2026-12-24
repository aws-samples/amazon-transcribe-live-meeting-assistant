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
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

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
