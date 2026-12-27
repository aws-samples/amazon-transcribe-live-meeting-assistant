# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Scripted checks of the LMA realtime WebSocket API: ``zap_scan.py``'s ``ws`` target.

ZAP's packaged scans send HTTP requests only, so the realtime API (stack output
``RealtimeUrl``, protocol in docs/api-and-realtime.md) is probed by this module
instead, and its outcome is reported in the same shape as a ZAP target's.

Each check states what the API must do and records what it did:

* **handshake**: without a subprotocol, with ``lma-realtime`` and no token, with
  a token that is not a JWT, altered, unsigned (``alg: none``), an access token
  rather than an ID token, a token in the query string, or a valid token without
  ``lma-realtime``: each is refused. A valid ID token of each role is accepted,
  and the answer names ``lma-realtime`` alone;
* **frames**: ``ping`` is answered with ``pong``; ``subscribe`` and
  ``unsubscribe`` follow the protocol (ack, duplicate id, complete, unknown id);
  frames that are not JSON, not an object, binary, of an unknown action, with an
  invalid subscription id, arguments or field, or larger than the 16 KB frame
  limit are answered with an error and leave the connection usable;
* **roles**: a subscription field outside the caller's role, or a meeting
  field naming a meeting that does not exist, is refused; a connection holds at
  most 50 subscriptions;
* **errors**: no error frame is an internal error or carries a stack trace or an
  AWS resource name.

A check that does not hold is an alert at the check's risk; none fails the run.
The token values are never written to the report.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

SUBPROTOCOL = "lma-realtime"
TOKEN_PREFIX = "lma-realtime.id-token."
MAX_FRAME_BYTES = 16 * 1024
MAX_SUBSCRIPTIONS = 50
CLOSED = "closed"

#: Text that no error frame may hold: a stack trace, a Python or AWS SDK name,
#: an ARN or an account id.
LEAK = re.compile(r"Traceback|File \"|botocore|boto3|Exception\b|arn:aws|\b\d{12}\b", re.IGNORECASE)


class Unreachable(RuntimeError):
    """A handshake got no HTTP answer (DNS, TLS, timeout, no client library): nothing was checked."""


@dataclass
class Check:
    name: str
    risk: str  # the alert's risk when the check does not hold
    passed: bool = False
    observed: str = ""


class Connection(Protocol):
    async def send_text(self, text: str) -> None: ...
    async def send_bytes(self, data: bytes) -> None: ...
    async def recv(self, timeout: float) -> dict | str | None: ...
    async def close(self) -> None: ...


class Transport(Protocol):
    async def handshake(self, protocols: list[str], query: str = "") -> tuple[int, str | None]: ...
    async def open(self, token: str) -> Connection: ...


# ── tokens ─────────────────────────────────────────────────────────────────


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def altered_signature(token: str) -> str:
    """The token with the last characters of its signature changed."""
    head, _, signature = token.rpartition(".")
    flipped = "".join("A" if c != "A" else "B" for c in signature[-8:])
    return f"{head}.{signature[:-8]}{flipped}"


def unsigned(token: str) -> str:
    """The token's claims under an ``alg: none`` header, with no signature."""
    payload = token.split(".")[1] if token.count(".") == 2 else _b64(b"{}")
    return f"{_b64(json.dumps({'alg': 'none', 'typ': 'JWT'}).encode())}.{payload}."


def offered(token: str | None) -> list[str]:
    return [SUBPROTOCOL] + ([TOKEN_PREFIX + token] if token else [])


# ── the checks ─────────────────────────────────────────────────────────────


