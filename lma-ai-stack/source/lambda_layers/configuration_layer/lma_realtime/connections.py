# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The WebSocket API's routes: connecting, subscribing, unsubscribing, keeping alive.

``Connections.handle(event)`` serves every route of the realtime WebSocket API
(``realtime_handler``; the local API server calls it too):

``$connect``
    Reached only after the API's Lambda authorizer has verified the caller's ID
    token, which the client sends as a ``Sec-WebSocket-Protocol`` value
    (``lma-realtime, lma-realtime.id-token.<token>``). The connection is stored
    with the caller the authorizer verified (username, sub, role, the token's
    expiry and issue time) and answered with the ``lma-realtime`` subprotocol
    alone, so the token is never echoed. A handshake that does not offer
    ``lma-realtime`` is refused.
``$disconnect``
    The connection's items are deleted.
``subscribe`` / ``unsubscribe`` / ``ping`` (``{"action": ...}`` frames)
    Answered on the connection itself (``ack``, ``error``, ``complete``,
    ``pong``). Every frame is read against the stored connection: a
    connection this API did not store is closed, and one whose token has
    expired is sent ``reauth`` and closed. A frame over 16 KB, one that is not
    a JSON object and an unknown action are answered with an error.

Subscribing applies ``subscribe.check`` (the field's roles, its arguments and
the meeting rule) and stores the subscription; the ``ack`` carries the
journal's head, which the client passes to ``changesSince`` after a reconnect.
A connection holds at most ``MAX_SUBSCRIPTIONS`` subscriptions.

Nothing here trusts what the client says about who it is: the identity is the
one the authorizer put in the connection item.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Mapping

from lma_access import is_admin
from lma_api import errors
from lma_api.identity import cognito_identity

from . import keys, subscribe
from .sender import ConnectionGone, Sender
from .store import Store

LOGGER = logging.getLogger(__name__)

SUBPROTOCOL = "lma-realtime"
TOKEN_SUBPROTOCOL_PREFIX = "lma-realtime.id-token."
MAX_FRAME_BYTES = 16 * 1024
MAX_SUBSCRIPTIONS = 50
#: How long after its token expired a connection may still subscribe; the
#: publisher allows the same before it stops delivering.
TOKEN_GRACE_SECONDS = 300
#: The client kinds a connection may name (``?client=``); anything else is ``ui``.
CLIENT_KINDS = frozenset({"ui", "ext", "desktop", "embed"})

ROUTE_OK = {"statusCode": 200}


def offered_subprotocols(headers: Mapping[str, Any] | None) -> list:
    """The subprotocols a handshake offered, in order."""
    for name, value in (headers or {}).items():
        if str(name).lower() == "sec-websocket-protocol" and isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
    return []


