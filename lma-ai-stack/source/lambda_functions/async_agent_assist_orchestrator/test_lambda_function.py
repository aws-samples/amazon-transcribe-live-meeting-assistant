#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's answer segments, as the orchestrator writes them.

An answer is a transcript segment: placed on the meeting's transcript timeline
(seconds from the start of the meeting) and stored under the assistant's name.
A wake-phrase answer takes the times of the segment that asked; a question
from the meeting page's chat arrives with a wall-clock time and is placed where
the meeting's transcript has reached. The Kinesis writer, the meeting-assist
Lambda and DynamoDB are stand-ins.
"""

from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


class StubLogger:
    """Stands in for aws_lambda_powertools.Logger."""

    def __init__(self, *args, **kwargs):
        pass

    def inject_lambda_context(self, handler):
        return handler

    def debug(self, *args, **kwargs):
        pass

    info = warning = error = exception = debug


# Each dotted name needs its own entry, and the stubs are scoped to this
# import, so another test module in the same session that imports the real
# Powertools or the real layer is not handed them. The expiry is not under test
# here (it is the Retention section's), so the layer's helper is a stub too.
_STUBS = {
    "aws_lambda_powertools": mock.MagicMock(Logger=StubLogger),
    "aws_lambda_powertools.utilities": mock.MagicMock(),
    "aws_lambda_powertools.utilities.typing": mock.MagicMock(),
    "eventprocessor_utils": mock.MagicMock(get_transcription_ttl=lambda: 0),
}

with mock.patch.dict(sys.modules, _STUBS):
    import lambda_function as orchestrator  # noqa: E402

# A wall-clock time, as the meeting page's chat stamps its questions.
WALL_CLOCK = 1_794_240_852.0

# The requests the orchestrator sent the meeting-assist Lambda, in the last run.
REQUESTS: List[Dict[str, Any]] = []


class _Table:
    """A stand-in DynamoDB client holding meeting records by key."""

    def __init__(
        self, items: Dict[str, Dict[str, Any]] | None = None, error: Exception | None = None
    ):
        self.items = items or {}
        self.error = error
        self.requests: List[Dict[str, Any]] = []

    def get_item(self, **kwargs):
        self.requests.append(kwargs)
        if self.error:
            raise self.error
        item = self.items.get(kwargs["Key"]["PK"]["S"])
        return {"Item": item} if item is not None else {}


@pytest.fixture
def written(monkeypatch):
    """Run the orchestrator for a question; return the segments it wrote to Kinesis."""
    segments: List[Dict[str, Any]] = []

    def put_record(**kwargs):
        segments.append(json.loads(kwargs["Data"]))

    class _Lambda:
        @staticmethod
        def invoke(**kwargs):
            REQUESTS.append(json.loads(kwargs["Payload"]))
            return {
                "Payload": io.BytesIO(json.dumps({"message": "The launch is on Friday."}).encode())
            }

    monkeypatch.setattr(orchestrator.KINESIS_CLIENT, "put_record", put_record)
    monkeypatch.setattr(orchestrator, "AGENT_ASSIST_CLIENT", _Lambda())
    monkeypatch.setattr(orchestrator, "CALL_DATA_STREAM_NAME", "CallDataStream")
    monkeypatch.setattr(orchestrator, "DYNAMODB_TABLE_NAME", "EventSourcingTable")
    monkeypatch.setattr(orchestrator, "get_transcription_ttl", lambda: 0)

    def run(message: Dict[str, Any], table: _Table) -> List[Dict[str, Any]]:
        monkeypatch.setattr(orchestrator, "DYNAMODB_CLIENT", table)
        segments.clear()
        REQUESTS.clear()
        orchestrator.publish_lambda_agent_assist_transcript_segment(
            {
                "CallId": "call-1",
                "SegmentId": "q-1",
                "Transcript": "when is the launch?",
                "IsPartial": False,
                **message,
            }
        )
        return list(segments)

    return run


def _meeting(millis: float) -> _Table:
    return _Table({"c#call-1": {"TotalConversationDurationMillis": {"N": str(millis)}}})


CHAT_QUESTION = {
    "Channel": "CHAT_ASSISTANT",
    "StartTime": WALL_CLOCK,
    "EndTime": WALL_CLOCK + 1,
    "MessageId": "chat-1",
}


def test_an_assistant_answer_is_placed_at_its_meeting_time(written):
    checking, answer = written(CHAT_QUESTION, _meeting(754_500))
    for segment in (checking, answer):
        assert segment["Channel"] == "CHAT_ASSISTANT"
        assert segment["StartTime"] == pytest.approx(754.5)
        assert segment["EndTime"] == pytest.approx(754.501)
    assert answer["Transcript"] == "The launch is on Friday."


def test_an_assistant_answer_is_labelled_as_the_assistant(written):
    for message in (
        CHAT_QUESTION,
        {"Channel": "AGENT_ASSISTANT", "StartTime": 12.0, "EndTime": 14.0},
    ):
        for segment in written(message, _meeting(20_000)):
            assert segment["Speaker"] == orchestrator.ASSISTANT_SPEAKER == "Meeting Assistant"


def test_the_meeting_time_is_read_from_the_meeting_record(written):
    table = _meeting(1_000)
    written(CHAT_QUESTION, table)
    assert table.requests == [
        {
            "TableName": "EventSourcingTable",
            "Key": {"PK": {"S": "c#call-1"}, "SK": {"S": "c#call-1"}},
            "ProjectionExpression": "TotalConversationDurationMillis",
        }
    ]


@pytest.mark.parametrize(
    "table",
    [
        _Table(),  # no meeting record
        _Table({"c#call-1": {}}),  # no speech yet
        _Table(error=RuntimeError("throttled")),  # unreadable
    ],
)
def test_an_answer_with_no_meeting_time_is_placed_at_the_start_never_at_a_wall_clock_time(
    written, table
):
    for segment in written(CHAT_QUESTION, table):
        assert segment["StartTime"] == 0.0
        assert segment["EndTime"] == pytest.approx(0.001)


def test_a_wake_phrase_answer_keeps_the_time_of_the_segment_that_asked(written):
    table = _meeting(99_000)
    checking, answer = written(
        {"Channel": "AGENT_ASSISTANT", "StartTime": 12.0, "EndTime": 14.0}, table
    )
    for segment in (checking, answer):
        assert segment["Channel"] == "AGENT_ASSISTANT"
        assert segment["StartTime"] == 12.0
        assert segment["EndTime"] == pytest.approx(14.001)
    # The meeting record is read for its capture source only, not its time.
    assert [request["ProjectionExpression"] for request in table.requests] == ["CaptureSource"]


def test_a_wake_phrase_request_is_sent_as_an_in_meeting_request(written):
    # Spoken in the meeting by whoever is in it, so the meeting assistant
    # answers it as the In-meeting requests setting allows.
    written({"Channel": "AGENT_ASSISTANT", "StartTime": 12.0, "EndTime": 14.0}, _meeting(0))
    assert [request.get("toolScope") for request in REQUESTS] == ["wake_phrase"]


def test_a_question_from_the_meeting_pages_chat_carries_no_in_meeting_scope(written):
    # The signed-in user's own question: answered with every tool, as before.
    written(CHAT_QUESTION, _meeting(0))
    assert len(REQUESTS) == 1
    assert "toolScope" not in REQUESTS[0]
    assert "requestChannel" not in REQUESTS[0]


@pytest.mark.parametrize("channel", ["LOCAL", "REMOTE"])
def test_a_wake_phrase_request_carries_its_channel_and_the_capture_source(written, channel):
    """What the meeting assistant tells the owner's own microphone from (inMeetingRequesters)."""
    table = _Table({"c#call-1": {"CaptureSource": {"S": "STREAM_AUDIO"}}})
    written({"Channel": channel, "StartTime": 12.0, "EndTime": 14.0}, table)
    assert REQUESTS[0]["requestChannel"] == channel
    assert REQUESTS[0]["requestCaptureSource"] == "STREAM_AUDIO"


