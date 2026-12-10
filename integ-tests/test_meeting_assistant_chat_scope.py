# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Each person's meeting assistant chat is delivered to them only, on a deployed stack.

Three throwaway users who may all open one throwaway meeting -- its owner (a
User), a User it is shared with and an Admin -- subscribe over the AppSync
real-time endpoint as the web UI does: to ``onAddChatToken`` for one message of
the meeting and to ``onSendChatMessage`` for the meeting. Then:

* a token is published over IAM, as the meeting assistant publishes them, for
  each of the three in turn as the person who asked; only that person receives
  it, although all three are subscribed to the very same meeting and message;
* the shared user asks the meeting assistant a question with sendChatMessage;
  the answer's tokens, and the question's own message, reach the shared user
  and nobody else, even a subscriber who knows the message's id. This part
  skips where the deployment has no meeting assistant;
* the shared user's questions over the size limits (a question too long, or a
  conversation history with too many or too long messages) are refused, and
  no answer is started for any of them.

The users and the meeting are deleted afterwards, also when a test fails.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from datetime import datetime, timezone

import pytest
import role_access_probe as rbac
import security_access_probe as probe

pytest.importorskip("pycognito")
pytest.importorskip("websockets")

ACCOUNTS = (("chat-owner", "User"), ("chat-shared", "User"), ("chat-admin", "Admin"))
# How long a subscriber listens after a publish for messages that must not come.
QUIET_SECONDS = 8
ANSWER_SECONDS = 150

ON_TOKEN = (
    "subscription ($c: ID!, $m: ID!) { onAddChatToken(CallId: $c, MessageId: $m) "  # nosec B105 - a GraphQL document
    "{ CallId MessageId Token IsComplete Sequence } }"
)
ON_MESSAGE = "subscription ($c: ID) { onSendChatMessage(CallId: $c) { CallId MessageId Status } }"
ADD_TOKEN = (
    "mutation ($input: AddChatTokenInput!) { addChatToken(input: $input) "  # nosec B105 - a GraphQL document
    "{ CallId MessageId Token IsComplete Sequence Requester } }"
)


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    return rbac.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def accounts(deployment: rbac.Deployment):
    probe.sweep_stale_accounts(deployment)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, stamp, ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def meeting(deployment: rbac.Deployment, accounts):
    """Owned by chat-owner and shared with chat-shared; an Admin may open every meeting."""
    created = probe.Meeting(deployment, accounts["chat-owner"])
    try:
        created.create()
        shared = accounts["chat-shared"].username
        probe.as_user(deployment, created.owner, probe.SHARE, {"calls": created.calls_input(), "to": shared})
        if not probe.wait_until(lambda: shared in created.shared_with(), probe.SHARE_WAIT_SECONDS):
            raise probe.ProbeError("the owner could not share the throwaway meeting")
        yield created
    finally:
        created.cleanup()


# ── subscribing as the web UI does ──────────────────────────────────────────


def _realtime(deployment: rbac.Deployment) -> tuple[str, str]:
    url = deployment.graphql_url
    if ".appsync-api." not in url:
        pytest.skip("the GraphQL endpoint is not an AppSync domain; its real-time endpoint is not derived")
    return url.replace("https://", "wss://").replace(".appsync-api.", ".appsync-realtime-api."), url.split("/")[2]


