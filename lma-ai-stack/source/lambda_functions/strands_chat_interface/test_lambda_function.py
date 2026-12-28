#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Who may ask the meeting page's assistant about a meeting, and what is passed on.

No AWS: the meetings table and the orchestrator are stand-ins.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN"] = "orchestrator-function"
os.environ["EVENT_SOURCING_TABLE_NAME"] = "lma-call-events"

HERE = Path(__file__).resolve().parent
# lma_request_limits and lma_config, from the configuration layer.
LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))
_SPEC = importlib.util.spec_from_file_location(
    "strands_chat_interface_fn", HERE / "lambda_function.py"
)
chat = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(chat)

OWNER = "owner@example.com"
PAT = "pat@example.com"
SHARED_USER = "sam@example.com"


class Counter:
    """The daily request count's conditional update, as DynamoDB applies it."""

    def __init__(self):
        self.counts = {}

    def update_item(self, **kwargs):
        key = (kwargs["Key"]["PK"]["S"], kwargs["Key"]["SK"]["S"])
        values = kwargs["ExpressionAttributeValues"]
        count = self.counts.get(key, 0)
        if ":limit" in values:
            if count >= int(values[":limit"]["N"]):
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "Update")
            self.counts[key] = count + 1
        else:
            self.counts[key] = count - 1
        return {}


@pytest.fixture(autouse=True)
def counter(monkeypatch):
    """Every question is counted here rather than in DynamoDB."""
    made = Counter()
    monkeypatch.setattr(chat, "counter_client", lambda: made)
    return made


def limited_to(monkeypatch, limit):
    monkeypatch.setattr(chat.lma_request_limits, "daily_limit", lambda is_admin, read=None: limit)


class Table:
    def __init__(self, meeting):
        self.meeting = meeting

    def get_item(self, **kwargs):
        assert kwargs["Key"] == {"PK": "c#m1", "SK": "c#m1"}
        return {"Item": dict(self.meeting)} if self.meeting else {}


@pytest.fixture
def ask(monkeypatch):
    sent = []

    class Lambda:
        def invoke(self, **kwargs):
            sent.append(json.loads(kwargs["Payload"]))

    monkeypatch.setattr(chat, "lambda_client", Lambda())

    def run(username, groups, meeting):
        monkeypatch.setattr(
            chat, "dynamodb", type("R", (), {"Table": lambda self, _n: Table(meeting)})()
        )
        sent.clear()
        run.returned = chat.lambda_handler(
            {
                "arguments": {"input": {"CallId": "m1", "Message": "what was decided?"}},
                "identity": {"username": username, "groups": groups},
            },
            None,
        )
        return sent[0]

    return run


MEETING = {"Owner": OWNER, "SharedWith": [PAT, SHARED_USER]}


def test_a_participant_the_meeting_is_shared_with_is_answered_under_participant_use(ask) -> None:
    payload = ask(PAT, ["Participant"], MEETING)
    assert payload["RequesterRole"] == "Participant"
    assert payload["MeetingOwner"] == OWNER
    assert payload["Channel"] == "CHAT_ASSISTANT"


@pytest.mark.parametrize(
    "username,groups",
    [(OWNER, ["User"]), (SHARED_USER, ["User"]), ("admin@example.com", ["Admin"])],
)
def test_the_owner_a_shared_user_and_an_admin_ask_as_before(ask, username, groups) -> None:
    payload = ask(username, groups, MEETING)
    assert "RequesterRole" not in payload and "MeetingOwner" not in payload


@pytest.mark.parametrize(
    "username,groups,meeting",
    [
        ("stranger@example.com", ["Participant"], MEETING),
        ("stranger@example.com", ["User"], MEETING),
        (PAT, ["Participant"], {"Owner": OWNER, "SharedWith": f"[x{PAT}]"}),
        # A Participant reads shared meetings only, not meetings they own.
        (PAT, ["Participant"], {"Owner": PAT, "SharedWith": []}),
        (PAT, ["Participant"], None),
        ("admin@example.com", ["Admin"], None),
    ],
)
def test_a_caller_who_may_not_read_the_meeting_is_refused(ask, username, groups, meeting) -> None:
    with pytest.raises(PermissionError, match="Unauthorized"):
        ask(username, groups, meeting)