@pytest.mark.parametrize(
    "table", [_Table(), _Table({"c#call-1": {}}), _Table(error=RuntimeError("throttled"))]
)
def test_a_capture_source_that_cannot_be_read_is_sent_as_unknown(written, table):
    written({"Channel": "LOCAL", "StartTime": 12.0, "EndTime": 14.0}, table)
    assert REQUESTS[0]["requestCaptureSource"] == ""


PARTICIPANT_QUESTION = {
    **CHAT_QUESTION,
    "Owner": "pat@example.com",
    "RequesterRole": "Participant",
    "MeetingOwner": "owner@example.com",
}


def test_a_participants_question_is_answered_under_participant_use_for_the_owner(written):
    written(PARTICIPANT_QUESTION, _meeting(1_000))
    (request,) = REQUESTS
    assert request["toolScope"] == "participant_page"
    assert request["userEmail"] == "owner@example.com"
    assert "requestChannel" not in request


def test_a_participants_question_and_answer_are_not_added_to_the_transcript(written):
    assert written(PARTICIPANT_QUESTION, _meeting(1_000)) == []
    # Only a Participant's: another user's question on the meeting page is kept.
    assert len(written({**CHAT_QUESTION, "RequesterRole": "User"}, _meeting(1_000))) == 2
    # And the role counts only with the meeting page's chat channel.
    spoken = {
        "Channel": "AGENT_ASSISTANT",
        "StartTime": 1.0,
        "EndTime": 2.0,
        "RequesterRole": "Participant",
    }
    assert len(written(spoken, _meeting(1_000))) == 2
    assert REQUESTS[-1]["toolScope"] == "wake_phrase"