class Subscriber:
    """One user's real-time connection and what each of its subscriptions received."""

    def __init__(self, url: str, host: str, user: rbac.RoleUser):
        self.url, self.user = url, user
        self.auth = {"host": host, "Authorization": user.tokens["id"]}
        self.received: dict[str, list] = {}
        self.errors: list = []
        self.ws = None

    async def connect(self) -> None:
        import websockets  # pylint: disable=import-outside-toplevel

        header = base64.b64encode(json.dumps(self.auth).encode()).decode()
        payload = base64.b64encode(b"{}").decode()
        self.ws = await websockets.connect(
            f"{self.url}?header={header}&payload={payload}", subprotocols=["graphql-ws"]
        )
        await self.ws.send(json.dumps({"type": "connection_init"}))
        await asyncio.wait_for(self.ws.recv(), timeout=20)

    async def start(self, name: str, query: str, variables: dict) -> None:
        """Subscribe and wait for AppSync to accept it."""
        self.received[name] = []
        start = {"data": json.dumps({"query": query, "variables": variables}), "extensions": {"authorization": self.auth}}
        await self.ws.send(json.dumps({"id": name, "type": "start", "payload": start}))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            message = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=20))
            if message.get("id") == name and message.get("type") == "start_ack":
                return
            if message.get("id") == name and message.get("type") == "error":
                raise probe.ProbeError(f"{self.user.username} could not subscribe to {name}: {message}")
            self._keep(message)
        raise probe.ProbeError(f"{name} was not acknowledged for {self.user.username}")

    def _keep(self, message: dict) -> None:
        if message.get("type") == "data" and message.get("id") in self.received:
            data = (message.get("payload") or {}).get("data") or {}
            self.received[message["id"]].append(next(iter(data.values()), None))
        elif message.get("type") == "error":
            self.errors.append(message)

    async def listen(self, seconds: float, until=None) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not (until and until()):
            try:
                self._keep(json.loads(await asyncio.wait_for(self.ws.recv(), timeout=1)))
            except asyncio.TimeoutError:
                continue

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()


async def _subscribers(deployment, accounts) -> dict[str, Subscriber]:
    url, host = _realtime(deployment)
    subscribers = {label: Subscriber(url, host, accounts[label]) for label, _ in ACCOUNTS}
    for subscriber in subscribers.values():
        await subscriber.connect()
    return subscribers


def _publish_token(deployment, call_id: str, message_id: str, requester: str, token: str) -> None:
    variables = {
        "input": {
            "CallId": call_id,
            "MessageId": message_id,
            "Token": token,
            "IsComplete": True,
            "Sequence": 0,
            "Requester": requester,
        }
    }
    status, body = probe.sigv4_graphql(deployment.session, deployment.graphql_url, ADD_TOKEN, variables)
    assert status == 200 and not body.get("errors"), f"addChatToken was refused: HTTP {status} {body}"


# ── the tests ───────────────────────────────────────────────────────────────


def test_chat_answers_are_delivered_only_to_the_person_who_asked(deployment, accounts, meeting) -> None:
    message_id = f"chat-integ-{uuid.uuid4()}"

    async def scenario() -> dict[str, dict[str, list[str]]]:
        subscribers = await _subscribers(deployment, accounts)
        try:
            for subscriber in subscribers.values():
                await subscriber.start("tokens", ON_TOKEN, {"c": meeting.call_id, "m": message_id})
            received: dict[str, dict[str, list[str]]] = {}
            for asker in subscribers:
                for subscriber in subscribers.values():
                    subscriber.received["tokens"] = []
                _publish_token(deployment, meeting.call_id, message_id, accounts[asker].username, f"for {asker}")
                await asyncio.gather(*(s.listen(QUIET_SECONDS) for s in subscribers.values()))
                received[asker] = {
                    label: [t["Token"] for t in s.received["tokens"] if t] for label, s in subscribers.items()
                }
            return received
        finally:
            await asyncio.gather(*(s.close() for s in subscribers.values()))

    received = asyncio.run(scenario())
    for asker, by_subscriber in received.items():
        expected = {label: ([f"for {asker}"] if label == asker else []) for label in by_subscriber}
        assert by_subscriber == expected, f"a token for {asker} was delivered as {by_subscriber}"


