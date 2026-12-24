#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The business_context tool (AWS Context): who is offered it, what it asks and what it answers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import business_context as bc
import pytest

ARN = "arn:aws:context:us-east-1:123456789012:agent-context/ac-1"
OTHER = "arn:aws:context:us-west-2:123456789012:agent-context/ac-2"
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def credentials(minutes=15):
    return {
        "AccessKeyId": "ASIAEXAMPLE",
        "SecretAccessKey": "secret",
        "SessionToken": "session",
        "Expiration": (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(),
    }


def test_the_configured_contexts_are_read_in_order_without_repeats() -> None:
    environ = {bc.ARNS_ENV: f"{ARN},,{OTHER}, {ARN},not-an-arn"}
    assert bc.configured_arns(environ) == [ARN, OTHER]
    assert bc.configured_arns({}) == []


@pytest.mark.parametrize(
    "scope,creds,arns,expected",
    [
        ("", "fresh", ARN, True),
        ("meeting_chat", "fresh", ARN, False),
        ("voice_assistant", "fresh", ARN, False),
        ("wake_phrase", "fresh", ARN, False),
        ("participant_page", "fresh", ARN, False),
        ("", None, ARN, False),
        ("", "expiring", ARN, False),
        ("", "fresh", "", False),
    ],
)
def test_only_the_meeting_pages_own_chat_with_the_askers_credentials_is_offered_it(scope, creds, arns, expected):
    made = {"fresh": credentials(), "expiring": credentials(minutes=0.5), None: None}[creds]
    assert bc.offered(scope, made, {bc.ARNS_ENV: arns}) is expected


@pytest.mark.parametrize(
    "value",
    [{}, {"AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": "c"},
     {"AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": "c", "Expiration": "soon"}, "creds"],
)
def test_incomplete_credentials_are_not_used(value) -> None:
    assert not bc.usable_credentials(value)


class Described:
    def __init__(self, fail_for=()):
        self.fail_for = fail_for

    def get_agent_context(self, agentContextId):  # noqa: N803
        if agentContextId in self.fail_for:
            raise RuntimeError("AccessDenied")
        return {"name": "meetings", "description": "Meeting summaries."}


def test_each_context_is_named_and_described_or_named_by_its_id() -> None:
    found = bc.registered_contexts([ARN, OTHER], client_for=lambda region: Described(fail_for=(OTHER,)))
    assert found == [
        bc.RegisteredContext("meetings", ARN, "Meeting summaries."),
        bc.RegisteredContext("ac-2", OTHER, ""),
    ]
    assert "- meetings: Meeting summaries." in bc.describe(found)


class Retriever:
    def __init__(self, response=None, error=None):
        self.calls = []
        self.response = response or {}
        self.error = error

    def agentic_retrieve(self, **request):
        self.calls.append(request)
        if self.error:
            raise self.error
        return self.response


NODE = {
    "nodeId": "document:KB%3ADS%3Alma-summary-1",
    "entityType": "NODE",
    "properties": {
        "name": {"stringValue": "lma-summary-1"},
        "attributes": {"stringValue": json.dumps({"CallId": "Weekly", "MeetingUrl": "https://lma.example.com/#/calls/Weekly"})},
    },
}


def test_the_answer_cites_each_meeting_by_its_link() -> None:
    response = {
        "answer": "The renewal ARR is 4.2 million.",
        "retrievedContext": [{"documentId": "lma-summary-1", "entityType": "DOCUMENT"}, NODE],
        "citations": [{"references": [{"documentId": "lma-summary-1"}]}],
    }
    retriever = Retriever(response)
    tool = bc.make_business_context([bc.RegisteredContext("meetings", ARN, "")], credentials(),
                                    client_for=lambda region: retriever)
    answer = tool("What is the renewal ARR?")
    assert answer == "The renewal ARR is 4.2 million.\n\nSources:\n[1] https://lma.example.com/#/calls/Weekly"
    assert retriever.calls == [{
        "agentContextId": ARN,
        "messages": [{"role": "USER", "content": "What is the renewal ARR?"}],
        "retrievalConfiguration": {"maxIterations": bc.MAX_ITERATIONS},
    }]


def test_the_context_is_chosen_by_name_and_each_is_asked_in_its_region() -> None:
    regions = []
    retriever = Retriever({"answer": "x"})

    def client_for(region):
        regions.append(region)
        return retriever

    contexts = [bc.RegisteredContext("meetings", ARN, ""), bc.RegisteredContext("sales", OTHER, "")]
    tool = bc.make_business_context(contexts, credentials(), client_for=client_for)
    assert tool("q", "nope").startswith("Name one of these contexts: meetings, sales")
    tool("q", "sales")
    assert retriever.calls[-1]["agentContextId"] == OTHER and regions == ["us-west-2"]


@pytest.mark.parametrize(
    "response,expected",
    [
        ({"answer": ""}, bc.NO_ANSWER),
        ({"authorizationRequired": {"authorizationUrl": "https://idp.example.com/signin"}},
         "This answer needs data from a source the user has not signed in to yet. "
         "Ask the user to sign in at https://idp.example.com/signin and then ask again."),
    ],
)
def test_no_answer_and_a_needed_sign_in_are_said_plainly(response, expected) -> None:
    assert bc.format_answer(response) == expected


def test_a_failed_request_is_reported_without_its_details() -> None:
    results = []
    tool = bc.make_business_context([bc.RegisteredContext("meetings", ARN, "")], credentials(),
                                    client_for=lambda region: Retriever(error=RuntimeError("AccessDenied: arn...")),
                                    on_result=lambda text, ok: results.append((text, ok)))
    assert tool("q") == bc.NOT_AVAILABLE
    assert results == [(bc.NOT_AVAILABLE, False)]


def test_a_long_answer_is_cut() -> None:
    assert bc.format_answer({"answer": "x" * (bc.MAX_ANSWER_CHARS + 10)}).endswith(" [truncated]")


def test_the_tool_signs_with_the_askers_credentials() -> None:
    made = {}

    class Session:
        def __init__(self, **kwargs):
            made.update(kwargs)

        def client(self, name, config=None):
            made["service"] = name
            return object()

    creds = credentials()
    bc.user_client(creds, "us-east-1", session_factory=Session)
    assert made == {
        "aws_access_key_id": "ASIAEXAMPLE",
        "aws_secret_access_key": "secret",
        "aws_session_token": "session",
        "region_name": "us-east-1",
        "service": "context",
    }


def test_the_meeting_assistant_builds_the_tool_with_thinking_steps_and_metering(monkeypatch) -> None:
    import strands_meeting_assist_function as handler_module
    import strands_stand_in

    strands_stand_in.install(monkeypatch)
    steps, metered = [], []
    monkeypatch.setattr(handler_module, "LMA_API_CONFIGURED", True)
    monkeypatch.setattr(handler_module, "send_thinking_step_to_appsync",
                        lambda call_id, message_id, step, sequence: steps.append(step))
    monkeypatch.setattr(handler_module.call_metering, "record", lambda *a, **k: metered.append(a) or True)
    monkeypatch.setattr(bc, "registered_contexts", lambda: [bc.RegisteredContext("meetings", ARN, "Meetings.")])
    retriever = Retriever({"answer": "Friday."})
    monkeypatch.setattr(bc, "user_client", lambda creds, region: retriever)
    tool = handler_module.create_business_context_tool(credentials(), "call-1", "msg-1")
    assert tool.__name__ == "business_context" and "- meetings: Meetings." in tool.__doc__
    assert tool("When is the launch?") == "Friday."
    assert [s["type"] for s in steps] == ["tool_use", "tool_result"]
    assert metered == [("call-1", "MeetingAssistant", "context/agentic-retrieve", {"requests": 1})]


def test_the_handler_takes_the_credentials_out_of_the_event_before_logging(monkeypatch) -> None:
    import strands_meeting_assist_function as handler_module

    logged = []
    monkeypatch.setattr(handler_module.logger, "debug", lambda *a, **k: logged.append(a))
    event = {"userInput": "", "callId": "c", "context_credentials": credentials()}
    handler_module.handler(event, None)
    assert "context_credentials" not in event
    assert "secret" not in json.dumps(logged, default=str)