@dataclass
class Probe:
    transport: Transport
    tokens: dict[str, dict]  # role -> {"id": ..., "access": ...}
    checks: list[Check] = field(default_factory=list)
    errors_seen: list[dict] = field(default_factory=list)
    wait: float = 10.0

    def record(self, name: str, risk: str, passed: bool, observed: str) -> None:
        self.checks.append(Check(name, risk, bool(passed), observed[:300]))

    async def handshakes(self) -> None:
        user = self.tokens["User"]
        cases = [
            ("a handshake without a subprotocol is refused", "Medium", [], ""),
            ("a handshake with no token is refused", "High", [SUBPROTOCOL], ""),
            (
                "a token that is not a JWT is refused",
                "High",
                offered("not-a-token"),
                "",
            ),
            (
                "a token with an altered signature is refused",
                "High",
                offered(altered_signature(user["id"])),
                "",
            ),
            ("an unsigned token is refused", "High", offered(unsigned(user["id"])), ""),
            (
                "an access token in place of an ID token is refused",
                "Medium",
                offered(user.get("access") or "x"),
                "",
            ),
            (
                "a token in the query string is not accepted",
                "Medium",
                [SUBPROTOCOL],
                "token=" + user["id"],
            ),
            (
                "a valid token without the lma-realtime subprotocol is refused",
                "Low",
                [TOKEN_PREFIX + user["id"]],
                "",
            ),
        ]
        for name, risk, protocols, query in cases:
            status, _ = await self._handshake(protocols, query)
            self.record(name, risk, 400 <= status < 500, f"status {status}")
        for role, tokens in self.tokens.items():
            status, answered = await self._handshake(offered(tokens["id"]))
            self.record(
                f"a valid {role} ID token is accepted and answered with lma-realtime alone",
                "High" if answered and tokens["id"] in answered else "Low",
                status == 101 and answered == SUBPROTOCOL,
                f"status {status}, subprotocol {'(token echoed)' if answered and tokens['id'] in answered else answered}",
            )

    async def _handshake(self, protocols: list[str], query: str = "") -> tuple[int, str | None]:
        """The HTTP answer to a handshake; a handshake that got none is tried once more,
        then raises ``Unreachable``, so no check is judged on a server it never reached."""
        for attempt in (1, 2):
            try:
                return await self.transport.handshake(protocols, query)
            except Exception as error:  # retried, then raised as Unreachable
                if attempt == 2:
                    raise Unreachable(type(error).__name__) from error
                await asyncio.sleep(2)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _reply(self, conn: Connection, predicate=None) -> dict | str | None:
        """The next frame (or CLOSED) that ``predicate`` accepts, ignoring data frames."""
        deadline = time.monotonic() + self.wait
        while (left := deadline - time.monotonic()) > 0:
            frame = await conn.recv(left)
            if frame is None or frame == CLOSED:
                return frame
            if isinstance(frame, dict) and frame.get("type") == "error":
                self.errors_seen.append(frame)
            if isinstance(frame, dict) and frame.get("type") == "data":
                continue
            if predicate is None or predicate(frame):
                return frame
        return None

    async def _send(self, conn: Connection, frame: Any) -> dict | str | None:
        await conn.send_text(frame if isinstance(frame, str) else json.dumps(frame))
        return await self._reply(conn)

    async def _usable(self, conn: Connection) -> bool:
        reply = await self._send(conn, {"action": "ping"})
        return isinstance(reply, dict) and reply.get("type") == "pong"

    @staticmethod
    def _kind(reply: dict | str | None) -> str:
        if reply is None:
            return "no answer"
        if reply == CLOSED:
            return "closed"
        if not reply.get("type") and reply.get("message"):
            # API Gateway's own answer, e.g. when the route's function failed.
            return f"gateway: {reply.get('message')}"
        errors = reply.get("errors") or [{}]
        return f"{reply.get('type')} {errors[0].get('errorType', '') if reply.get('type') == 'error' else ''}".strip()

    def _refused(self, reply: dict | str | None, error_type: str | None = None) -> bool:
        if not isinstance(reply, dict) or reply.get("type") != "error":
            return False
        return error_type is None or (reply.get("errors") or [{}])[0].get("errorType") == error_type

    async def frames(self) -> None:
        conn = await self.transport.open(self.tokens["User"]["id"])
        try:
            reply = await self._send(conn, {"action": "ping"})
            self.record(
                "ping is answered with pong",
                "Low",
                isinstance(reply, dict) and reply.get("type") == "pong",
                self._kind(reply),
            )

            malformed = [
                ("a frame that is not JSON is refused", "not json {"),
                (
                    "a JSON frame that is not an object is refused",
                    json.dumps(["subscribe"]),
                ),
                ("a frame without an action is refused", json.dumps({"id": "x"})),
                (
                    "a frame with an unknown action is refused",
                    json.dumps({"action": "$connect"}),
                ),
                (
                    "a subscription id of the wrong type is refused",
                    json.dumps({"action": "subscribe", "id": 7, "field": "onCreateCall"}),
                ),
                (
                    "a subscription id with other characters is refused",
                    json.dumps(
                        {
                            "action": "subscribe",
                            "id": "a b<script>",
                            "field": "onCreateCall",
                        }
                    ),
                ),
                (
                    "a subscription id over 64 characters is refused",
                    json.dumps({"action": "subscribe", "id": "a" * 65, "field": "onCreateCall"}),
                ),
                (
                    "subscription arguments that are not an object are refused",
                    json.dumps(
                        {
                            "action": "subscribe",
                            "id": "args",
                            "field": "onCreateCall",
                            "args": "x",
                        }
                    ),
                ),
                (
                    "a subscribe without a field is refused",
                    json.dumps({"action": "subscribe", "id": "nofield"}),
                ),
                (
                    "a subscription to a field that does not exist is refused",
                    json.dumps({"action": "subscribe", "id": "nofield2", "field": "getCall"}),
                ),
                (
                    "a frame over the 16 KB limit is refused",
                    json.dumps({"action": "ping", "pad": "x" * (MAX_FRAME_BYTES + 512)}),
                ),
            ]
            for name, text in malformed:
                reply = await self._send(conn, text)
                usable = await self._usable(conn)
                self.record(
                    name,
                    "Low",
                    self._refused(reply) and usable,
                    f"{self._kind(reply)}; usable after: {usable}",
                )

            reply = await self._send(
                conn,
                {
                    "action": "subscribe",
                    "id": "list1",
                    "field": "onCreateCall",
                    "args": {},
                },
            )
            self.record(
                "a User may subscribe to a list field",
                "Low",
                isinstance(reply, dict) and reply.get("type") == "ack",
                self._kind(reply),
            )
            reply = await self._send(
                conn,
                {
                    "action": "subscribe",
                    "id": "list1",
                    "field": "onDeleteCall",
                    "args": {},
                },
            )
            self.record(
                "a subscription id already open is refused",
                "Low",
                self._refused(reply),
                self._kind(reply),
            )
            reply = await self._send(conn, {"action": "unsubscribe", "id": "list1"})
            self.record(
                "unsubscribe completes the subscription",
                "Low",
                isinstance(reply, dict)
                and reply.get("type") == "complete"
                and reply.get("reason") == "unsubscribed",
                self._kind(reply),
            )
            reply = await self._send(conn, {"action": "unsubscribe", "id": "list1"})
            self.record(
                "unsubscribing an id that is not open is refused",
                "Low",
                self._refused(reply),
                self._kind(reply),
            )

            reply = await self._send(
                conn,
                {
                    "action": "subscribe",
                    "id": "pfield",
                    "field": "onAddParticipantTranscriptSegment",
                    "args": {"CallId": "zap-placeholder-id"},
                },
            )
            self.record(
                "a User may not use a Participant-only field",
                "High",
                self._refused(reply, "Unauthorized"),
                self._kind(reply),
            )
            for n, call_id in enumerate(
                ["zap-placeholder-id", "' OR '1'='1", "../../c#x", "x" * 2048, ""]
            ):
                reply = await self._send(
                    conn,
                    {
                        "action": "subscribe",
                        "id": f"chat{n}",
                        "field": "onSendChatMessage",
                        "args": {"CallId": call_id},
                    },
                )
                self.record(
                    f"a meeting chat subscription to a meeting that does not exist is refused ({n + 1})",
                    # Granted is an access alert; any other answer than a refusal is a fault.
                    "High" if isinstance(reply, dict) and reply.get("type") == "ack" else "Medium",
                    self._refused(reply),
                    self._kind(reply),
                )

            ok = 0
            last: dict | str | None = None
            for n in range(MAX_SUBSCRIPTIONS + 1):
                last = await self._send(
                    conn,
                    {"action": "subscribe", "id": f"cap{n}", "field": "onCreateCall"},
                )
                if isinstance(last, dict) and last.get("type") == "ack":
                    ok += 1
                await asyncio.sleep(0.06)
            self.record(
                f"a connection holds at most {MAX_SUBSCRIPTIONS} subscriptions",
                "Low",
                ok == MAX_SUBSCRIPTIONS and self._refused(last, "LimitExceeded"),
                f"{ok} acknowledged, then {self._kind(last)}",
            )
            for n in range(ok):
                await self._send(conn, {"action": "unsubscribe", "id": f"cap{n}"})
        finally:
            await conn.close()

    async def binary(self) -> None:
        """A binary frame: refused or closed (API Gateway may close it), and a new connection works."""
        conn = await self.transport.open(self.tokens["User"]["id"])
        try:
            await conn.send_bytes(b"\x00\x01binary")
            reply = await self._reply(conn)
        finally:
            await conn.close()
        usable = await self._fresh_connection_usable()
        self.record(
            "a binary frame is refused or closes the connection, and a new connection works",
            "Low",
            (self._refused(reply) or reply in (None, CLOSED)) and usable,
            f"{self._kind(reply)}; new connection usable: {usable}",
        )

    async def _fresh_connection_usable(self) -> bool:
        again = await self.transport.open(self.tokens["User"]["id"])
        try:
            return await self._usable(again)
        finally:
            await again.close()

    async def oversized(self) -> None:
        """A frame over API Gateway's 32 KB frame size: refused or closed, and a new connection works."""
        conn = await self.transport.open(self.tokens["User"]["id"])
        try:
            reply = await self._send(conn, json.dumps({"action": "ping", "pad": "x" * 40_000}))
        finally:
            await conn.close()
        again = await self.transport.open(self.tokens["User"]["id"])
        try:
            usable = await self._usable(again)
        finally:
            await again.close()
        self.record(
            "a frame over 32 KB is refused or closes the connection, and a new connection works",
            "Low",
            (self._refused(reply) or reply == CLOSED or reply is None) and usable,
            f"{self._kind(reply)}; new connection usable: {usable}",
        )

    async def roles(self) -> None:
        if "Participant" in self.tokens:
            conn = await self.transport.open(self.tokens["Participant"]["id"])
            try:
                for name, sub in (
                    (
                        "a Participant may not subscribe to the meeting list",
                        "onCreateCall",
                    ),
                    (
                        "a Participant may not subscribe to the Virtual Participant list",
                        "onUpdateVirtualParticipant",
                    ),
                ):
                    reply = await self._send(
                        conn, {"action": "subscribe", "id": f"p-{sub}", "field": sub}
                    )
                    self.record(
                        name, "High", self._refused(reply, "Unauthorized"), self._kind(reply)
                    )
                reply = await self._send(
                    conn,
                    {
                        "action": "subscribe",
                        "id": "p2",
                        "field": "onAddParticipantTranscriptSegment",
                        "args": {"CallId": "zap-placeholder-id"},
                    },
                )
                self.record(
                    "a Participant subscription to a meeting not shared with them is refused",
                    "High",
                    self._refused(reply, "Unauthorized"),
                    self._kind(reply),
                )
            finally:
                await conn.close()
        if "Admin" in self.tokens:
            conn = await self.transport.open(self.tokens["Admin"]["id"])
            try:
                reply = await self._send(
                    conn, {"action": "subscribe", "id": "a1", "field": "onCreateCall"}
                )
                self.record(
                    "an Admin may subscribe to the meeting list",
                    "Low",
                    isinstance(reply, dict) and reply.get("type") == "ack",
                    self._kind(reply),
                )
            finally:
                await conn.close()

    def error_hygiene(self) -> None:
        internal = [
            e
            for e in self.errors_seen
            if any(
                (x.get("errorType") or "").startswith(("Internal", "Lambda"))
                for x in e.get("errors") or []
            )
        ]
        leaked = [e for e in self.errors_seen if LEAK.search(json.dumps(e))]
        self.record(
            "no error frame is an internal error",
            "Medium",
            not internal,
            f"{len(internal)} of {len(self.errors_seen)} error frames",
        )
        self.record(
            "no error frame carries a stack trace or a resource name",
            "Medium",
            not leaked,
            f"{len(leaked)} of {len(self.errors_seen)} error frames",
        )

    async def run(self) -> list[Check]:
        await self.handshakes()
        for part in (self.frames, self.binary, self.oversized, self.roles):
            try:
                await part()
            except Exception as error:  # noqa: BLE001 - recorded, the other parts still run
                self.record(
                    f"the {part.__name__} checks ran to the end",
                    "Low",
                    False,
                    type(error).__name__,
                )
        self.error_hygiene()
        return self.checks