def test_a_chat_question_names_the_person_its_answer_is_streamed_to(written):
    written({**CHAT_QUESTION, "Requester": "sam@example.com"}, _meeting(0))
    (request,) = REQUESTS
    assert request["requester"] == "sam@example.com"
    # Not written into the transcript segment the answer is stored as.
    assert "Requester" not in request["transcript_segment_args"]


ATTACHED = {
    "ConversationId": "3f2c9a4e-1b7d-4c55-9a0e-6b1f2d3c4e5f",
    "Attachments": [{"AttachmentId": "abc", "FileName": "plan.pdf"}],
}


def test_the_files_attached_to_a_chat_question_reach_the_meeting_assistant_only(written):
    written(
        {**CHAT_QUESTION, "Requester": "sam@example.com", "AssistantAttachments": ATTACHED},
        _meeting(0),
    )
    (request,) = REQUESTS
    assert request["assistant_attachments"] == ATTACHED
    # Never in what is written to the meeting's transcript.
    assert "AssistantAttachments" not in request["transcript_segment_args"]


def test_the_answer_to_a_question_asked_with_files_is_not_added_to_the_transcript(written):
    """It is streamed to the asker only, as a Participant's is: it may quote their files."""
    assert (
        written(
            {**CHAT_QUESTION, "Requester": "sam@example.com", "AssistantAttachments": ATTACHED},
            _meeting(0),
        )
        == []
    )
    # A later question of that conversation, which names it and no files, is kept too.
    follow_up = {"ConversationId": ATTACHED["ConversationId"], "Attachments": []}
    assert (
        written(
            {**CHAT_QUESTION, "Requester": "sam@example.com", "AssistantAttachments": follow_up},
            _meeting(0),
        )
        == []
    )
    # A question of a conversation that never had files is added as before.
    assert len(written({**CHAT_QUESTION, "Requester": "sam@example.com"}, _meeting(0))) == 2


def test_files_named_by_a_participants_question_are_not_passed_on(written):
    written(
        {**PARTICIPANT_QUESTION, "Requester": "pat@example.com", "AssistantAttachments": ATTACHED},
        _meeting(1_000),
    )
    assert "assistant_attachments" not in REQUESTS[0]


def test_a_spoken_request_names_nobody_to_stream_its_answer_to(written):
    spoken = {"Channel": "AGENT_ASSISTANT", "StartTime": 1.0, "EndTime": 2.0}
    written({**spoken, "Requester": "sam@example.com"}, _meeting(0))
    assert "requester" not in REQUESTS[0]