@pytest.mark.parametrize(
    "username,groups",
    [
        (OWNER, ["User"]),
        (SHARED_USER, ["User"]),
        (PAT, ["Participant"]),
        ("admin@example.com", ["Admin"]),
    ],
)
def test_the_question_and_its_answer_are_for_the_person_who_asked(ask, username, groups) -> None:
    payload = ask(username, groups, MEETING)
    assert payload["Requester"] == username
    assert ask.returned["Requester"] == username


# ── files attached to the conversation ──────────────────────────────────────

CONVERSATION = "3f2c9a4e-1b7d-4c55-9a0e-6b1f2d3c4e5f"


@pytest.fixture
def ask_with(monkeypatch):
    sent = []

    class Lambda:
        def invoke(self, **kwargs):
            sent.append(json.loads(kwargs["Payload"]))

    monkeypatch.setattr(chat, "lambda_client", Lambda())
    monkeypatch.setattr(
        chat, "dynamodb", type("R", (), {"Table": lambda self, _n: Table(MEETING)})()
    )

    def run(username, groups, **extra):
        sent.clear()
        chat.lambda_handler(
            {
                "arguments": {"input": {"CallId": "m1", "Message": "compare", **extra}},
                "identity": {"username": username, "groups": groups},
            },
            None,
        )
        return sent[0]

    return run


def test_an_owners_attached_files_are_passed_to_the_meeting_assistant(ask_with) -> None:
    payload = ask_with(
        OWNER,
        [],
        ConversationId=CONVERSATION,
        Attachments=[
            {"AttachmentId": "abc_DEF-1", "FileName": "  Q3\nplan.pdf "},
            {"AttachmentId": "abc_DEF-1", "FileName": "again.pdf"},
            {"AttachmentId": "x2", "FileName": None},
        ],
    )
    assert payload["AssistantAttachments"] == {
        "ConversationId": CONVERSATION,
        "Attachments": [
            {"AttachmentId": "abc_DEF-1", "FileName": "Q3 plan.pdf"},
            {"AttachmentId": "x2", "FileName": ""},
        ],
    }


def test_a_question_without_files_carries_none(ask_with) -> None:
    assert "AssistantAttachments" not in ask_with(SHARED_USER, [])


def test_a_later_question_of_a_conversation_with_files_names_the_conversation(ask_with) -> None:
    """Its answer is then kept for the asker too (async_agent_assist_orchestrator)."""
    payload = ask_with(SHARED_USER, [], ConversationId=CONVERSATION)
    assert payload["AssistantAttachments"] == {"ConversationId": CONVERSATION, "Attachments": []}
    # An id that is not a conversation id names nothing.
    assert "AssistantAttachments" not in ask_with(SHARED_USER, [], ConversationId="no")
    # A Participant's answers are kept for them already, and they attach no files.
    assert "AssistantAttachments" not in ask_with(PAT, ["Participant"], ConversationId=CONVERSATION)


def test_a_participant_who_names_files_is_refused(ask_with) -> None:
    with pytest.raises(PermissionError):
        ask_with(
            PAT, ["Participant"], ConversationId=CONVERSATION, Attachments=[{"AttachmentId": "a1"}]
        )


@pytest.mark.parametrize(
    "extra",
    [
        {"Attachments": [{"AttachmentId": "a1"}]},
        {"ConversationId": "../x", "Attachments": [{"AttachmentId": "a1"}]},
        {"ConversationId": CONVERSATION, "Attachments": [{"AttachmentId": "../../other"}]},
        {
            "ConversationId": CONVERSATION,
            "Attachments": [{"AttachmentId": f"a{i}"} for i in range(6)],
        },
    ],
)
def test_a_malformed_list_of_files_is_refused(ask_with, extra) -> None:
    with pytest.raises(ValueError):
        ask_with(OWNER, [], **extra)


def _history(count, chars):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * chars}
        for i in range(count)
    ]