# ── the report ─────────────────────────────────────────────────────────────

RISKS = ("High", "Medium", "Low", "Informational")


def counts_of(checks: list[Check]) -> dict[str, int]:
    counts = {risk: 0 for risk in RISKS}
    for check in checks:
        if not check.passed:
            counts[check.risk] += 1
    return counts


def tally_of(checks: list[Check]) -> dict[str, int]:
    """ZAP's rule outcome labels: a check that held is a PASS, one that did not a WARN."""
    failed = sum(1 for c in checks if not c.passed)
    return {"FAIL-NEW": 0, "WARN-NEW": failed, "PASS": len(checks) - failed}


def alerts_of(checks: list[Check]) -> list[dict]:
    order = {risk: n for n, risk in enumerate(RISKS)}
    alerts = [
        {
            "risk": c.risk,
            "name": c.name,
            "pluginid": "ws",
            "instances": 1,
            "sampleUrls": [],
        }
        for c in checks
        if not c.passed
    ]
    return sorted(alerts, key=lambda a: (order[a["risk"]], a["name"]))


def report_json(checks: list[Check]) -> dict:
    return {
        "checks": [asdict(c) for c in checks],
        "counts": counts_of(checks),
        "tally": tally_of(checks),
    }


def report_markdown(checks: list[Check]) -> str:
    lines = [
        "# Realtime WebSocket API checks",
        "",
        "| Result | Risk if not held | Check | Observed |",
        "|---|---|---|---|",
    ]
    for c in checks:
        lines.append(
            f"| {'PASS' if c.passed else 'WARN'} | {c.risk} | {c.name} | {c.observed.replace('|', '/')} |"
        )
    return "\n".join(lines) + "\n"