def test_the_person_who_asked_is_passed_on_for_the_metering_records(written):
    written({**CHAT_QUESTION, "RequestedBy": "sam@example.com"}, _meeting(0))
    (request,) = REQUESTS
    assert request["requested_by"] == "sam@example.com"
    # An MCP question names nobody to stream to, only who asked.
    assert "requester" not in request
    assert "RequestedBy" not in request["transcript_segment_args"]


def test_a_spoken_request_is_metered_for_nobody(written):
    spoken = {"Channel": "AGENT_ASSISTANT", "StartTime": 1.0, "EndTime": 2.0}
    written({**spoken, "RequestedBy": "sam@example.com"}, _meeting(0))
    assert "requested_by" not in REQUESTS[0]


NAMED_ID = "mcp-1794240852-" + "0123456789abcdef" * 2


def test_an_answer_is_stored_under_the_id_its_caller_named(written):
    """ask_meeting_assistant names the id, to read the answer back once it is stored."""
    checking, answer = written({**CHAT_QUESTION, "AnswerSegmentId": NAMED_ID}, _meeting(1))
    assert checking["SegmentId"] == answer["SegmentId"] == NAMED_ID
    assert checking["IsPartial"] is True and answer["IsPartial"] is False


@pytest.mark.parametrize(
    "named", [None, "", "x" * 129, "s#other", 7, "mcp-1794240852-ab12", NAMED_ID + "0"]
)
def test_an_answer_without_an_id_of_the_tools_form_gets_a_new_one(written, named):
    checking, answer = written({**CHAT_QUESTION, "AnswerSegmentId": named}, _meeting(1))
    assert checking["SegmentId"] == answer["SegmentId"]
    assert len(checking["SegmentId"]) == 36 and checking["SegmentId"] != named


def test_a_named_id_is_used_only_for_a_question_on_the_assistant_chat(written):
    spoken = {"Channel": "AGENT_ASSISTANT", "StartTime": 1.0, "EndTime": 2.0}
    checking, answer = written({**spoken, "AnswerSegmentId": NAMED_ID}, _meeting(1))
    assert checking["SegmentId"] == answer["SegmentId"] != NAMED_ID


def test_the_meeting_assistant_is_waited_for_as_long_as_it_may_run_and_not_retried():
    config = orchestrator.AGENT_ASSIST_CLIENT.meta.config
    assert config.read_timeout >= 300
    assert config.retries["total_max_attempts"] == 1


def test_an_assistant_that_does_not_answer_fails_no_invocation(written, monkeypatch):
    """Lambda retries a failed asynchronous invocation, which would ask the assistant again."""

    class _Timeout:
        @staticmethod
        def invoke(**_kwargs):
            raise TimeoutError("Read timeout on endpoint URL")

    monkeypatch.setattr(orchestrator, "AGENT_ASSIST_CLIENT", _Timeout())
    checking, closed = written({**CHAT_QUESTION, "AnswerSegmentId": NAMED_ID}, _meeting(1))
    # The placeholder is closed, under its own id, rather than left in place.
    assert checking["IsPartial"] is True and closed["IsPartial"] is False
    assert closed["SegmentId"] == checking["SegmentId"] == NAMED_ID
    assert closed["Transcript"] == orchestrator.NO_ANSWER_TEXT


def test_the_no_answer_text_is_the_one_the_mcp_tool_reports_as_failed():
    tool = Path(__file__).resolve().parents[1] / "mcp_analytics" / "tools" / "ask_assistant.py"
    assert f'NO_ANSWER_TEXT = "{orchestrator.NO_ANSWER_TEXT}"' in tool.read_text(encoding="utf-8")