def test_chat_passes_on_conversation_history_within_the_limits(ask_with) -> None:
    # At the message-count and total limits at once, with one message at the
    # per-message limit.
    per_entry = chat.MAX_HISTORY_CHARS // chat.MAX_HISTORY_ENTRIES
    history = _history(chat.MAX_HISTORY_ENTRIES, per_entry)
    history[0]["content"] = "z" * chat.MAX_HISTORY_ENTRY_CHARS
    spare = chat.MAX_HISTORY_ENTRY_CHARS - per_entry
    for entry in history[1 : 2 + spare // per_entry]:
        entry["content"] = ""
    room = chat.MAX_HISTORY_CHARS - sum(len(e["content"]) for e in history)
    history[-1]["content"] += "w" * room
    assert sum(len(e["content"]) for e in history) == chat.MAX_HISTORY_CHARS
    assert max(len(e["content"]) for e in history) == chat.MAX_HISTORY_ENTRY_CHARS
    payload = ask_with(OWNER, [], ConversationHistory=history)
    assert payload["ConversationHistory"] == history


@pytest.mark.parametrize(
    "history",
    [
        pytest.param(_history(chat.MAX_HISTORY_ENTRIES + 1, 1), id="too-many-messages"),
        pytest.param(_history(1, chat.MAX_HISTORY_ENTRY_CHARS + 1), id="message-too-long"),
        pytest.param(
            _history(
                chat.MAX_HISTORY_CHARS // chat.MAX_HISTORY_ENTRY_CHARS,
                chat.MAX_HISTORY_ENTRY_CHARS,
            )
            + [{"role": "user", "content": "x"}],
            id="history-too-long",
        ),
        pytest.param("not a list", id="not-a-list"),
        pytest.param([{"role": "user"}], id="message-without-content"),
    ],
)
def test_chat_refuses_conversation_history_over_the_limit(ask_with, history) -> None:
    with pytest.raises(ValueError):
        ask_with(OWNER, [], ConversationHistory=history)


@pytest.mark.parametrize("groups", [["Admin"], [], ["Participant"]])
def test_chat_refuses_a_question_over_the_length_limit(monkeypatch, groups) -> None:
    sent = []
    monkeypatch.setattr(
        chat, "lambda_client", type("L", (), {"invoke": lambda self, **kw: sent.append(kw)})()
    )
    monkeypatch.setattr(
        chat, "dynamodb", type("R", (), {"Table": lambda self, _n: Table(MEETING)})()
    )
    for length, refused in ((chat.MAX_MESSAGE_CHARS, False), (chat.MAX_MESSAGE_CHARS + 1, True)):
        event = {
            "arguments": {"input": {"CallId": "m1", "Message": "q" * length}},
            "identity": {"username": PAT, "groups": groups},
        }
        if refused:
            with pytest.raises(ValueError, match="longer than"):
                chat.lambda_handler(event, None)
        else:
            chat.lambda_handler(event, None)
    # Only the question within the limit was passed on.
    assert len(sent) == 1


@pytest.mark.parametrize("message", [None, 42, ["q"]])
def test_a_question_that_is_not_text_is_refused_as_such(message) -> None:
    with pytest.raises(ValueError, match="must be text"):
        chat.checked_history(message, None)


# ── the daily request limit ─────────────────────────────────────────────────


def test_each_question_is_counted_against_the_askers_day(ask, counter) -> None:
    ask(SHARED_USER, ["User"], MEETING)
    ask(SHARED_USER, ["User"], MEETING)
    ask(OWNER, ["User"], MEETING)
    by_user = {
        pk: n for (pk, sk), n in counter.counts.items() if sk.startswith("assistant-requests#")
    }
    assert by_user == {f"usr#{SHARED_USER}": 2, f"usr#{OWNER}": 1}


def test_a_question_over_the_daily_limit_is_refused_and_not_passed_on(ask, monkeypatch) -> None:
    limited_to(monkeypatch, 1)
    ask(PAT, ["Participant"], MEETING)
    with pytest.raises(chat.lma_request_limits.DailyLimitReached, match="00:00 UTC"):
        ask(PAT, ["Participant"], MEETING)


def test_a_question_refused_for_another_reason_is_not_counted(ask, counter) -> None:
    with pytest.raises(PermissionError):
        ask("stranger@example.com", ["User"], MEETING)
    assert counter.counts == {}


def test_a_question_that_could_not_be_passed_on_is_given_back(ask, counter, monkeypatch) -> None:
    def fails(**_kwargs):
        raise RuntimeError("throttled")

    monkeypatch.setattr(
        chat, "lambda_client", type("L", (), {"invoke": lambda self, **kw: fails()})()
    )
    with pytest.raises(RuntimeError):
        ask(OWNER, ["User"], MEETING)
    assert set(counter.counts.values()) == {0}


@pytest.mark.parametrize(
    "username,groups", [(OWNER, ["User"]), (PAT, ["Participant"]), ("admin@example.com", ["Admin"])]
)
def test_the_orchestrator_is_told_who_asked(ask, username, groups) -> None:
    assert ask(username, groups, MEETING)["RequestedBy"] == username


# ── AWS Context credentials (docs/aws-context.md) ───────────────────────────

ROLE = "arn:aws:iam::123456789012:role/LMA-AwsContextUser"


class Sts:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def assume_role_with_web_identity(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise ClientError(
                {"Error": {"Code": "InvalidIdentityToken"}}, "AssumeRoleWithWebIdentity"
            )
        from datetime import datetime, timezone

        return {
            "Credentials": {
                "AccessKeyId": "ASIAEXAMPLE",
                "SecretAccessKey": "secret",
                "SessionToken": "session",
                "Expiration": datetime(2026, 12, 24, 12, 15, tzinfo=timezone.utc),
            }
        }


@pytest.fixture
def ask_with_token(monkeypatch):
    sent = []

    class Lambda:
        def invoke(self, **kwargs):
            sent.append(json.loads(kwargs["Payload"]))

    monkeypatch.setattr(chat, "lambda_client", Lambda())
    monkeypatch.setattr(
        chat, "dynamodb", type("R", (), {"Table": lambda self, _n: Table(MEETING)})()
    )

    def run(username, groups, token="id-token", sts=None, role=ROLE):
        if role:
            monkeypatch.setenv("AWS_CONTEXT_USER_ROLE_ARN", role)
        else:
            monkeypatch.delenv("AWS_CONTEXT_USER_ROLE_ARN", raising=False)
        run.sts = sts or Sts()
        monkeypatch.setattr(chat, "sts_client", lambda: run.sts)
        sent.clear()
        event = {
            "arguments": {"input": {"CallId": "m1", "Message": "what is our renewal ARR?"}},
            "identity": {"username": username, "groups": groups, "sub": "1111-2222"},
        }
        if token is not None:
            event["lmaIdToken"] = token
        run.event = event
        chat.lambda_handler(event, None)
        return sent[0]

    return run


@pytest.mark.parametrize("username,groups", [(OWNER, ["User"]), ("admin@example.com", ["Admin"])])
def test_a_users_question_carries_their_own_aws_context_credentials(
    ask_with_token, username, groups
) -> None:
    payload = ask_with_token(username, groups)
    assert payload["ContextCredentials"] == {
        "AccessKeyId": "ASIAEXAMPLE",
        "SecretAccessKey": "secret",
        "SessionToken": "session",
        "Expiration": "2026-12-24T12:15:00+00:00",
    }
    call = ask_with_token.sts.calls[0]
    assert call["RoleArn"] == ROLE and call["WebIdentityToken"] == "id-token"
    assert call["DurationSeconds"] == 900 and call["RoleSessionName"] == "lma-1111-2222"
    # The token goes no further than this function.
    assert "id-token" not in json.dumps(payload) and "lmaIdToken" not in ask_with_token.event


@pytest.mark.parametrize(
    "groups,token,role",
    [
        (["Participant"], "id-token", ROLE),
        (["User"], None, ROLE),
        (["User"], "", ROLE),
        (["User"], "id-token", ""),
    ],
)
def test_no_aws_context_credentials_without_the_integration_a_token_or_for_a_participant(
    ask_with_token, groups, token, role
) -> None:
    username = PAT if groups == ["Participant"] else SHARED_USER
    payload = ask_with_token(username, groups, token=token, role=role)
    assert "ContextCredentials" not in payload
    assert ask_with_token.sts.calls == []


def test_a_refused_token_still_gets_an_answer_without_aws_context(ask_with_token) -> None:
    payload = ask_with_token(OWNER, ["User"], sts=Sts(fail=True))
    assert (
        "ContextCredentials" not in payload and payload["Transcript"] == "what is our renewal ARR?"
    )