def token_from_subprotocols(offered: list) -> str | None:
    """The ID token a handshake carries as ``lma-realtime.id-token.<token>``."""
    for part in offered:
        if part.startswith(TOKEN_SUBPROTOCOL_PREFIX):
            return part[len(TOKEN_SUBPROTOCOL_PREFIX) :] or None
    return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class Connections:
    """Serves the WebSocket API's routes.

    ``store`` is RealtimeTable, ``sender`` how frames reach a connection, and
    ``read_meeting(call_id)`` the meeting row (consistent read) or None.
    """

    def __init__(
        self,
        store: Store,
        sender: Sender,
        read_meeting: Callable[[str], dict | None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.sender = sender
        self.read_meeting = read_meeting
        self.clock = clock

    # ── the event ───────────────────────────────────────────────────────────

    def handle(self, event: Mapping[str, Any]) -> dict:
        context = event.get("requestContext") or {}
        route = context.get("routeKey")
        connection = context.get("connectionId")
        if not isinstance(connection, str) or not connection:
            return {"statusCode": 400}
        if route == "$connect":
            return self.connect(connection, event)
        if route == "$disconnect":
            self._quietly(lambda: self.store.delete_connection(connection))
            return ROUTE_OK
        self.message(connection, event.get("body"), event.get("isBase64Encoded"))
        return ROUTE_OK

    def connect(self, connection: str, event: Mapping[str, Any]) -> dict:
        offered = offered_subprotocols(event.get("headers"))
        if SUBPROTOCOL not in offered:
            LOGGER.info("realtime connect refused: the lma-realtime subprotocol was not offered")
            return {"statusCode": 400}
        verified = (event.get("requestContext") or {}).get("authorizer") or {}
        username, sub, role = verified.get("username"), verified.get("sub"), verified.get("role")
        if not (isinstance(username, str) and username and isinstance(sub, str) and sub):
            return {"statusCode": 403}
        if role not in subscribe_roles():
            return {"statusCode": 403}
        query = event.get("queryStringParameters") or {}
        client = query.get("client") if query.get("client") in CLIENT_KINDS else "ui"
        source_ip = ((event.get("requestContext") or {}).get("identity") or {}).get("sourceIp")
        now = self.clock()
        self.store.put_connection(
            connection,
            {
                "Username": username,
                "Sub": sub,
                "Role": role,
                "Groups": str(verified.get("groups") or role),
                "Email": verified.get("email") or None,
                "Issuer": verified.get("issuer") or None,
                "TokenExp": _int(verified.get("exp")),
                "TokenIat": _int(verified.get("iat")),
                "ConnectedAt": int(now),
                "Client": client,
                "SourceIp": source_ip if isinstance(source_ip, str) else None,
            },
            now=now,
        )
        LOGGER.info("realtime connect: role %s, client %s", role, client)
        return {"statusCode": 200, "headers": {"Sec-WebSocket-Protocol": SUBPROTOCOL}}

    # ── frames ──────────────────────────────────────────────────────────────

    def message(self, connection: str, body: Any, base64_encoded: Any = False) -> None:
        if body is None:
            body = ""
        if base64_encoded:
            self._send(connection, _error(None, "Binary frames are not accepted", "BadRequest"))
            return
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        if len(raw) > MAX_FRAME_BYTES:
            self._send(connection, _error(None, "The frame is too large", "BadRequest"))
            return
        try:
            frame = json.loads(raw)
        except ValueError:
            frame = None
        if not isinstance(frame, dict):
            self._send(connection, _error(None, "A frame must be a JSON object", "BadRequest"))
            return
        stored = self.store.connection(connection)
        if stored is None:
            # Not a connection this API stored (or one already cleaned up).
            self._close(connection)
            return
        if self._expired(stored):
            self._send(connection, {"type": "reauth"})
            self._close(connection)
            return
        action = frame.get("action")
        if action == "ping":
            self._send(connection, {"type": "pong"})
        elif action == "subscribe":
            self._send(connection, self.subscribe(connection, stored, frame))
        elif action == "unsubscribe":
            self._send(connection, self.unsubscribe(connection, frame))
        else:
            self._send(connection, _error(frame.get("id"), "Unknown action", "BadRequest"))

    def subscribe(self, connection: str, stored: Mapping[str, Any], frame: Mapping) -> dict:
        subscription_id = frame.get("id")
        if not isinstance(subscription_id, str) or not keys.SUBSCRIPTION_ID.match(subscription_id):
            return _error(None, "A subscription id must match [A-Za-z0-9_.:-]{1,64}", "BadRequest")
        field = frame.get("field")
        if not isinstance(field, str) or not field:
            return _error(subscription_id, "A subscription names a field", "BadRequest")
        arguments = frame.get("args") or {}
        if not isinstance(arguments, dict):
            return _error(subscription_id, "args must be a JSON object", "BadRequest")
        identity = identity_of(stored)
        role = stored.get("Role")
        try:
            if len(self.store.subscriptions_of(connection)) >= MAX_SUBSCRIPTIONS:
                raise errors.ApiError(
                    f"A connection holds at most {MAX_SUBSCRIPTIONS} subscriptions",
                    "LimitExceeded",
                    status=429,
                )
            checked = subscribe.check(field, identity, role, arguments, self.read_meeting)
            call_id = checked.get("CallId")
            self.store.put_subscription(
                connection,
                subscription_id,
                field,
                call_id,
                {
                    "Username": stored.get("Username"),
                    "Role": role,
                    "Args": checked,
                    "TokenExp": stored.get("TokenExp"),
                },
                now=self.clock(),
            )
        except errors.ApiError as error:
            return {"type": "error", "id": subscription_id, **error.body()}
        except ValueError as error:  # the id is already open on this connection
            return _error(subscription_id, str(error), "BadRequest")
        except Exception:  # noqa: BLE001 - answered, so the client is not left waiting
            LOGGER.exception("realtime subscribe failed: field %s", field)
            return _error(subscription_id, "The subscription could not be opened", "InternalError")
        return {"type": "ack", "id": subscription_id, "cursor": self.cursor(identity, call_id)}

    def unsubscribe(self, connection: str, frame: Mapping) -> dict:
        subscription_id = frame.get("id")
        if not isinstance(subscription_id, str) or not keys.SUBSCRIPTION_ID.match(subscription_id):
            return _error(None, "A subscription id must match [A-Za-z0-9_.:-]{1,64}", "BadRequest")
        if not self.store.delete_subscription(connection, subscription_id):
            return _error(subscription_id, "No such subscription", "NotFound")
        return {"type": "complete", "id": subscription_id, "reason": "unsubscribed"}

    def cursor(self, identity: Mapping[str, Any], call_id: str | None) -> str:
        """The head of the journal a subscription's catch-up reads."""
        if call_id:
            partition = keys.meeting_journal(call_id)
        elif is_admin(identity):
            partition = keys.ADMIN_JOURNAL
        else:
            partition = keys.list_journal(str(identity.get("username")))
        last = self.store.last(partition)
        return last["SK"] if last else keys.seq_floor(int(self.clock() * 1000))

    # ── helpers ─────────────────────────────────────────────────────────────

    def _expired(self, stored: Mapping[str, Any]) -> bool:
        exp = stored.get("TokenExp")
        return isinstance(exp, (int, float)) and exp + TOKEN_GRACE_SECONDS < self.clock()

    def _send(self, connection: str, frame: dict) -> None:
        data = json.dumps(frame, separators=(",", ":"), ensure_ascii=False, default=str)
        try:
            self.sender.post(connection, data.encode("utf-8"))
        except ConnectionGone:
            self._quietly(lambda: self.store.delete_connection(connection))

    def _close(self, connection: str) -> None:
        self._quietly(lambda: self.sender.close(connection))
        self._quietly(lambda: self.store.delete_connection(connection))

    @staticmethod
    def _quietly(work: Callable[[], Any]) -> None:
        try:
            work()
        except Exception:  # noqa: BLE001 - cleanup; the items expire anyway
            LOGGER.exception("realtime cleanup step failed")


def subscribe_roles() -> frozenset:
    """Every role some subscription field admits (all three today)."""
    from lma_api import specs  # noqa: PLC0415

    plans = specs.subscription_map()["subscriptions"].values()
    return frozenset(role for plan in plans for role in plan["roles"])


def identity_of(stored: Mapping[str, Any]) -> dict:
    """The AppSync-shaped identity of a stored connection."""
    role = stored.get("Role")
    others = [
        g.strip()
        for g in str(stored.get("Groups") or "").split(",")
        if g.strip() and g.strip() not in ("Admin", "User", "Participant")
    ]
    return cognito_identity(
        username=str(stored.get("Username") or ""),
        sub=str(stored.get("Sub") or ""),
        groups=[role, *others] if role else others,
        issuer=str(stored.get("Issuer") or ""),
        email=stored.get("Email") or None,
        role=role,
        source_ip=stored.get("SourceIp") or None,
        exp=_int(stored.get("TokenExp")),
        iat=_int(stored.get("TokenIat")),
    )


def _error(subscription_id: str | None, message: str, error_type: str) -> dict:
    frame: dict = {"type": "error", "errors": [{"message": message, "errorType": error_type}]}
    if subscription_id is not None:
        frame["id"] = subscription_id
    return frame


__all__ = [
    "Connections",
    "MAX_FRAME_BYTES",
    "MAX_SUBSCRIPTIONS",
    "SUBPROTOCOL",
    "TOKEN_SUBPROTOCOL_PREFIX",
    "identity_of",
    "offered_subprotocols",
    "token_from_subprotocols",
]