def test_a_question_and_its_answer_reach_only_the_person_who_asked(deployment, accounts, meeting) -> None:
    asker = "chat-shared"

    async def scenario() -> tuple[dict, dict]:
        subscribers = await _subscribers(deployment, accounts)
        try:
            for subscriber in subscribers.values():
                await subscriber.start("messages", ON_MESSAGE, {"c": meeting.call_id})
            document = (
                "mutation ($input: SendChatMessageInput!) { sendChatMessage(input: $input) "
                "{ MessageId Status CallId Requester } }"
            )
            status, body = probe.as_user(
                deployment,
                accounts[asker],
                document,
                {"input": {"CallId": meeting.call_id, "Message": "In one sentence, what is this meeting about?"}},
            )
            sent = ((body or {}).get("data") or {}).get("sendChatMessage") or {}
            if not sent.get("MessageId"):
                text = probe.error_text(body)
                if "not configured" in text:
                    pytest.skip(f"the meeting assistant is not deployed here: {text}")
                raise AssertionError(f"sendChatMessage was not answered: HTTP {status} {text}")
            # Every subscriber is told the message's id, as one that learned it would be.
            for subscriber in subscribers.values():
                await subscriber.start("tokens", ON_TOKEN, {"c": meeting.call_id, "m": sent["MessageId"]})

            def answered() -> bool:
                return any(t and t.get("IsComplete") for t in subscribers[asker].received["tokens"])

            await asyncio.gather(*(s.listen(ANSWER_SECONDS, until=answered) for s in subscribers.values()))
            await asyncio.gather(*(s.listen(QUIET_SECONDS) for s in subscribers.values()))
            tokens = {label: len(s.received["tokens"]) for label, s in subscribers.items()}
            messages = {
                label: [m["MessageId"] for m in s.received["messages"] if m] for label, s in subscribers.items()
            }
            return sent | {"answered": answered(), "tokens": tokens}, messages
        finally:
            await asyncio.gather(*(s.close() for s in subscribers.values()))

    sent, messages = asyncio.run(scenario())
    assert sent["Requester"] == accounts[asker].username
    assert sent["answered"], f"the person who asked received no complete answer: {sent}"
    assert {label: n for label, n in sent["tokens"].items() if label != asker} == {
        label: 0 for label, _ in ACCOUNTS if label != asker
    }, f"the answer's tokens reached others: {sent['tokens']}"
    assert messages == {
        label: ([sent["MessageId"]] if label == asker else []) for label, _ in ACCOUNTS
    }, f"the question's message was delivered as {messages}"


# The sizes strands_chat_interface accepts: copies of its MAX_MESSAGE_CHARS, MAX_HISTORY_ENTRIES,
# MAX_HISTORY_ENTRY_CHARS and MAX_HISTORY_CHARS (this suite cannot import the Lambda). A limit
# raised there without these makes a request below accepted, and this test fail.
MAX_MESSAGE_CHARS = 16000
MAX_HISTORY_ENTRIES = 20
MAX_HISTORY_ENTRY_CHARS = 16000
MAX_HISTORY_CHARS = 64000
SEND = "mutation ($input: SendChatMessageInput!) { sendChatMessage(input: $input) { MessageId Status } }"


def _history(count: int, chars: int) -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * chars} for i in range(count)]


def test_chat_refuses_a_question_or_history_over_the_size_limits(deployment, accounts, meeting) -> None:
    """A shared user's question over any size limit is refused, and nothing is started for it."""
    over = {
        "question": {"Message": "q" * (MAX_MESSAGE_CHARS + 1)},
        "messages": {"Message": "hi", "ConversationHistory": _history(MAX_HISTORY_ENTRIES + 1, 1)},
        "message length": {"Message": "hi", "ConversationHistory": _history(1, MAX_HISTORY_ENTRY_CHARS + 1)},
        "history length": {
            "Message": "hi",
            "ConversationHistory": _history(MAX_HISTORY_CHARS // MAX_HISTORY_ENTRY_CHARS + 1, MAX_HISTORY_ENTRY_CHARS),
        },
    }
    answers = {}
    for label, extra in over.items():
        status, body = probe.as_user(
            deployment, accounts["chat-shared"], SEND, {"input": {"CallId": meeting.call_id, **extra}}
        )
        sent = ((body or {}).get("data") or {}).get("sendChatMessage") or {}
        answers[label] = (status, bool(sent.get("MessageId")), probe.error_text(body))
    started = {label: answer for label, answer in answers.items() if answer[1]}
    assert not started, f"a question over a size limit was started: {started}"
    named = ("longer than", "more than")
    unexplained = {label: answer for label, answer in answers.items() if not any(w in answer[2] for w in named)}
    assert not unexplained, f"a refusal did not name the limit: {unexplained}"
