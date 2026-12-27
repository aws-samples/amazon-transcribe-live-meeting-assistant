# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline tests of ws_probe.py against a scripted server that follows the documented protocol."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ws_probe


def _jwt(claims: dict) -> str:
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'RS256', 'kid': 'k'})}.{enc(claims)}.{'s' * 40}"


TOKENS = {
    role: {
        "id": _jwt({"token_use": "id", "role": role}),
        "access": _jwt({"token_use": "access"}),
    }
    for role in ("Admin", "User", "Participant")
}
ROLE_OF = {t["id"]: role for role, t in TOKENS.items()}
LIST_FIELDS = {"onCreateCall", "onDeleteCall", "onUpdateVirtualParticipant"}


class FakeConnection:
    def __init__(self, server, role):
        self.server, self.role = server, role
        self.queue: list = []
        self.subs: set[str] = set()

    async def send_text(self, text: str) -> None:
        self.queue.append(self.server.answer(self, text))

    async def send_bytes(self, data: bytes) -> None:
        self.queue.append(self.server.error(None, "BadRequest"))

    async def recv(self, timeout: float):
        await asyncio.sleep(0)
        return self.queue.pop(0) if self.queue else None

    async def close(self) -> None:
        pass


class FakeServer:
    """The protocol of docs/api-and-realtime.md; ``lax`` accepts what it should refuse."""

    def __init__(self, lax: bool = False):
        self.lax = lax

    async def handshake(self, protocols, query=""):
        token = next(
            (
                p[len(ws_probe.TOKEN_PREFIX) :]
                for p in protocols
                if p.startswith(ws_probe.TOKEN_PREFIX)
            ),
            None,
        )
        if self.lax and token and token.endswith("."):
            return 101, ws_probe.SUBPROTOCOL  # an unsigned token
        if ws_probe.SUBPROTOCOL not in protocols or token not in ROLE_OF:
            return 401, None
        return 101, (protocols[1] if self.lax else ws_probe.SUBPROTOCOL)

    async def open(self, token):
        return FakeConnection(self, ROLE_OF[token])

    @staticmethod
    def error(sub_id, kind):
        frame = {"type": "error", "errors": [{"message": "refused", "errorType": kind}]}
        if sub_id is not None:
            frame["id"] = sub_id
        return frame

    def answer(self, conn, text):
        if len(text.encode()) > 32 * 1024:
            return ws_probe.CLOSED
        if len(text.encode()) > ws_probe.MAX_FRAME_BYTES:
            return self.error(None, "BadRequest")
        try:
            frame = json.loads(text)
        except ValueError:
            return self.error(None, "BadRequest")
        if not isinstance(frame, dict):
            return self.error(None, "BadRequest")
        action, sub_id = frame.get("action"), frame.get("id")
        if action == "ping":
            return {"type": "pong"}
        if action == "unsubscribe":
            if sub_id in conn.subs:
                conn.subs.discard(sub_id)
                return {"type": "complete", "id": sub_id, "reason": "unsubscribed"}
            return self.error(sub_id, "NotFound")
        if action != "subscribe":
            return self.error(sub_id, "BadRequest")
        if not isinstance(sub_id, str) or not ws_probe.re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,64}", sub_id
        ):
            return self.error(None, "BadRequest")
        field, args = frame.get("field"), frame.get("args") or {}
        if not isinstance(args, dict) or not field:
            return self.error(sub_id, "BadRequest")
        if sub_id in conn.subs:
            return self.error(sub_id, "BadRequest")
        if len(conn.subs) >= ws_probe.MAX_SUBSCRIPTIONS:
            return self.error(sub_id, "LimitExceeded")
        allowed = (field in LIST_FIELDS and conn.role != "Participant") or (
            self.lax and field == "onAddParticipantTranscriptSegment"
        )
        if not allowed:
            return self.error(sub_id, "Unauthorized")
        conn.subs.add(sub_id)
        return {"type": "ack", "id": sub_id, "cursor": "0"}


def _run(server) -> list[ws_probe.Check]:
    probe = ws_probe.Probe(server, TOKENS, wait=0.05)
    return asyncio.run(probe.run())


def test_every_check_holds_against_a_server_that_follows_the_protocol(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ws_probe.asyncio, "sleep", _no_sleep)
    checks = _run(FakeServer())
    failed = [(c.name, c.observed) for c in checks if not c.passed]
    assert not failed
    assert len(checks) > 35
    assert ws_probe.counts_of(checks) == {
        "High": 0,
        "Medium": 0,
        "Low": 0,
        "Informational": 0,
    }
    assert ws_probe.tally_of(checks)["PASS"] == len(checks)