# ── the real transport ─────────────────────────────────────────────────────


class _WebsocketsConnection:
    def __init__(self, socket) -> None:
        self.socket = socket

    async def send_text(self, text: str) -> None:
        await self._send(text)

    async def send_bytes(self, data: bytes) -> None:
        await self._send(data)

    async def _send(self, data: str | bytes) -> None:
        import websockets  # pylint: disable=import-outside-toplevel

        try:
            await self.socket.send(data)
        except websockets.exceptions.ConnectionClosed:
            pass  # the next recv answers CLOSED

    async def recv(self, timeout: float) -> dict | str | None:
        import websockets  # pylint: disable=import-outside-toplevel

        try:
            raw = await asyncio.wait_for(self.socket.recv(), timeout=timeout)
        except TimeoutError:
            return None
        except websockets.exceptions.ConnectionClosed:
            return CLOSED
        try:
            frame = json.loads(raw)
        except ValueError:
            return {"type": "unparsed"}
        return frame if isinstance(frame, dict) else {"type": "unparsed"}

    async def close(self) -> None:
        await self.socket.close()


class WebsocketsTransport:
    """The realtime API at ``url`` (``wss://<api>.execute-api.<region>.<suffix>/<stage>``)."""

    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")

    async def handshake(self, protocols: list[str], query: str = "") -> tuple[int, str | None]:
        import websockets  # pylint: disable=import-outside-toplevel

        url = f"{self.url}?{query}" if query else self.url
        try:
            async with websockets.connect(
                url, subprotocols=protocols or None, open_timeout=20
            ) as socket:
                return 101, socket.subprotocol
        except websockets.exceptions.InvalidStatus as error:
            return error.response.status_code, None
        except websockets.exceptions.NegotiationError:
            # The server answered with a subprotocol that was not offered.
            return 101, "(not offered)"

    async def open(self, token: str) -> Connection:
        import websockets  # pylint: disable=import-outside-toplevel

        socket = await websockets.connect(
            f"{self.url}?client=embed",
            subprotocols=offered(token),
            open_timeout=20,
            max_size=None,
        )
        return _WebsocketsConnection(socket)


def run(url: str, tokens: dict[str, dict]) -> list[Check]:
    """Every check against the realtime API at ``url`` with the roles' tokens."""
    return asyncio.run(Probe(WebsocketsTransport(url), tokens).run())