class _Flaky:
    """The meeting assistant's Lambda: raises each of ``errors`` in turn, then answers."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def invoke(self, **_kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"Payload": io.BytesIO(json.dumps({"message": "Friday."}).encode())}


def test_an_invocation_that_did_not_reach_the_assistant_is_retried(monkeypatch):
    from botocore.exceptions import ClientError, EndpointConnectionError  # noqa: PLC0415

    throttled = ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Invoke")
    flaky = _Flaky([throttled, EndpointConnectionError(endpoint_url="https://lambda")])
    monkeypatch.setattr(orchestrator, "AGENT_ASSIST_CLIENT", flaky)
    waits = []
    response = orchestrator.invoke_agent_assist({}, sleep=waits.append)
    assert flaky.calls == 3 and waits == [1, 2]
    assert orchestrator.process_lambda_response(response) == "Friday."


def test_an_invocation_that_may_have_reached_the_assistant_is_not_retried(monkeypatch):
    from botocore.exceptions import ClientError, ReadTimeoutError  # noqa: PLC0415

    for error in (
        ReadTimeoutError(endpoint_url="https://lambda"),
        ClientError({"Error": {"Code": "ServiceException"}}, "Invoke"),
    ):
        flaky = _Flaky([error])
        monkeypatch.setattr(orchestrator, "AGENT_ASSIST_CLIENT", flaky)
        with pytest.raises(type(error)):
            orchestrator.invoke_agent_assist({}, sleep=lambda _s: None)
        assert flaky.calls == 1


def test_the_named_id_form_is_the_one_the_mcp_tool_makes():
    """An id the tool makes is stored under; one the tool would refuse is not."""
    import re  # noqa: PLC0415
    import uuid  # noqa: PLC0415

    tool = Path(__file__).resolve().parents[1] / "mcp_analytics" / "tools" / "ask_assistant.py"
    source = tool.read_text(encoding="utf-8")
    made = re.search(r'answer_id = f"mcp-\{int\(now\)\}-\{uuid\.uuid4\(\)\.hex\}"', source)
    assert made, "ask_meeting_assistant no longer makes its answer ids as this test expects"
    pattern = re.compile(re.search(r'ANSWER_ID = re\.compile\(r"([^"]+)"\)', source).group(1))
    for candidate in (f"mcp-1794240852-{uuid.uuid4().hex}", "mcp-1794240852-ab12", NAMED_ID + "0"):
        assert bool(pattern.match(candidate)) == bool(
            orchestrator.ANSWER_SEGMENT_ID.match(candidate)
        ), candidate


CREDENTIALS = {
    "AccessKeyId": "ASIAEXAMPLE",
    "SecretAccessKey": "secret-value",
    "SessionToken": "session-value",
    "Expiration": "2026-12-24T12:15:00+00:00",
}


def test_a_chat_questions_aws_context_credentials_reach_the_meeting_assistant_only(written):
    segments = written(
        {**CHAT_QUESTION, "Requester": "sam@example.com", "ContextCredentials": CREDENTIALS},
        _meeting(0),
    )
    (request,) = REQUESTS
    assert request["context_credentials"] == CREDENTIALS
    assert "ContextCredentials" not in request["transcript_segment_args"]
    assert segments and not any("secret-value" in json.dumps(s) for s in segments)


def test_aws_context_credentials_are_passed_for_no_other_request(written):
    written(
        {**PARTICIPANT_QUESTION, "Requester": "pat@example.com", "ContextCredentials": CREDENTIALS},
        _meeting(1_000),
    )
    assert "context_credentials" not in REQUESTS[0]
    spoken = {
        "Channel": "AGENT_ASSISTANT",
        "StartTime": 1.0,
        "EndTime": 2.0,
        "ContextCredentials": CREDENTIALS,
    }
    written(spoken, _meeting(0))
    assert "context_credentials" not in REQUESTS[0]


def test_aws_context_credentials_are_kept_out_of_the_debug_log(monkeypatch):
    logged = []
    monkeypatch.setattr(orchestrator.LOGGER, "debug", lambda *a, **k: logged.append((a, k)))
    seen = []
    monkeypatch.setattr(orchestrator, "IS_LAMBDA_AGENT_ASSIST_ENABLED", True)
    monkeypatch.setattr(
        orchestrator,
        "publish_lambda_agent_assist_transcript_segment",
        lambda data: seen.append(data) or {},
    )
    orchestrator.handler({**CHAT_QUESTION, "ContextCredentials": CREDENTIALS}, _LambdaContext())
    assert seen[0]["ContextCredentials"] == CREDENTIALS
    assert "secret-value" not in json.dumps(logged, default=str)


class _LambdaContext:
    function_name = "orchestrator"
    memory_limit_in_mb = 128
    invoked_function_arn = "arn:aws:lambda:us-east-1:123456789012:function:orchestrator"
    aws_request_id = "req-1"
