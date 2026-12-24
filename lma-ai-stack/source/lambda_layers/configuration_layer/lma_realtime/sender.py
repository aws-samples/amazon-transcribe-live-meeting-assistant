# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How a message reaches a WebSocket connection.

``Sender`` is the interface the publisher writes to: ``post`` one frame to one
connection, ``close`` a connection. ``ApiGatewayManagementSender`` uses API
Gateway's management API (``PostToConnection`` / ``DeleteConnection`` on the
WebSocket API's ``@connections`` endpoint); ``LocalSender`` hands frames to
callbacks (the local API server's sockets); ``RecordingSender`` keeps them, for
tests.

A connection that has gone raises ``ConnectionGone`` from ``post``, and the
publisher deletes its items.
"""

from __future__ import annotations

import threading
from typing import Any, Callable


class ConnectionGone(Exception):
    """The connection no longer exists (API Gateway answered 410)."""


class Sender:
    def post(self, connection_id: str, data: bytes) -> None:
        raise NotImplementedError

    def close(self, connection_id: str) -> None:
        raise NotImplementedError


class ApiGatewayManagementSender(Sender):
    """Frames through the WebSocket API's management endpoint
    (``https://<api>.execute-api.<region>.<suffix>/<stage>``)."""

    def __init__(self, endpoint_url: str, client: Any = None) -> None:
        if client is None:
            import boto3  # noqa: PLC0415
            from botocore.config import Config  # noqa: PLC0415

            client = boto3.client(
                "apigatewaymanagementapi",
                endpoint_url=endpoint_url,
                config=Config(
                    connect_timeout=2,
                    read_timeout=2,
                    retries={"mode": "standard", "max_attempts": 2},
                ),
            )
        self.client = client

    def post(self, connection_id: str, data: bytes) -> None:
        try:
            self.client.post_to_connection(ConnectionId=connection_id, Data=data)
        except Exception as error:  # botocore's GoneException is a generated class
            if type(error).__name__ == "GoneException" or "GoneException" in str(error):
                raise ConnectionGone(connection_id) from error
            raise

    def close(self, connection_id: str) -> None:
        try:
            self.client.delete_connection(ConnectionId=connection_id)
        except Exception as error:
            if type(error).__name__ == "GoneException" or "GoneException" in str(error):
                return
            raise


class LocalSender(Sender):
    """Frames to in-process callbacks, by connection id."""

    def __init__(self) -> None:
        self._sockets: dict[str, tuple[Callable[[bytes], None], Callable[[], None]]] = {}
        self._lock = threading.Lock()

    def attach(
        self, connection_id: str, send: Callable[[bytes], None], close: Callable[[], None]
    ) -> None:
        with self._lock:
            self._sockets[connection_id] = (send, close)

    def detach(self, connection_id: str) -> None:
        with self._lock:
            self._sockets.pop(connection_id, None)

    def post(self, connection_id: str, data: bytes) -> None:
        socket = self._sockets.get(connection_id)
        if socket is None:
            raise ConnectionGone(connection_id)
        socket[0](data)

    def close(self, connection_id: str) -> None:
        socket = self._sockets.get(connection_id)
        if socket is not None:
            socket[1]()
            self.detach(connection_id)


class RecordingSender(Sender):
    """Keeps what was sent: ``sent`` (connection id, decoded frame), ``closed``."""

    def __init__(self, gone: set | None = None) -> None:
        import json  # noqa: PLC0415

        self._json = json
        self.sent: list = []
        self.closed: list = []
        self.gone = set(gone or ())
        self._lock = threading.Lock()

    def post(self, connection_id: str, data: bytes) -> None:
        if connection_id in self.gone:
            raise ConnectionGone(connection_id)
        with self._lock:
            self.sent.append((connection_id, self._json.loads(data)))

    def close(self, connection_id: str) -> None:
        with self._lock:
            self.closed.append(connection_id)

    def frames(self, connection_id: str) -> list:
        return [frame for cid, frame in self.sent if cid == connection_id]