_real_sleep = asyncio.sleep


async def _no_sleep(_seconds):
    await _real_sleep(0)


def test_accepting_an_unsigned_token_or_echoing_the_token_are_high_alerts(
    monkeypatch,
) -> None:
    monkeypatch.setattr(ws_probe.asyncio, "sleep", _no_sleep)
    checks = _run(FakeServer(lax=True))
    failed = {c.name: c.risk for c in checks if not c.passed}
    assert failed["an unsigned token is refused"] == "High"
    assert failed["a User may not use a Participant-only field"] == "High"
    assert (
        failed["a valid User ID token is accepted and answered with lma-realtime alone"] == "High"
    )
    assert ws_probe.counts_of(checks)["High"] >= 3
    # The token never reaches the report.
    text = json.dumps(ws_probe.report_json(checks)) + ws_probe.report_markdown(checks)
    assert all(t["id"] not in text for t in TOKENS.values())


def test_the_altered_and_unsigned_tokens_keep_the_claims_and_lose_the_signature() -> None:
    token = TOKENS["User"]["id"]
    altered = ws_probe.altered_signature(token)
    assert altered != token and altered.rsplit(".", 1)[0] == token.rsplit(".", 1)[0]
    none = ws_probe.unsigned(token)
    assert none.endswith(".") and none.split(".")[1] == token.split(".")[1]
    header = json.loads(base64.urlsafe_b64decode(none.split(".")[0] + "=="))
    assert header["alg"] == "none"


def test_error_frames_with_internal_errors_or_resource_names_are_alerts() -> None:
    probe = ws_probe.Probe(FakeServer(), TOKENS)
    probe.errors_seen = [
        {"type": "error", "errors": [{"message": "ok", "errorType": "BadRequest"}]},
        {
            "type": "error",
            "errors": [
                {
                    "message": "see arn:aws:example",
                    "errorType": "InternalError",
                }
            ],
        },
    ]
    probe.error_hygiene()
    assert [c.passed for c in probe.checks] == [False, False]
    assert all(c.risk == "Medium" for c in probe.checks)


def test_a_part_that_raises_is_recorded_and_the_rest_still_run() -> None:
    class Broken(FakeServer):
        async def open(self, token):
            raise ConnectionError("refused")

    checks = _run(Broken())
    names = {c.name for c in checks if not c.passed}
    assert {
        "the frames checks ran to the end",
        "the oversized checks ran to the end",
    } <= names
    assert any(c.name == "an unsigned token is refused" and c.passed for c in checks)


def test_the_alerts_name_the_failed_checks_in_risk_order() -> None:
    checks = [
        ws_probe.Check("b", "Low", False),
        ws_probe.Check("a", "High", False),
        ws_probe.Check("c", "Medium", True),
    ]
    assert [a["name"] for a in ws_probe.alerts_of(checks)] == ["a", "b"]
    assert ws_probe.tally_of(checks) == {"FAIL-NEW": 0, "WARN-NEW": 2, "PASS": 1}


def test_a_server_that_cannot_be_reached_raises_rather_than_reporting_alerts(monkeypatch) -> None:
    import pytest

    monkeypatch.setattr(ws_probe.asyncio, "sleep", _no_sleep)

    class Unreachable(FakeServer):
        async def handshake(self, protocols, query=""):
            raise OSError("name does not resolve")

    probe = ws_probe.Probe(Unreachable(), TOKENS, wait=0.05)
    with pytest.raises(ws_probe.Unreachable):
        asyncio.run(probe.run())
    assert probe.checks == []


def test_a_handshake_that_fails_once_is_tried_again(monkeypatch) -> None:
    monkeypatch.setattr(ws_probe.asyncio, "sleep", _no_sleep)

    class Flaky(FakeServer):
        failed = False

        async def handshake(self, protocols, query=""):
            if not Flaky.failed:
                Flaky.failed = True
                raise TimeoutError
            return await super().handshake(protocols, query)

    checks = _run(Flaky())
    assert all(c.passed for c in checks)


def test_a_role_refusal_must_be_unauthorized_not_any_error(monkeypatch) -> None:
    monkeypatch.setattr(ws_probe.asyncio, "sleep", _no_sleep)

    class WrongError(FakeServer):
        def answer(self, conn, text):
            reply = super().answer(conn, text)
            if (
                isinstance(reply, dict)
                and reply.get("errors", [{}])[0].get("errorType") == "Unauthorized"
            ):
                return self.error(reply.get("id"), "BadRequest")
            return reply

    failed = {c.name for c in _run(WrongError()) if not c.passed}
    assert "a Participant may not subscribe to the meeting list" in failed
    assert "a User may not use a Participant-only field" in failed
