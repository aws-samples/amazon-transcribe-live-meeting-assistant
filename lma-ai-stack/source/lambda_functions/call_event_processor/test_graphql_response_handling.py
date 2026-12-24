#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""What the call event processor does with each shape AppSync can answer with.

``graphql_helpers/test_response.py`` covers the helpers on their own. These
tests drive the three functions in ``call_event_processor`` that read a field out
of a response, each with the real query built against
``source/api/schema.graphql`` and only the GraphQL transport replaced, so
what is under test is the decision each one makes:

* ``get_call_status`` is documented as fail-open -- an unknown status means the
  caller treats the meeting as still open -- so a response it cannot read must
  give back ``None``, not fail the record.
* ``get_aggregated_sentiment`` reads a list it can legitimately find empty, so a
  response without one aggregates nothing rather than failing the record that
  carried the transcript segment.
* ``get_call_details`` returns fields the caller has no substitute for, so a
  response without them fails the record. That is what gets it redelivered, and
  once the event source mapping's retries are spent its shard and sequence
  number are described to the on-failure destination; returning blanks would
  report success with the meeting half written.

None of them may raise ``AttributeError``: that names neither the field nor the
response, so a batch failing on one leaves nothing to act on.

Powertools and gql's two HTTP transport modules are stubbed, so the only runtime
dependencies this needs are the ones the root Makefile's ``setup-python`` and
``setup-cli-dev`` targets install between them -- gql and graphql-core come from
``lib/lma_sdk[dev]``, so ``setup-python`` alone leaves this skipping. gql's
client and DSL, graphql-core and the layer are the real ones: the queries and
the response reads are the pipeline's own.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import types
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

HERE = Path(__file__).parent
# source/lambda_functions/call_event_processor -> source
SOURCE = HERE.parents[1]
LAYER = SOURCE / "lambda_layers" / "transcript_enrichment_layer"
CONFIG_LAYER = SOURCE / "lambda_layers" / "configuration_layer"
SCHEMA_FILE = SOURCE / "api" / "schema.graphql"
for path in (str(HERE), str(LAYER), str(CONFIG_LAYER)):
    if path not in sys.path:
        sys.path.insert(0, path)


class RecordingLogger:
    """Stands in for aws_lambda_powertools.Logger, keeping what was logged."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.records: List[Dict[str, Any]] = []

    def _record(self, level: str, message: str, *args: Any, **kwargs: Any) -> None:
        # Every kwarg, not only `extra`: an `exc_info` dropped here would let a
        # traceback -- which ends in the exception's own text -- past the
        # assertions below unexamined.
        self.records.append(
            {
                "level": level,
                "message": message % args if args else message,
                "kwargs": kwargs,
            }
        )

    def debug(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._record("DEBUG", message, *args, **kwargs)

    def info(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._record("INFO", message, *args, **kwargs)

    def warning(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._record("WARNING", message, *args, **kwargs)

    def error(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._record("ERROR", message, *args, **kwargs)

    def exception(self, message: str, *args: Any, **kwargs: Any) -> None:
        self._record("EXCEPTION", message, *args, **kwargs)

    def at_level(self, level: str) -> List[str]:
        """The messages logged at one level."""
        return [record["message"] for record in self.records if record["level"] == level]


# Each dotted name needs its own entry: `from a.b import c` imports a, then a.b,
# so a stub for `a` alone does not satisfy the later step.
#
# The two gql transport modules are stubbed rather than the packages behind them
# (aiohttp, requests_toolbelt), which are optional gql extras the lint/test
# environment does not install. Stubbing at the transport boundary keeps the list
# short and independent of which extras happen to be present: the layer's
# appsync_utils only needs the transport classes to exist, and nothing here
# builds a client or opens a connection.
_STUBS: Dict[str, Any] = {
    "aws_lambda_powertools": mock.MagicMock(Logger=RecordingLogger),
    "aws_lambda_powertools.utilities": mock.MagicMock(),
    "aws_lambda_powertools.utilities.typing": mock.MagicMock(),
    "gql.transport.aiohttp": mock.MagicMock(),
    "gql.transport.requests": mock.MagicMock(),
}

# Imported out here, ahead of the stubs, on purpose. ``mock.patch.dict`` restores
# sys.modules to the contents it had on entry, which drops everything imported
# inside the block -- and a second import of graphql-core would hand out a second
# ``GraphQLSchema`` class that gql's DSL then rejects. Anything the test and the
# module under test have to agree on is therefore imported first; only the module
# under test is imported with the stubs in place, so the stubs do not outlive this
# import and reach a sibling test file that wants the real Powertools.
try:
    # The configuration accessor, likewise: a test that stands in for the store
    # it reads settings through has to reach the module the processor uses.
    import lma_config.parameters  # noqa: F401
    from gql.transport.exceptions import TransportQueryError
    from graphql import build_ast_schema, parse
    from graphql.language.printer import print_ast
    from graphql_helpers.response import GraphQLResponseError

    # The metric catalogue, imported here for the same reason as the others: the
    # module under test must get this exact module object, so that the names the
    # tests assert on are the names it emits.
    from metrics_utils import catalogue as metric_names
except ModuleNotFoundError as exc:  # pragma: no cover - depends on the environment
    pytest.skip(
        f"needs gql, graphql-core and the transcript enrichment layer; "
        f"{exc.name} is not installed.",
        allow_module_level=True,
    )

with mock.patch.dict(sys.modules, _STUBS):
    with mock.patch("boto3.Session", return_value=mock.MagicMock()):
        import event_processor.call_event_processor as cep  # noqa: E402

        # In here because its package imports gql's HTTP transports, the ones the
        # stubs stand in for.
        from appsync_utils import execute_gql_query_with_retries  # noqa: E402

# AppSync provides these implicitly, so the committed SDL does not declare them
# and graphql-core cannot build it unaided. Same prelude as the layer's
# graphql_helpers tests, for the same reason.
APPSYNC_PRELUDE = """
scalar AWSDate
scalar AWSTime
scalar AWSDateTime
scalar AWSTimestamp
scalar AWSEmail
scalar AWSJSON
scalar AWSURL
scalar AWSPhone
scalar AWSIPAddress
directive @aws_subscribe(mutations: [String!]!) on FIELD_DEFINITION
directive @aws_auth(cognito_groups: [String!]) on FIELD_DEFINITION
directive @aws_cognito_user_pools(
    cognito_groups: [String!]
) on OBJECT | FIELD_DEFINITION
directive @aws_iam on OBJECT | FIELD_DEFINITION
directive @aws_api_key on OBJECT | FIELD_DEFINITION
directive @aws_oidc on OBJECT | FIELD_DEFINITION
directive @aws_lambda on OBJECT | FIELD_DEFINITION
"""


@pytest.fixture(scope="module")
def schema():
    """The schema the stack deploys, so the queries built here are the real ones."""
    assert SCHEMA_FILE.is_file(), f"schema not found at {SCHEMA_FILE}"
    return build_ast_schema(
        parse(APPSYNC_PRELUDE + SCHEMA_FILE.read_text(encoding="utf-8")),
        assume_valid_sdl=True,
    )


class FakeSession:
    """An AppSync session that answers with a queued response.

    Only ``execute`` is replaced: the query reaching it was built by the function
    under test against the real schema.
    """

    def __init__(self, schema: Any, response: Any) -> None:
        self.client = types.SimpleNamespace(schema=schema)
        self.response = response
        self.queries: List[Any] = []

    async def execute(self, query: Any) -> Any:
        self.queries.append(query)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture(autouse=True)
def quiet_logger():
    """Each test starts with an empty log."""
    cep.LOGGER.records.clear()
    yield
    cep.LOGGER.records.clear()


def run(coroutine):
    """Runs one coroutine to completion on a loop of its own, then closes it."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


# The response shapes AppSync can answer a getCall query with. "populated" is
# the ordinary one; the rest are what the reads have to survive.
GET_CALL_RESPONSES = {
    "populated": {
        "getCall": {
            "CallId": "call-1",
            "Status": "ENDED",
            "CustomerPhoneNumber": "+18005550000",
            "CallSummaryText": "a summary",
            "SharedWith": "someone@example.com",
        }
    },
    "null field": {"getCall": None},
    "errors and no data": {
        "errors": [{"errorType": "MappingTemplate", "path": ["getCall"], "message": "nope"}]
    },
    "none": None,
    "empty dict": {},
    "data without the field": {"getTranscriptSegments": {"TranscriptSegments": []}},
}

UNUSABLE_GET_CALL = [name for name in GET_CALL_RESPONSES if name != "populated"]

# A GraphQL error message that quotes the argument the server rejected, which is
# what these mutations inline into the query document.
MESSAGE_QUOTING_CONTENT = "rejected Transcript 'the figures we discussed'"


# ── get_call_status: fail open ──────────────────────────────────────────────


def test_get_call_status_returns_the_status_when_the_response_carries_it(schema):
    """The ordinary path, so the cases below are not passing for the wrong reason."""
    session = FakeSession(schema, GET_CALL_RESPONSES["populated"])
    status = run(cep.get_call_status(message={"CallId": "call-1"}, appsync_session=session))
    assert status == "ENDED"
    assert cep.LOGGER.at_level("WARNING") == []


@pytest.mark.parametrize("shape", UNUSABLE_GET_CALL)
def test_get_call_status_is_none_for_a_response_it_cannot_read(shape, schema):
    """Fail-open: an unreadable status leaves the meeting treated as still open."""
    session = FakeSession(schema, GET_CALL_RESPONSES[shape])
    status = run(cep.get_call_status(message={"CallId": "call-1"}, appsync_session=session))
    assert status is None


@pytest.mark.parametrize("shape", UNUSABLE_GET_CALL)
def test_get_call_status_logs_the_field_and_the_shape(shape, schema):
    """The log line is the only trace left, so it has to name both."""
    session = FakeSession(schema, GET_CALL_RESPONSES[shape])
    run(cep.get_call_status(message={"CallId": "call-1"}, appsync_session=session))
    warnings = cep.LOGGER.at_level("WARNING")
    assert len(warnings) == 1, f"expected one warning, got {warnings}"
    assert "getCall" in warnings[0]
    assert "dataShape" in warnings[0]


def test_get_call_status_records_a_raised_query_without_a_traceback(schema, monkeypatch):
    """Nothing above sees this exception, so the line is the whole record of it.

    The retry wrapper is replaced rather than driven, so the exception reaches
    ``get_call_status``'s own ``except`` without four attempts of real backoff.
    ``test_execute_query.py`` covers what the wrapper logs on the way.
    """
    error = TransportQueryError(
        "boom",
        errors=[{"errorType": "ServiceUnavailable", "message": MESSAGE_QUOTING_CONTENT}],
    )

    async def raising_execute(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(cep, "execute_gql_query_with_retries", raising_execute)
    session = FakeSession(schema, None)
    status = run(cep.get_call_status(message={"CallId": "call-1"}, appsync_session=session))
    assert status is None, "fail-open: an unreadable status is unknown"

    records = [record for record in cep.LOGGER.records if record["level"] == "ERROR"]
    assert len(records) == 1, f"expected one error record, got {records}"
    assert "ServiceUnavailable" in records[0]["message"]
    assert MESSAGE_QUOTING_CONTENT not in records[0]["message"]
    # The frames, so the line says where the read failed.
    frames = records[0]["kwargs"]["extra"]["frames"]
    assert any("in raising_execute" in frame for frame in frames), frames
    # No traceback anywhere in the record: a rendered one ends in that text.
    assert cep.LOGGER.at_level("EXCEPTION") == []
    assert all("exc_info" not in record["kwargs"] for record in records)


def test_get_call_status_does_not_log_a_transcript_or_an_error_message(schema):
    """A response's own error text can quote the argument the server rejected.

    Every record a default log level would emit, message and kwargs both. The
    debug records are excluded on purpose and not by oversight: the layer's query
    wrapper logs the whole response under ``extra`` at debug, which is the
    affordance that makes a payload inspectable when somebody turns the level up.
    """
    session = FakeSession(
        schema,
        {
            "errors": [
                {"errorType": "MappingTemplate", "message": MESSAGE_QUOTING_CONTENT},
            ]
        },
    )
    run(cep.get_call_status(message={"CallId": "call-1"}, appsync_session=session))
    logged = " ".join(
        f"{record['message']} {record['kwargs']!r}"
        for record in cep.LOGGER.records
        if record["level"] != "DEBUG"
    )
    assert MESSAGE_QUOTING_CONTENT not in logged
    assert "MappingTemplate" in logged


# ── get_call_details: the record fails ──────────────────────────────────────


def test_get_call_details_returns_the_fields_when_the_response_carries_them(schema):
    """The ordinary path."""
    session = FakeSession(schema, GET_CALL_RESPONSES["populated"])
    details = run(cep.get_call_details(message={"CallId": "call-1"}, appsync_session=session))
    assert details["CallId"] == "call-1"
    assert details["SharedWith"] == "someone@example.com"
    assert details["CallSummaryText"] == "a summary"


@pytest.mark.parametrize("shape", UNUSABLE_GET_CALL)
def test_get_call_details_raises_a_named_error_rather_than_an_attribute_error(shape, schema):
    """The record has to fail so it is redelivered and finally preserved."""
    session = FakeSession(schema, GET_CALL_RESPONSES[shape])
    with pytest.raises(GraphQLResponseError) as raised:
        run(cep.get_call_details(message={"CallId": "call-1"}, appsync_session=session))
    assert not isinstance(raised.value, AttributeError)
    assert raised.value.path == ("getCall",)
    errors = cep.LOGGER.at_level("ERROR")
    assert len(errors) == 1, f"expected one error line, got {errors}"
    assert "getCall" in errors[0] and "looksTransient" in errors[0]


def test_get_call_details_marks_a_request_shape_error_as_permanent(schema):
    """Covers the classification, not a shape this session can deliver.

    gql raises ``TransportQueryError`` for a response carrying ``errors`` before
    a caller holds it, so this arrives at ``get_call_details`` only through a
    caller holding an ``ExecutionResult`` or a raw envelope. The classification
    is informational either way -- see ``is_retryable_graphql_response`` -- and
    this asserts it reaches the exception rather than that anything acts on it.
    """
    session = FakeSession(
        schema, {"errors": [{"errorType": "ValidationError", "message": "bad input"}]}
    )
    with pytest.raises(GraphQLResponseError) as raised:
        run(cep.get_call_details(message={"CallId": "call-1"}, appsync_session=session))
    assert raised.value.looks_transient is False


def test_get_call_details_marks_an_unrecognised_failure_as_retryable(schema):
    """Not retrying a transient failure costs a transcript segment."""
    session = FakeSession(schema, GET_CALL_RESPONSES["null field"])
    with pytest.raises(GraphQLResponseError) as raised:
        run(cep.get_call_details(message={"CallId": "call-1"}, appsync_session=session))
    assert raised.value.looks_transient is True


# ── get_aggregated_sentiment: an empty aggregation ──────────────────────────

SENTIMENT_RESPONSES = {
    "populated": {
        "getTranscriptSegmentsWithSentiment": {
            "TranscriptSegmentsWithSentiment": [
                {
                    "Channel": "CALLER",
                    "SegmentId": "segment-1",
                    "StartTime": 0.0,
                    "EndTime": 1.5,
                    "Sentiment": "POSITIVE",
                    "SentimentWeighted": 2.5,
                }
            ]
        }
    },
    "null wrapper": {"getTranscriptSegmentsWithSentiment": None},
    "null list": {"getTranscriptSegmentsWithSentiment": {"TranscriptSegmentsWithSentiment": None}},
    "errors and no data": {"errors": [{"errorType": "ServiceUnavailable", "message": "later"}]},
    "none": None,
    "empty dict": {},
    "data without the field": {"getCall": {"CallId": "call-1"}},
    "null entry in the list": {
        "getTranscriptSegmentsWithSentiment": {"TranscriptSegmentsWithSentiment": [None]}
    },
    "empty list": {"getTranscriptSegmentsWithSentiment": {"TranscriptSegmentsWithSentiment": []}},
}

# A list that came back, holding nothing worth scoring. An empty aggregation is
# the right answer and writing it is right.
SCORES_NOTHING = ["empty list", "null entry in the list"]

# No list came back at all. That is not an answer, and writing an empty
# aggregation for it would replace the stored one.
NO_SEGMENT_LIST = [
    name for name in SENTIMENT_RESPONSES if name not in {"populated", *SCORES_NOTHING}
]


def test_aggregated_sentiment_scores_the_segments_the_response_carries(schema):
    """The ordinary path: a scored segment reaches the aggregation."""
    session = FakeSession(schema, SENTIMENT_RESPONSES["populated"])
    aggregated = run(
        cep.get_aggregated_sentiment(message={"CallId": "call-1"}, appsync_session=session)
    )
    # The segment is stored under CALLER, as a meeting from before 0.4.0 is; the
    # aggregation is written under its current name.
    assert aggregated["OverallSentiment"] == {"REMOTE": 2.5}


def test_aggregated_sentiment_merges_both_spellings_of_a_channel(schema):
    """A meeting recorded across an upgrade holds CALLER and REMOTE segments of one channel."""

    def scored(channel, segment_id, start, score):
        return {
            "Channel": channel,
            "SegmentId": segment_id,
            "StartTime": start,
            "EndTime": start + 1.0,
            "Sentiment": "POSITIVE",
            "SentimentWeighted": score,
        }

    response = {
        "getTranscriptSegmentsWithSentiment": {
            "TranscriptSegmentsWithSentiment": [
                scored("CALLER", "s1", 0.0, 1.0),
                scored("REMOTE", "s2", 2.0, 3.0),
                scored("AGENT", "s3", 4.0, -1.0),
                scored("LOCAL", "s4", 6.0, -3.0),
                scored("AGENT_ASSISTANT", "s5", 8.0, 5.0),
            ]
        }
    }
    aggregated = run(
        cep.get_aggregated_sentiment(
            message={"CallId": "call-1"}, appsync_session=FakeSession(schema, response)
        )
    )
    assert aggregated["OverallSentiment"] == {"REMOTE": 2.0, "LOCAL": -2.0}
    assert set(aggregated["SentimentByPeriod"]["QUARTER"]) == {"REMOTE", "LOCAL"}


def test_a_transcript_hook_returning_an_older_channel_name_is_written_as_the_current_one(
    monkeypatch,
):
    """A hook written for an earlier version may hand back the segment with CALLER."""

    class Payload:
        def read(self):
            return json.dumps(
                {"Channel": "CALLER", "Transcript": "hi", "IsPartial": False}
            ).encode()

    class HookClient:
        def invoke(self, **_kwargs):
            return {"Payload": Payload()}

    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", HookClient(), raising=False)
    monkeypatch.setattr(cep, "TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN", "arn:hook", raising=False)
    result = cep.invoke_transcript_lambda_hook(
        {"Channel": "REMOTE", "Transcript": "hi", "IsPartial": False}
    )
    assert result["Channel"] == "REMOTE"


def test_a_transcript_hook_is_not_sent_the_platform_participant_id(monkeypatch):
    """The id stays on the segment the hook returns, and is never in its payload."""
    sent = []

    class Payload:
        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps({**json.loads(self.body), "Transcript": "redacted"}).encode()

    class HookClient:
        def invoke(self, **kwargs):
            sent.append(kwargs["Payload"])
            return {"Payload": Payload(kwargs["Payload"])}

    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", HookClient(), raising=False)
    monkeypatch.setattr(cep, "TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN", "arn:hook", raising=False)
    message = {
        "Channel": "REMOTE",
        "Transcript": "hi",
        "IsPartial": False,
        "PlatformParticipantId": "8:acs:0000-bo",
    }
    result = cep.invoke_transcript_lambda_hook(message)
    assert "8:acs:0000-bo" not in sent[0]
    assert result["Transcript"] == "redacted"
    assert result["PlatformParticipantId"] == "8:acs:0000-bo"


@pytest.mark.parametrize("shape", SCORES_NOTHING)
def test_an_empty_segment_list_aggregates_to_an_empty_aggregation(shape, schema):
    """A list with nothing to score is a valid answer, and writing it is right."""
    session = FakeSession(schema, SENTIMENT_RESPONSES[shape])
    aggregated = run(
        cep.get_aggregated_sentiment(message={"CallId": "call-1"}, appsync_session=session)
    )
    assert aggregated == {"OverallSentiment": {}, "SentimentByPeriod": {"QUARTER": {}}}


@pytest.mark.parametrize("shape", NO_SEGMENT_LIST)
def test_a_response_carrying_no_segment_list_aggregates_nothing_at_all(shape, schema):
    """Not an answer, so there is nothing to write -- and no failure either.

    An empty aggregation written with a fresh ``UpdatedAt`` passes
    ``updateCall.request.vtl``'s condition, so it would replace the stored one.
    Failing instead would fail the record that carried the transcript segment.
    """
    session = FakeSession(schema, SENTIMENT_RESPONSES[shape])
    assert (
        run(cep.get_aggregated_sentiment(message={"CallId": "call-1"}, appsync_session=session))
        is None
    )


@pytest.mark.parametrize("shape", NO_SEGMENT_LIST)
def test_no_aggregation_is_sent_when_no_segment_list_came_back(shape, schema):
    """The decision has to reach the writes, not just the aggregation."""
    session = FakeSession(schema, SENTIMENT_RESPONSES[shape])
    assert (
        run(
            cep.get_call_aggregation_tasks(
                message={"CallId": "call-1", "EndTime": 1.0}, appsync_session=session
            )
        )
        == []
    )


@pytest.mark.parametrize(
    "error",
    [
        # What gql actually does with a response carrying errors: it raises,
        # rather than handing back a dict with no data. The "errors and no data"
        # cases above cover the shape; this covers the delivery.
        TransportQueryError(
            "Unauthorized", errors=[{"errorType": "Unauthorized", "message": "nope"}]
        ),
        ConnectionResetError("connection reset by peer"),
        TimeoutError(),
    ],
    ids=["transport query error", "connection reset", "timeout"],
)
def test_a_sentiment_read_that_raises_aggregates_nothing_and_keeps_the_record(
    error, schema, monkeypatch
):
    """The transcript segment's own write is gathered after this read.

    Letting the exception out would fail the record and take the segment with it.
    The aggregation is recomputed on the next final segment, so it is the cheaper
    thing to lose; ``get_call_details`` reads the same meeting earlier in the
    record and would already have failed it if AppSync were unreachable.

    The retry wrapper is replaced rather than driven, so the exception reaches
    the branch under test without four attempts of real backoff.
    ``test_execute_query.py`` covers what the wrapper does on the way.
    """

    async def raising_execute(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(cep, "execute_gql_query_with_retries", raising_execute)
    session = FakeSession(schema, None)
    assert (
        run(cep.get_aggregated_sentiment(message={"CallId": "call-1"}, appsync_session=session))
        is None
    )
    assert (
        run(
            cep.get_call_aggregation_tasks(
                message={"CallId": "call-1", "EndTime": 1.0}, appsync_session=session
            )
        )
        == []
    )
    errors = [record for record in cep.LOGGER.records if record["level"] == "ERROR"]
    assert errors, "the read that failed has to leave a line behind"
    assert any("aggregating nothing" in record["message"] for record in errors), errors
    assert all("nope" not in record["message"] for record in errors), errors


@pytest.mark.parametrize("shape", ["populated", *SCORES_NOTHING])
def test_an_aggregation_is_sent_when_a_segment_list_came_back(shape, schema):
    """Including an empty one, which is a real answer about the meeting."""
    session = FakeSession(schema, SENTIMENT_RESPONSES[shape])
    tasks = run(
        cep.get_call_aggregation_tasks(
            message={"CallId": "call-1", "EndTime": 1.0}, appsync_session=session
        )
    )
    assert len(tasks) == 1
    for task in tasks:
        task.close()


# ── recognising a duplicate write ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("message", "resolver"),
    [
        # dDbPutCondition.response.vtl, shared by the segment and update writes.
        ("item put condition failure", "dDbPutCondition.response.vtl"),
        # createCall.response.vtl, which writes transactionally and has its own.
        ("Item already exists", "createCall.response.vtl"),
    ],
)
def test_a_rejected_write_is_recognised_from_the_exception_gql_raises(message, resolver):
    """Both messages the resolvers raise, read off the exception's attribute.

    ``createCall`` does not share the response template the others do, so
    matching only the shared message would leave a redelivered START event
    retrying and then failing.
    """
    error = TransportQueryError(message, errors=[{"message": message, "errorType": "DynamoDB"}])
    assert cep.is_put_condition_failure(error) is True, resolver


def test_both_resolver_messages_are_the_ones_the_api_raises():
    """Pins the constant to the API's writes (the Python ports in ``lma_api.ops``),
    which is where the strings come from."""
    # pylint: disable=import-outside-toplevel
    from lma_api.appsync import AppSyncError, Context
    from lma_api.ops import meeting_writes

    condition_failed = Context(error={"type": "DynamoDB:ConditionalCheckFailedException"})
    with pytest.raises(AppSyncError) as raised:
        meeting_writes.shared_with_published_response(condition_failed)
    assert raised.value.message == "item put condition failure"
    transaction_cancelled = Context(
        error={"type": "DynamoDB:TransactionCanceledException", "message": "cancelled"},
        result={"cancellationReasons": [{"type": "ConditionalCheckFailed"}]},
    )
    with pytest.raises(AppSyncError) as raised:
        meeting_writes.create_call_response(transaction_cancelled)
    assert raised.value.message == "Item already exists"
    for expected in ("item put condition failure", "Item already exists"):
        assert expected in cep.PUT_CONDITION_FAILURE_MESSAGES


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("connection reset"),
        None,
        {"errors": [{"errorType": "Unauthorized"}]},
    ],
)
def test_any_other_failure_is_not_taken_for_a_duplicate_write(error):
    """Anything unrecognised must stay a failure, so it is retried and reported."""
    assert cep.is_put_condition_failure(error) is False


@pytest.mark.parametrize("attempt_of_the_duplicate", [1, 4])
def test_the_real_predicate_in_the_real_retry_loop_accepts_a_duplicate(
    attempt_of_the_duplicate, schema
):
    """The whole path: ``is_put_condition_failure`` inside the retry wrapper.

    The two cases are the duplicate arriving first and the duplicate arriving on
    the final attempt, after the retry budget is spent -- that second one is
    reachable when a write times out after it had in fact stored its item.
    """
    attempts = {"count": 0}
    duplicate = TransportQueryError(
        "item put condition failure",
        errors=[{"message": "item put condition failure", "errorType": "DynamoDB"}],
    )
    transient = TransportQueryError(
        "service unavailable", errors=[{"errorType": "ServiceUnavailable"}]
    )

    class DuplicateOnAttemptSession:
        """Fails transiently until the attempt that answers with the duplicate."""

        def __init__(self, schema: Any) -> None:
            self.client = types.SimpleNamespace(schema=schema)

        async def execute(self, _query: Any) -> Any:
            attempts["count"] += 1
            raise duplicate if attempts["count"] >= attempt_of_the_duplicate else transient

    result = run(
        execute_gql_query_with_retries(
            cep.dsl_gql(
                cep.DSLMutation(
                    cep.DSLSchema(schema)
                    .Mutation.addTranscriptSegment.args(
                        input={
                            "CallId": "call-1",
                            "SegmentId": "segment-1",
                            "StartTime": 0.0,
                            "EndTime": 1.0,
                            "Transcript": "hello there",
                            "IsPartial": False,
                            "Status": "TRANSCRIBING",
                        }
                    )
                    .select(cep.DSLSchema(schema).TranscriptSegment.CallId)
                )
            ),
            client_session=DuplicateOnAttemptSession(schema),
            logger=cep.LOGGER,
            min_sleep_time=0,
            should_ignore_exception_fn=cep.is_put_condition_failure,
        )
    )
    assert attempts["count"] == attempt_of_the_duplicate
    assert result == {"ok": True}, "a stored item is the state the write wanted"


# ── the start-of-call hook runs once per meeting ─────────────────────────────


def process_start_event(schema: Any, create_call_response: Any, monkeypatch) -> List[Dict]:
    """Runs a START event and returns the start-of-call hook's invocations."""
    invocations: List[Dict] = []

    class RecordingLambdaClient:
        """Captures invoke calls instead of making them."""

        def invoke(self, **kwargs: Any) -> Dict:
            invocations.append(kwargs)
            return {"StatusCode": 202}

    monkeypatch.setattr(cep, "START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN", "arn:hook", raising=False)
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", RecordingLambdaClient(), raising=False)
    monkeypatch.setattr(cep, "SETTINGS", {}, raising=False)
    run(
        cep.execute_process_event_api_mutation(
            message={"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"},
            appsync_session=FakeSession(schema, create_call_response),
            agent_assist_args={},
            sentiment_analysis_args={},
        )
    )
    return invocations


def test_a_first_start_event_invokes_the_start_of_call_hook(schema, monkeypatch):
    """The ordinary path, so the case below is not passing for the wrong reason."""
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    assert len(process_start_event(schema, created, monkeypatch)) == 1


def test_a_redelivered_start_event_does_not_invoke_the_hook_again(schema, monkeypatch):
    """A deployment's own hook would read a second invocation as a second meeting.

    Redelivery is routine here: the event source mapping reports partial batch
    failures, so every record from a failing one onwards comes back.
    """
    already_created = TransportQueryError(
        "Item already exists",
        errors=[{"message": "Item already exists", "errorType": "DynamoDB"}],
    )
    assert process_start_event(schema, already_created, monkeypatch) == []
    info = [record["message"] for record in cep.LOGGER.records if record["level"] == "INFO"]
    assert any("already created" in message for message in info), info


def test_only_the_already_created_marker_counts_as_already_created():
    """Any other createCall result must leave the hook alone to run."""
    assert cep.was_already_created(cep.CALL_ALREADY_CREATED) is True
    assert cep.was_already_created({"ok": True}) is False
    assert cep.was_already_created({"createCall": {"CallId": "call-1"}}) is False
    assert cep.was_already_created(None) is False


# ── what the application metrics count ──────────────────────────────────────
#
# These drive the real dispatch rather than calling the emitter directly, since
# the thing that can be wrong is *when* a metric is counted, not how a record is
# written -- metrics_utils/test_emf.py covers the record. Two kinds of mistake
# are in range here and neither shows up anywhere else: counting a redelivered
# event as a second meeting, which the Kinesis event source makes routine; and
# counting a write that failed, which would make the meeting count disagree with
# the meetings that exist while looking healthier than the truth.


class QueuedSession:
    """An AppSync session that answers each ``execute`` from a queue.

    ``FakeSession`` answers everything with one response, which is enough for a
    single-mutation path. The transcript-segment and END paths issue several
    queries in a fixed order, and what is being asserted is the difference
    between an earlier one succeeding and a later one failing.
    """

    def __init__(self, schema: Any, responses: List[Any]) -> None:
        self.client = types.SimpleNamespace(schema=schema)
        self.responses = list(responses)
        self.queries: List[Any] = []

    async def execute(self, query: Any) -> Any:
        self.queries.append(query)
        # The last response repeats, so a path that fans out to an unknown
        # number of identical mutations does not need them all written out.
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


class RecordingEmitter:
    """Collects metric calls in place of writing records."""

    def __init__(self) -> None:
        self.counts: Dict[str, float] = {}
        self.measurements: Dict[str, List[float]] = {}

    @property
    def enabled(self) -> bool:
        return True

    def count(self, name: str, value: float = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + value

    def measure(self, name: str, value: float) -> None:
        self.measurements.setdefault(name, []).append(value)

    def flush(self) -> None:
        pass


@pytest.fixture
def emitted(monkeypatch) -> RecordingEmitter:
    recorder = RecordingEmitter()
    monkeypatch.setattr(cep, "METRICS", recorder, raising=True)
    return recorder


def process_event(session: Any, message: Dict[str, Any], monkeypatch) -> None:
    """Runs one event through the real dispatch with the hooks switched off.

    The retry backoff is made instant. The cases below that assert on a *failed*
    write go through `execute_gql_query_with_retries`, whose default backoff
    sleeps for real -- three attempts at a 0.75-second base cost about six
    seconds per test, and these tests are about which metric is counted rather
    than about how long a retry waits. The retries themselves still happen, so
    the path under test is unchanged.
    """

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant)
    monkeypatch.setattr(cep, "START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN", "", raising=False)
    monkeypatch.setattr(cep, "TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN", "", raising=False)
    monkeypatch.setattr(cep, "SPEAKER_NAME_RESOLVER_ARN", "", raising=False)
    monkeypatch.setattr(cep, "IS_TRANSCRIPT_SUMMARY_ENABLED", False, raising=False)
    monkeypatch.setattr(cep, "IS_SENTIMENT_ANALYSIS_ENABLED", False, raising=False)
    monkeypatch.setattr(cep, "IS_LAMBDA_AGENT_ASSIST_ENABLED", False, raising=False)
    monkeypatch.setattr(cep, "SETTINGS", {}, raising=False)
    run(
        cep.execute_process_event_api_mutation(
            message=message,
            appsync_session=session,
            agent_assist_args={},
            sentiment_analysis_args={},
        )
    )
    # As the handler does once the batch is processed.
    cep.queue_pending_live_runs()


@pytest.fixture(autouse=True)
def no_pending_live_runs():
    """No test sees the runs another queued and did not invoke."""
    cep.PENDING_LIVE_RUNS.clear()
    yield
    cep.PENDING_LIVE_RUNS.clear()


def test_a_first_start_event_counts_one_meeting_started(schema, emitted, monkeypatch):
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    process_event(
        FakeSession(schema, created),
        {"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"},
        monkeypatch,
    )
    assert emitted.counts.get(metric_names.MEETINGS_STARTED) == 1


def test_a_start_event_creates_the_meeting_with_the_agenda_it_carries(schema, emitted, monkeypatch):
    """A Virtual Participant started with an agenda sends it in START, so the
    meeting has it from creation rather than from a second write racing it.

    Nothing in the processor names the fields: createCall's input is the
    message itself, and gql keeps only the keys CreateCallInput declares, so
    the fields reach the resolver because the input type declares them."""
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    process_event(
        session,
        {
            "EventType": "START",
            "CallId": "call-1",
            "AgentId": "someone@example.com",
            "Agenda": "Budget\nHiring",
            "AgendaSource": "scheduled",
            "AgendaUpdatedBy": "someone@example.com",
            "AgendaUpdatedAt": "2026-10-31T10:00:00.000Z",
        },
        monkeypatch,
    )
    sent = print_ast(session.queries[0])
    assert 'Agenda: "Budget\\nHiring"' in sent
    assert 'AgendaSource: "scheduled"' in sent
    assert 'AgendaUpdatedBy: "someone@example.com"' in sent
    assert 'AgendaUpdatedAt: "2026-10-31T10:00:00.000Z"' in sent


def test_a_start_event_creates_the_meeting_with_the_preparation_it_carries(
    schema, emitted, monkeypatch
):
    """The labels, audience, meeting context and checklist a Virtual
    Participant was started with reach createCall the way the agenda does:
    through the fields CreateCallInput declares."""
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    at = "2026-11-19T10:00:00.000Z"
    process_event(
        session,
        {
            "EventType": "START",
            "CallId": "call-1",
            "AgentId": "someone@example.com",
            "Labels": [{"Key": "project", "Value": "website-relaunch"}],
            "Audience": "external",
            "MeetingMetadataUpdatedAt": at,
            "MeetingContext": "# Goals",
            "MeetingContextUpdatedBy": "someone@example.com",
            "MeetingContextUpdatedAt": at,
            "Checklist": [
                {
                    "ItemId": "q1",
                    "Text": "Who owns the budget?",
                    "Kind": "question",
                    "Priority": "must",
                    "Status": "open",
                    "Evidence": [],
                    "UpdatedBy": "someone@example.com",
                    "UpdatedAt": at,
                }
            ],
            "ChecklistUpdatedAt": at,
            "Participants": [{"name": "Ana Lima", "email": "ana@example.com"}],
            "ParticipantsUpdatedBy": "someone@example.com",
            "ParticipantsUpdatedAt": at,
        },
        monkeypatch,
    )
    sent = print_ast(session.queries[0])
    assert 'Participants: [{name: "Ana Lima", email: "ana@example.com"}]' in sent
    assert 'ParticipantsUpdatedBy: "someone@example.com"' in sent
    assert 'Labels: [{Key: "project", Value: "website-relaunch"}]' in sent
    assert 'Audience: "external"' in sent
    assert 'MeetingContext: "# Goals"' in sent
    assert 'MeetingContextUpdatedBy: "someone@example.com"' in sent
    assert 'ItemId: "q1"' in sent and 'Status: "open"' in sent and 'Priority: "must"' in sent
    assert f'ChecklistUpdatedAt: "{at}"' in sent
    assert f'MeetingMetadataUpdatedAt: "{at}"' in sent


def test_a_start_event_without_an_agenda_creates_the_meeting_without_one(
    schema, emitted, monkeypatch
):
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    process_event(
        session,
        {"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"},
        monkeypatch,
    )
    assert "Agenda" not in print_ast(session.queries[0])


def test_a_start_event_creates_the_meeting_with_its_capture_context(schema, emitted, monkeypatch):
    """The capture context reaches createCall the way the agenda does: the input
    type declares the fields, so gql keeps them from the message."""
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    process_event(
        session,
        {
            "EventType": "START",
            "CallId": "call-1",
            "AgentId": "someone@example.com",
            "CaptureSource": "STREAM_AUDIO",
            "TranscriptionEngine": "TRANSCRIBE",
            "TranscriptionLanguage": "en-US",
            "SpeakerSeparation": "REMOTE",
        },
        monkeypatch,
    )
    sent = print_ast(session.queries[0])
    assert 'CaptureSource: "STREAM_AUDIO"' in sent
    assert 'TranscriptionEngine: "TRANSCRIBE"' in sent
    assert 'TranscriptionLanguage: "en-US"' in sent
    assert 'SpeakerSeparation: "REMOTE"' in sent


def test_an_update_capture_context_event_sets_only_the_fields_it_carries(
    schema, emitted, monkeypatch
):
    updated = {"updateCaptureContext": {"CallId": "call-1", "TranscriptionEngine": "TRANSCRIBE"}}
    session = FakeSession(schema, updated)
    process_event(
        session,
        {
            "EventType": "UPDATE_CAPTURE_CONTEXT",
            "CallId": "call-1",
            "TranscriptionEngine": "TRANSCRIBE",
            "TranscriptionLanguage": "en-US",
            "AccessToken": "not-sent",
        },
        monkeypatch,
    )
    assert len(session.queries) == 1
    sent = print_ast(session.queries[0])
    assert "updateCaptureContext" in sent
    assert 'TranscriptionEngine: "TRANSCRIBE"' in sent
    assert 'TranscriptionLanguage: "en-US"' in sent
    # As an argument; the selection names the field with no colon.
    assert "SpeakerSeparation:" not in sent
    assert "ExpiresAfter" not in sent
    assert "not-sent" not in sent


def test_an_update_capture_context_event_with_nothing_to_set_fails(schema, emitted, monkeypatch):
    session = FakeSession(schema, {})
    with pytest.raises(TypeError):
        process_event(
            session,
            {"EventType": "UPDATE_CAPTURE_CONTEXT", "CallId": "call-1", "TranscriptionEngine": ""},
            monkeypatch,
        )
    assert session.queries == []


def _sent_transcription_pause(sent: str) -> Dict[str, Any]:
    """The TranscriptionPause value an updateTranscriptionPause query carries."""
    match = re.search(r'TranscriptionPause: "((?:[^"\\]|\\.)*)"', sent)
    assert match, sent
    return json.loads(json.loads(f'"{match.group(1)}"'))


def test_a_transcription_pause_event_records_when_and_by_whom(schema, emitted, monkeypatch):
    updated = {"updateTranscriptionPause": {"CallId": "call-1"}}
    session = FakeSession(schema, updated)
    process_event(
        session,
        {
            "EventType": "UPDATE_TRANSCRIPTION_PAUSE",
            "CallId": "call-1",
            "Paused": True,
            "ChangedAt": "2026-11-12T10:15:00.000Z",
            "PausedBy": "  Alice Example ",
            "AccessToken": "not-sent",
        },
        monkeypatch,
    )
    assert len(session.queries) == 1
    sent = print_ast(session.queries[0])
    assert "updateTranscriptionPause" in sent
    assert _sent_transcription_pause(sent) == {
        "Paused": True,
        "At": "2026-11-12T10:15:00.000Z",
        "By": "Alice Example",
    }
    # Selected, so onUpdateCall delivers it to the meeting page.
    assert re.search(r"^\s*TranscriptionPause\s*$", sent, re.M)
    assert "not-sent" not in sent
    assert "ExpiresAfter" not in sent


def test_a_transcription_resume_event_replaces_the_pause_whole(schema, emitted, monkeypatch):
    """A resume carries no sender, even if the event names one, so the stored
    value never keeps the name of whoever paused."""
    session = FakeSession(schema, {"updateTranscriptionPause": {"CallId": "call-1"}})
    process_event(
        session,
        {
            "EventType": "UPDATE_TRANSCRIPTION_PAUSE",
            "CallId": "call-1",
            "Paused": False,
            "ChangedAt": "2026-11-12T10:20:00.000Z",
            "PausedBy": "Alice Example",
        },
        monkeypatch,
    )
    assert _sent_transcription_pause(print_ast(session.queries[0])) == {
        "Paused": False,
        "At": "2026-11-12T10:20:00.000Z",
    }


def test_a_transcription_pause_event_without_a_time_is_stamped_now(schema, emitted, monkeypatch):
    session = FakeSession(schema, {"updateTranscriptionPause": {"CallId": "call-1"}})
    process_event(
        session,
        {"EventType": "UPDATE_TRANSCRIPTION_PAUSE", "CallId": "call-1", "Paused": True},
        monkeypatch,
    )
    state = _sent_transcription_pause(print_ast(session.queries[0]))
    assert state["Paused"] is True
    assert "By" not in state
    assert re.match(r"\d{4}-\d{2}-\d{2}T", state["At"])


def test_a_transcription_pause_event_without_the_flag_fails(schema, emitted, monkeypatch):
    session = FakeSession(schema, {})
    with pytest.raises(TypeError):
        process_event(
            session,
            {"EventType": "UPDATE_TRANSCRIPTION_PAUSE", "CallId": "call-1", "Paused": "yes"},
            monkeypatch,
        )
    assert session.queries == []


def test_a_redelivered_start_event_counts_no_meeting_started(schema, emitted, monkeypatch):
    """Otherwise the meeting count measures stream redelivery, not meetings.

    The same condition the start-of-call hook uses, deliberately: if the two
    ever disagree, one of them is wrong about whether a meeting began.
    """
    already_created = TransportQueryError(
        "Item already exists",
        errors=[{"message": "Item already exists", "errorType": "DynamoDB"}],
    )
    process_event(
        FakeSession(schema, already_created),
        {"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"},
        monkeypatch,
    )
    assert metric_names.MEETINGS_STARTED not in emitted.counts


def test_a_failed_create_counts_no_meeting_started(schema, emitted, monkeypatch):
    """A meeting that could not be created has not started.

    `was_already_created` is false for an ordinary failure as well as for a
    first delivery, so on its own it would not tell these two apart. What does
    is that a failure the resolver did not reject as a duplicate propagates out
    of the dispatch instead of being returned, so the count is never reached and
    the record is redelivered. This asserts that, rather than leaving it to be
    reasoned about: if `execute_create_call_mutation` ever starts returning its
    exceptions, the meeting count silently begins including meetings that do not
    exist.
    """
    rejected = TransportQueryError(
        "service unavailable",
        errors=[{"message": "service unavailable", "errorType": "ServiceUnavailable"}],
    )
    with pytest.raises(Exception):  # noqa: B017 - the transport's own type
        process_event(
            FakeSession(schema, rejected),
            {"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"},
            monkeypatch,
        )
    assert metric_names.MEETINGS_STARTED not in emitted.counts


def test_an_end_event_counts_one_meeting_ended(schema, emitted, monkeypatch):
    # getCall first -- a meeting still open -- then the status write.
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED"}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert emitted.counts.get(metric_names.MEETINGS_ENDED) == 1


def test_a_redelivered_end_event_counts_no_meeting_ended(schema, emitted, monkeypatch):
    """A meeting already ENDED is not ending again."""
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "ENDED"}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert metric_names.MEETINGS_ENDED not in emitted.counts


def test_a_failed_status_write_counts_no_meeting_ended(schema, emitted, monkeypatch):
    """The record is redelivered, so the meeting has not ended yet.

    Counting it here would both overstate the ending and count it twice: once
    now, and again when the redelivery succeeds.

    Unlike the transcript-segment mutations, the status write is awaited
    directly rather than gathered, so its failure propagates out of the
    dispatch. The raise is asserted here too, because it is the reason this
    metric needs no alarm of its own -- but not because it reaches
    AWS/Lambda Errors, which it does not: the batch processor attributes the
    exception to the record's sequence number and the invocation returns a
    partial-batch response normally. What makes the failure visible is that the
    record is redelivered, and a record that cannot succeed eventually reaches
    the event source's on-failure destination, which the
    discarded-records-queue-depth alarm watches. A gathered segment failure gets
    none of that, which is what the two metrics are for.
    """
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED"}},
            TransportQueryError("boom", errors=[{"message": "boom"}]),
        ],
    )
    with pytest.raises(Exception):  # noqa: B017 - the transport's own type
        process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert metric_names.MEETINGS_ENDED not in emitted.counts


# The responses a transcript-segment event draws, in the order it draws them:
# the meeting record for the segment being written, then the scored segments the
# meeting aggregation is computed from. The last response in a QueuedSession
# repeats, so it answers both the segment write and the aggregation write.
def segment_path_responses(write_response: Any) -> List[Any]:
    return [
        {"getCall": {"CallId": "call-1", "Status": "STARTED"}},
        SENTIMENT_RESPONSES["populated"],
        write_response,
    ]


SEGMENT_EVENT = {
    "EventType": "ADD_TRANSCRIPT_SEGMENT",
    "CallId": "call-1",
    "Transcript": "hello there",
    "IsPartial": False,
    # The schema declares both Float!, and normalisation passes through whatever
    # the producer sent, so omitting them fails query building rather than the
    # write. A non-zero EndTime also gives the meeting aggregation a duration to
    # write, which is what puts a non-segment task in the gather below.
    "StartTime": 0.0,
    "EndTime": 1.5,
}


@pytest.fixture
def gathered(monkeypatch) -> Dict[str, Any]:
    """Records how many tasks the segment path hands to `asyncio.gather`.

    The segment counts are taken from a *slice* of the gathered results, because
    the gather also carries sentiment and meeting-aggregation tasks
    whose failures are not lost transcript lines. A fixture whose gather holds
    only segment tasks cannot tell that slice from the whole list, so the tests
    below assert the gather holds more than the slice does before believing
    their own counts.

    Every call is recorded, and `total` is the largest. The dispatch gathers
    once today, so the distinction does not bite -- but `asyncio.gather` is
    replaced process-wide for the test (`cep.asyncio` *is* the module), so a
    nested gather added anywhere under this call would otherwise leave the
    guard reading whichever happened to run last.
    """
    seen: Dict[str, Any] = {"calls": []}
    real_gather = asyncio.gather

    async def counting_gather(*awaitables, **kwargs):
        seen["calls"].append(len(awaitables))
        seen["total"] = max(seen["calls"])
        return await real_gather(*awaitables, **kwargs)

    monkeypatch.setattr(cep.asyncio, "gather", counting_gather)
    return seen


def test_written_segments_are_counted_and_no_failure_is(schema, emitted, gathered, monkeypatch):
    """The ordinary path, so the failure case below is not passing vacuously.

    Also pins that only the segment writes are counted. The meeting aggregation
    is gathered alongside them and succeeds here too, so a count that read the
    whole gather would report two segments written where one was.
    """
    session = QueuedSession(
        schema,
        segment_path_responses({"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "s1"}}),
    )
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)

    assert gathered["total"] > 1, (
        "this fixture put only segment tasks in the gather, so it cannot tell a count of "
        "the segment slice from a count of everything"
    )
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 1
    assert metric_names.TRANSCRIPT_SEGMENT_WRITE_FAILED not in emitted.counts


def test_a_failed_segment_write_is_counted_as_a_failure(schema, emitted, gathered, monkeypatch):
    """The reason this metric exists.

    The segment mutations are gathered with ``return_exceptions=True``, so this
    failure is collected into the invocation's result and never raised: the
    batch processor does not attribute the record, nothing redelivers it on its
    own account, and AWS/Lambda Errors stays flat. Another record in the same
    batch raising would redeliver this one with the rest of the tail, but
    nothing makes that happen for this failure's sake. So this count is the only
    notice that a transcript line was lost.
    """
    session = QueuedSession(
        schema,
        segment_path_responses(
            TransportQueryError("write rejected", errors=[{"message": "write rejected"}])
        ),
    )
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)

    assert gathered["total"] > 1, "see test_written_segments_are_counted_and_no_failure_is"
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENT_WRITE_FAILED) == 1
    assert metric_names.TRANSCRIPT_SEGMENTS_WRITTEN not in emitted.counts


# ── the automatic agenda pass ───────────────────────────────────────────────


class RecordingLambda:
    def __init__(self) -> None:
        self.invocations: List[Dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> Dict[str, Any]:
        self.invocations.append(kwargs)
        return {}


@pytest.fixture
def agenda_hook(monkeypatch) -> RecordingLambda:
    hook = RecordingLambda()
    monkeypatch.setattr(
        cep, "AGENDA_DERIVER_ARN", "arn:aws:lambda:us-east-1:123456789012:function:d"
    )
    monkeypatch.setattr(cep, "AGENDA_DERIVATION_AFTER_SECONDS", 300.0)
    monkeypatch.setattr(cep, "AGENDA_PASS_QUEUED", set())
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    return hook


def _segment(end_time: float, partial: bool = False) -> Dict[str, Any]:
    return {**SEGMENT_EVENT, "StartTime": end_time - 1, "EndTime": end_time, "IsPartial": partial}


def _respond(schema: Any) -> QueuedSession:
    return QueuedSession(
        schema,
        segment_path_responses({"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "s1"}}),
    )


def test_the_agenda_pass_is_queued_once_the_meeting_passes_five_minutes(
    schema, emitted, agenda_hook, monkeypatch
):
    process_event(_respond(schema), _segment(120.0), monkeypatch)
    assert agenda_hook.invocations == []
    process_event(_respond(schema), _segment(301.0), monkeypatch)
    process_event(_respond(schema), _segment(320.0), monkeypatch)
    (invocation,) = agenda_hook.invocations
    assert invocation["InvocationType"] == "Event"
    assert json.loads(invocation["Payload"]) == {"CallId": "call-1", "Trigger": "auto"}


def test_a_partial_segment_does_not_queue_the_agenda_pass(
    schema, emitted, agenda_hook, monkeypatch
):
    process_event(_respond(schema), _segment(400.0, partial=True), monkeypatch)
    assert agenda_hook.invocations == []


def test_a_failure_to_queue_the_agenda_pass_does_not_fail_the_segment(
    schema, emitted, agenda_hook, monkeypatch
):
    def refuse(**_kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("throttled")

    monkeypatch.setattr(agenda_hook, "invoke", refuse)
    process_event(_respond(schema), _segment(301.0), monkeypatch)
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 1


# ── the transcript deletion is told when a meeting ends and is summarized ────

DELETION_ARN = "arn:aws:lambda:us-east-1:123456789012:function:stack-TranscriptDeletion"


@pytest.fixture
def deletion_function(monkeypatch) -> RecordingLambda:
    hook = RecordingLambda()
    monkeypatch.setattr(cep, "TRANSCRIPT_DELETION_FUNCTION_ARN", DELETION_ARN)
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    monkeypatch.setattr(cep, "POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN", "", raising=False)
    return hook


def _deletion_payloads(hook: RecordingLambda) -> List[Dict[str, Any]]:
    return [
        json.loads(invocation["Payload"])
        for invocation in hook.invocations
        if invocation["FunctionName"] == DELETION_ARN
    ]


def test_the_first_end_tells_the_transcript_deletion_the_meeting_ended(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED"}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert _deletion_payloads(deletion_function) == [
        {"CallId": "call-1", "Trigger": "meeting-ended"}
    ]


def test_a_redelivered_end_does_not_tell_the_transcript_deletion_again(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "ENDED"}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert _deletion_payloads(deletion_function) == []


def test_a_stored_summary_tells_the_transcript_deletion(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": "{}"},
        monkeypatch,
    )
    assert _deletion_payloads(deletion_function) == [
        {"CallId": "call-1", "Trigger": "summary-written"}
    ]


def test_a_profiles_summary_is_stored_with_its_action_items_and_profile(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {
            "EventType": "ADD_SUMMARY",
            "CallId": "call-1",
            "CallSummaryText": '{"SUMMARY": "ok"}',
            "SummaryProfileUsed": "discovery-session",
            "ActionItemsStatus": "generated",
            "ActionItems": [{"Text": "Send the plan", "Owner": "Priya", "StartTime": 3.5}],
        },
        monkeypatch,
    )
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    assert print_ast(sent["ActionItems"]) == (
        '[{Text: "Send the plan", Owner: "Priya", StartTime: 3.5}]'
    )
    state = json.loads(sent["CallSummaryState"])
    assert state["profile"] == "discovery-session"
    assert state["actionItems"] == "generated"
    assert "SummaryProfileUsed" not in sent


def test_a_default_summary_records_no_profile(schema, emitted, deletion_function, monkeypatch):
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": '{"SUMMARY": "ok"}'},
        monkeypatch,
    )
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    state = json.loads(sent["CallSummaryState"])
    assert set(state) == {"source", "status", "trigger", "updatedAt"}
    assert "ActionItems" not in sent


def test_a_summary_without_action_items_clears_the_ones_an_earlier_summary_left(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {
            "EventType": "ADD_SUMMARY",
            "CallId": "call-1",
            "CallSummaryText": '{"SUMMARY": "ok"}',
            "ActionItems": [],
        },
        monkeypatch,
    )
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    assert print_ast(sent["ActionItems"]) == "[]"


def _query_fields(session: Any) -> List[str]:
    """The top-level field of each query (not mutation) the session was sent."""
    return [
        query.definitions[0].selection_set.selections[0].name.value
        for query in session.queries
        if query.definitions[0].operation.value == "query"
    ]


def test_a_summary_without_a_list_clears_the_items_the_meeting_holds(
    schema, emitted, deletion_function, monkeypatch
):
    """A summary function that answers no list, a custom one under the LAMBDA option
    say, does not leave an earlier summary's items under its text."""
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "ActionItems": [{"Text": "Send the plan"}]}},
            {"addCallSummaryText": {"CallId": "call-1"}},
        ],
    )
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": '{"SUMMARY": "ok"}'},
        monkeypatch,
    )
    assert _query_fields(session) == ["getCall"]
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    assert print_ast(sent["ActionItems"]) == "[]"


@pytest.mark.parametrize(
    "meeting",
    [
        {"getCall": {"CallId": "call-1", "ActionItems": None}},
        {"getCall": {"CallId": "call-1", "ActionItems": []}},
        {"getCall": None},
        RuntimeError("AppSync unavailable"),
    ],
    ids=["no items", "an empty list", "no meeting", "a failed read"],
)
def test_a_summary_without_a_list_writes_none_to_a_meeting_without_items(
    schema, emitted, deletion_function, monkeypatch, meeting
):
    session = QueuedSession(schema, [meeting, {"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": '{"SUMMARY": "ok"}'},
        monkeypatch,
    )
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    assert "ActionItems" not in sent
    assert sent["CallSummaryText"] == '{"SUMMARY": "ok"}'


def test_a_summary_with_its_own_list_does_not_read_the_meeting(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {
            "EventType": "ADD_SUMMARY",
            "CallId": "call-1",
            "CallSummaryText": '{"SUMMARY": "ok"}',
            "ActionItems": [{"Text": "x"}],
        },
        monkeypatch,
    )
    assert _query_fields(session) == []


def test_a_failed_summary_does_not_read_or_clear_the_meetings_items(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "ActionItems": [{"Text": "Send the plan"}]}},
            {"addCallSummaryText": {"CallId": "call-1"}},
        ],
    )
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": "An error occurred."},
        monkeypatch,
    )
    assert _query_fields(session) == []
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    assert "ActionItems" not in sent


def test_action_items_are_not_stored_without_their_summary(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {
            "EventType": "ADD_SUMMARY",
            "CallId": "call-1",
            "CallSummaryText": "An error occurred.",
            "ActionItems": [{"Text": "x"}],
        },
        monkeypatch,
    )
    (sent,) = mutation_inputs(session, "addCallSummaryText")
    assert "ActionItems" not in sent
    assert "profile" not in json.loads(sent["CallSummaryState"])


def test_a_summary_is_stored_even_if_the_transcript_deletion_cannot_be_told(
    schema, emitted, monkeypatch
):
    def unavailable(**_kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("Lambda unavailable")

    monkeypatch.setattr(cep, "TRANSCRIPT_DELETION_FUNCTION_ARN", DELETION_ARN)
    monkeypatch.setattr(cep, "POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN", "", raising=False)
    monkeypatch.setattr(
        cep,
        "LAMBDA_HOOK_CLIENT",
        type("C", (), {"invoke": staticmethod(unavailable)})(),
        raising=False,
    )
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": "{}"},
        monkeypatch,
    )
    logged = [record["message"] for record in cep.LOGGER.records]
    assert any("could not tell the transcript deletion function" in m for m in logged), logged


@pytest.mark.parametrize("text", ["An error occurred.", "No summary available", "  "])
def test_a_failed_summary_does_not_bring_the_transcript_deletion_forward(
    schema, emitted, deletion_function, monkeypatch, text
):
    """The transcript waits for the end-of-meeting fallback, so the summary can be regenerated."""
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    process_event(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": text},
        monkeypatch,
    )
    assert _deletion_payloads(deletion_function) == []


# ── a summary the resolver will not store is dropped, not failed ─────────────

POST_CALL_HOOK_ARN = "arn:post-call-summary-hook"


def _condition_failure() -> TransportQueryError:
    """What gql raises when dDbPutCondition.response.vtl rejects the write."""
    return TransportQueryError(
        "item put condition failure",
        errors=[{"message": "item put condition failure", "path": ["addCallSummaryText"]}],
    )


def _summary_event() -> Dict[str, Any]:
    return {
        "EventType": "ADD_SUMMARY",
        "CallId": "call-1",
        "CallSummaryText": json.dumps({"SUMMARY": "Sarah Lee walked through the plan."}),
    }


def _store_rejected_summary(schema, monkeypatch, meeting: Any) -> tuple:
    """An ADD_SUMMARY whose write is rejected; getCall then answers with ``meeting``.

    The first getCall is the read of the meeting's action items before the write
    (a summary without a list), which finds none.

    Returns the session and the hook client, with the transcript deletion and the
    post-call summary hook both configured, so a test can assert neither ran.
    """
    session = QueuedSession(
        schema,
        [{"getCall": {"CallId": "call-1"}}, _condition_failure(), {"getCall": meeting}],
    )
    hook = run_with(
        session,
        _summary_event(),
        monkeypatch,
        TRANSCRIPT_DELETION_FUNCTION_ARN=DELETION_ARN,
        POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN=POST_CALL_HOOK_ARN,
    )
    return session, hook


def test_a_summary_for_a_meeting_no_longer_stored_does_not_fail_the_record(
    schema, emitted, monkeypatch
):
    """The meeting was deleted before its summary arrived.

    process_event raising is what fails the Kinesis record (the batch processor
    attributes the exception to the record's sequence number), so returning is
    the assertion that the batch is not failed.
    """
    session, hook = _store_rejected_summary(schema, monkeypatch, meeting=None)

    assert len(mutation_inputs(session, "addCallSummaryText")) == 1, "a rejection is not retried"
    assert hook.invocations == [], "nothing was stored, so nobody is told it was"
    assert any("the meeting is not stored" in m for m in cep.LOGGER.at_level("INFO")), (
        cep.LOGGER.records
    )
    assert not cep.LOGGER.at_level("ERROR")


def test_a_summary_rejected_for_a_stored_meeting_is_dropped_with_a_warning(
    schema, emitted, monkeypatch
):
    """The other half of the condition: the row's UpdatedAt is not older than the write."""
    session, hook = _store_rejected_summary(
        schema, monkeypatch, meeting={"CallId": "call-1", "Status": "ENDED"}
    )

    assert len(mutation_inputs(session, "addCallSummaryText")) == 1
    assert hook.invocations == []
    assert any(
        "updated at or after the summary's write time" in m for m in cep.LOGGER.at_level("WARNING")
    ), cep.LOGGER.records


def test_any_other_failure_to_store_a_summary_still_fails_the_record(schema, emitted, monkeypatch):
    """Only the resolver's condition is dropped; anything else is retried and raised."""
    unavailable = TransportQueryError(
        "service unavailable", errors=[{"errorType": "ServiceUnavailable"}]
    )
    session = QueuedSession(schema, [unavailable])
    with pytest.raises(TransportQueryError):
        run_with(
            session,
            _summary_event(),
            monkeypatch,
            TRANSCRIPT_DELETION_FUNCTION_ARN=DELETION_ARN,
            POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN="",
        )
    assert len(mutation_inputs(session, "addCallSummaryText")) == 4, "retried, then raised"


def test_only_the_not_stored_marker_counts_as_a_summary_not_stored():
    assert cep.was_summary_not_stored(cep.SUMMARY_NOT_STORED) is True
    for other in ({"ok": True}, cep.CALL_ALREADY_CREATED, {"addCallSummaryText": {}}, None):
        assert cep.was_summary_not_stored(other) is False, other


# ── events for a meeting that is not stored ─────────────────────────────────
#
# A meeting can be deleted while its last events are still on the stream. Those
# events can never be applied, and a record that raises holds its shard for the
# other meetings on it, so a failure is dropped once a read confirms the meeting
# record is gone -- but only for a meeting this batch does not create, whose
# record may simply not be written yet.


def _rejected(mutation: str) -> TransportQueryError:
    """What gql raises when updateCall.request.vtl's condition rejects ``mutation``."""
    return TransportQueryError(
        "item put condition failure",
        errors=[{"message": "item put condition failure", "path": [mutation]}],
    )


def apply_in_batch(
    session: Any,
    message: Dict[str, Any],
    monkeypatch,
    started: Any = frozenset(),
    **switches: Any,
) -> RecordingLambda:
    """``run_with``, as the handler calls it: with the meetings the batch starts."""
    real_run = cep.execute_process_event_api_mutation

    async def in_batch(**kwargs: Any) -> Any:
        return await real_run(**kwargs, calls_started_in_batch=started)

    monkeypatch.setattr(cep, "execute_process_event_api_mutation", in_batch)
    return run_with(session, message, monkeypatch, **switches)


def _not_stored_lines() -> List[str]:
    return [m for m in cep.LOGGER.at_level("INFO") if "for a meeting that is not stored" in m]


def test_the_end_of_a_meeting_that_is_not_stored_is_dropped_without_retrying(
    schema, emitted, monkeypatch
):
    """The status write is tried once, the meeting read again, and the record kept from failing."""
    session = QueuedSession(
        schema, [{"getCall": None}, _rejected("updateCallStatus"), {"getCall": None}]
    )

    apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)

    assert len(mutation_inputs(session, "updateCallStatus")) == 1
    assert metric_names.MEETINGS_ENDED not in emitted.counts
    assert len(_not_stored_lines()) == 1, cep.LOGGER.records


def test_the_end_of_a_meeting_the_batch_starts_keeps_its_retries_and_fails(
    schema, emitted, monkeypatch
):
    """Its START runs alongside it, so the record may not be written yet."""
    session = QueuedSession(schema, [{"getCall": None}, _rejected("updateCallStatus")])

    with pytest.raises(TransportQueryError):
        apply_in_batch(
            session, {"EventType": "END", "CallId": "call-1"}, monkeypatch, started={"call-1"}
        )

    assert len(mutation_inputs(session, "updateCallStatus")) == 4, "retried, then raised"
    assert not _not_stored_lines()


def test_without_the_batch_context_a_rejected_status_write_fails_as_before(
    schema, emitted, monkeypatch
):
    session = QueuedSession(schema, [{"getCall": None}, _rejected("updateCallStatus")])

    with pytest.raises(TransportQueryError):
        apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch, started=None)

    assert len(mutation_inputs(session, "updateCallStatus")) == 4


def test_a_status_write_rejected_for_a_stored_meeting_is_retried_and_succeeds(
    schema, emitted, monkeypatch
):
    """The other half of the condition: the row's UpdatedAt is not older than the write.

    A segment's aggregation, written with its writer's clock, can leave it so for
    a moment. The meeting reads as stored, so the write alone is run again with
    its retries, and the END closes the meeting as it did before.
    """
    stored = {"getCall": {"CallId": "call-1", "Status": "STARTED"}}
    session = QueuedSession(
        schema,
        [
            stored,
            _rejected("updateCallStatus"),
            stored,
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )

    apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)

    assert len(mutation_inputs(session, "updateCallStatus")) == 2
    assert emitted.counts.get(metric_names.MEETINGS_ENDED) == 1
    assert not _not_stored_lines()


def test_a_status_write_still_rejected_for_a_stored_meeting_fails_the_record(
    schema, emitted, monkeypatch
):
    """Retried as before, and reported when the retries run out; never dropped."""
    stored = {"getCall": {"CallId": "call-1", "Status": "STARTED"}}
    session = QueuedSession(
        schema, [stored, _rejected("updateCallStatus"), stored, _rejected("updateCallStatus")]
    )

    with pytest.raises(TransportQueryError):
        apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)

    assert len(mutation_inputs(session, "updateCallStatus")) == 1 + 4
    assert metric_names.MEETINGS_ENDED not in emitted.counts
    assert not _not_stored_lines()


def test_a_rejected_write_is_retried_when_the_meeting_cannot_be_read(schema, emitted, monkeypatch):
    """An unreadable meeting is not taken for a missing one: the write keeps its retries."""
    unavailable = TransportQueryError(
        "service unavailable", errors=[{"errorType": "ServiceUnavailable"}]
    )
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED"}},
            _rejected("updateCallStatus"),
            unavailable,
            unavailable,
            unavailable,
            unavailable,
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )

    apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)

    assert len(mutation_inputs(session, "updateCallStatus")) == 2
    assert emitted.counts.get(metric_names.MEETINGS_ENDED) == 1


def test_a_rejected_write_is_retried_for_a_meeting_without_a_status(schema, emitted, monkeypatch):
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED"}},
            _rejected("updateCallStatus"),
            {"getCall": {"CallId": "call-1"}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )

    apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)

    assert len(mutation_inputs(session, "updateCallStatus")) == 2


def test_a_meeting_whose_absence_cannot_be_confirmed_is_not_dropped(schema, emitted, monkeypatch):
    unavailable = TransportQueryError(
        "service unavailable", errors=[{"errorType": "ServiceUnavailable"}]
    )
    # The read after the rejection finds no meeting; the confirmation read fails.
    session = QueuedSession(
        schema, [{"getCall": None}, _rejected("updateCallStatus"), {"getCall": None}, unavailable]
    )

    with pytest.raises(cep.MeetingNotUpdatedError):
        apply_in_batch(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)

    assert not _not_stored_lines()


def test_the_absence_of_a_meeting_is_read_after_the_consistency_delay(schema, monkeypatch):
    """getCall is an eventually consistent read; a just-created meeting must not read as gone."""
    slept: List[float] = []

    async def record_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)
    session = FakeSession(schema, {"getCall": None})

    assert run(cep.is_meeting_not_stored("call-1", session)) is True
    assert slept == [cep.NOT_STORED_CONFIRMATION_DELAY_SECONDS]
    assert cep.NOT_STORED_CONFIRMATION_DELAY_SECONDS >= 1.0


@pytest.mark.parametrize("answer", [{"getCall": {"CallId": "call-1"}}, {}, None, {"errors": []}])
def test_only_a_null_meeting_reads_as_not_stored(schema, answer, monkeypatch):
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant)
    assert run(cep.is_meeting_not_stored("call-1", FakeSession(schema, answer))) is False


@pytest.mark.parametrize(
    "event_type, link_field, mutation",
    [
        ("ADD_S3_RECORDING_URL", "RecordingUrl", "updateRecordingUrl"),
        ("ADD_S3_VIDEO_RECORDING_URL", "VideoRecordingUrl", "updateVideoRecordingUrl"),
    ],
)
def test_a_recording_link_for_a_meeting_that_is_not_stored_is_dropped(
    schema, emitted, event_type, link_field, mutation, monkeypatch
):
    """Tried once, and the transcript deletion is not told a recording was added."""
    session = QueuedSession(schema, [{"getCall": None}, _rejected(mutation), {"getCall": None}])
    message = {
        "EventType": event_type,
        "CallId": "call-1",
        link_field: "https://bucket.s3.amazonaws.com/recording",
    }

    hook = apply_in_batch(
        session, message, monkeypatch, TRANSCRIPT_DELETION_FUNCTION_ARN=DELETION_ARN
    )

    assert len(mutation_inputs(session, mutation)) == 1
    assert hook.invocations == []
    assert len(_not_stored_lines()) == 1, cep.LOGGER.records


def test_a_segment_for_a_meeting_that_is_not_stored_is_dropped(schema, emitted, monkeypatch):
    session = QueuedSession(schema, [{"getCall": None}])

    apply_in_batch(session, dict(SEGMENT_EVENT), monkeypatch)

    assert mutation_inputs(session, "addTranscriptSegment") == []
    assert len(_not_stored_lines()) == 1, cep.LOGGER.records


@pytest.mark.parametrize(
    "message, started, expected",
    [
        ({"EventType": "END", "CallId": "call-1"}, frozenset(), True),
        ({"eventType": "END", "callId": "call-1"}, frozenset(), True),
        ({"EventType": "END", "CallId": "call-1"}, frozenset({"call-1"}), False),
        ({"EventType": "END", "CallId": "call-1"}, None, False),
        ({"EventType": "START", "CallId": "call-1"}, frozenset(), False),
        ({"EventType": "STARTED", "CallId": "call-1"}, frozenset(), False),
        ({"Metadata": json.dumps({"eventType": "START", "callId": "c"})}, frozenset(), False),
        ({"EventType": "END"}, frozenset(), False),
        ({"EventType": "END", "CallId": "c", "Metadata": "not json"}, frozenset(), False),
    ],
)
def test_only_an_event_for_a_meeting_the_batch_does_not_start_may_be_dropped(
    message, started, expected
):
    """A START, a meeting the batch creates, and an unreadable event are always reported."""
    assert cep.may_drop_for_a_meeting_not_stored(message, started) is expected


# ── the meeting's duration ───────────────────────────────────────────────────


def test_the_duration_is_the_latest_final_speech_segment_end_not_this_segments(schema):
    """A batch carrying an early segment must not shorten the stored duration.

    Final segments arrive out of order across batches; the duration written is
    the latest end of every final speech segment read back, so a late batch with
    an early segment still writes the meeting's full length so far.
    """
    response = {
        "getTranscriptSegmentsWithSentiment": {
            "TranscriptSegmentsWithSentiment": [
                {"Channel": "REMOTE", "SegmentId": "a", "StartTime": 0.0, "EndTime": 30.0},
                {"Channel": "LOCAL", "SegmentId": "b", "StartTime": 1000.0, "EndTime": 1036.5},
                {
                    "Channel": "AGENT_ASSISTANT",
                    "SegmentId": "c",
                    "StartTime": 2000.0,
                    "EndTime": 2001.0,
                },
            ]
        }
    }
    session = FakeSession(schema, response)
    aggregation = run(
        cep.get_aggregate_call_data(
            message={"CallId": "call-1", "EndTime": 30.0, "EventType": "ADD_TRANSCRIPT_SEGMENT"},
            appsync_session=session,
        )
    )
    # The assistant's row is not speech in the meeting and does not count.
    assert aggregation["TotalConversationDurationMillis"] == 1036500.0


def test_the_duration_includes_a_segment_not_yet_readable(schema):
    """The segment this record carries may be later than anything read back."""
    response = {"getTranscriptSegmentsWithSentiment": {"TranscriptSegmentsWithSentiment": []}}
    session = FakeSession(schema, response)
    aggregation = run(
        cep.get_aggregate_call_data(
            message={
                "CallId": "call-1",
                "Channel": "REMOTE",
                "EndTime": 12.25,
                "EventType": "ADD_TRANSCRIPT_SEGMENT",
            },
            appsync_session=session,
        )
    )
    assert aggregation["TotalConversationDurationMillis"] == 12250.0


def test_a_non_speech_segment_not_yet_readable_does_not_lengthen_the_duration(schema):
    """The record's own segment counts only on a speech channel, as the read-back ones do."""
    response = {
        "getTranscriptSegmentsWithSentiment": {
            "TranscriptSegmentsWithSentiment": [
                {"Channel": "LOCAL", "SegmentId": "a", "StartTime": 0.0, "EndTime": 20.0}
            ]
        }
    }
    aggregation = run(
        cep.get_aggregate_call_data(
            message={
                "CallId": "call-1",
                "Channel": "AGENT_ASSISTANT",
                "EndTime": 90.0,
                "EventType": "ADD_TRANSCRIPT_SEGMENT",
            },
            appsync_session=FakeSession(schema, response),
        )
    )
    assert aggregation["TotalConversationDurationMillis"] == 20000.0


def test_the_duration_takes_the_latest_end_of_every_final_segment_in_the_record(
    schema, monkeypatch
):
    """One Kinesis record can normalize into several final segments.

    The aggregation is built once, for the record's last final segment, before
    any of the record's segments is written. An earlier segment in the same
    record that ends later must still reach the duration: if this is the
    meeting's last record, nothing afterwards corrects it.
    """
    segments = [
        {"CallId": "call-1", "Channel": "REMOTE", "EndTime": 95.0, "IsPartial": False},
        {"CallId": "call-1", "Channel": "AGENT_ASSISTANT", "EndTime": 120.0, "IsPartial": False},
        {"CallId": "call-1", "Channel": "LOCAL", "EndTime": 99.0, "IsPartial": True},
        {"CallId": "call-1", "Channel": "LOCAL", "EndTime": 60.0, "IsPartial": False},
    ]
    built = []

    async def no_details(**_kwargs):
        return {}

    async def recording_tasks(message, appsync_session, record_latest_end=None):
        built.append(
            await cep.get_aggregate_call_data(
                message=message,
                appsync_session=appsync_session,
                record_latest_end=record_latest_end,
            )
        )
        return []

    monkeypatch.setattr(cep, "normalize_transcript_segments", lambda _message: segments)
    monkeypatch.setattr(cep, "get_call_details", no_details)
    monkeypatch.setattr(cep, "add_transcript_segments", lambda **_kwargs: [])
    monkeypatch.setattr(cep, "AGENDA_DERIVER_ARN", "", raising=False)
    monkeypatch.setattr(cep, "get_call_aggregation_tasks", recording_tasks)
    empty = {"getTranscriptSegmentsWithSentiment": {"TranscriptSegmentsWithSentiment": []}}
    process_event(
        FakeSession(schema, empty),
        {"EventType": "ADD_TRANSCRIPT_SEGMENT", "CallId": "call-1"},
        monkeypatch,
    )
    # One aggregation for the record. The partial segment and the assistant's
    # segment end later than 95 s but are not final speech.
    assert len(built) == 1
    assert built[0]["TotalConversationDurationMillis"] == 95000.0


# ── a transcript segment takes the meeting's Owner and SharedWith ────────────

MEETING_OWNER = "owner@example.com"
MEETING_SHARED_WITH = "[colleague@example.com]"


def _meeting_record(**fields: Any) -> Dict[str, Any]:
    return {"getCall": {"CallId": "call-1", "Status": "STARTED", **fields}}


def mutation_inputs(session: Any, field: str) -> List[Dict[str, Any]]:
    """The ``input`` argument of each ``field`` mutation the session was sent."""
    inputs = []
    for query in session.queries:
        operation = query.definitions[0]
        if operation.operation.value != "mutation":
            continue
        selection = operation.selection_set.selections[0]
        if selection.name.value != field:
            continue
        (argument,) = selection.arguments
        inputs.append(
            {
                item.name.value: (
                    None
                    if item.value.kind == "null_value"
                    else getattr(item.value, "value", item.value)
                )
                for item in argument.value.fields
            }
        )
    return inputs


def run_with(
    session: Any, message: Dict[str, Any], monkeypatch, **switches: Any
) -> RecordingLambda:
    """``process_event``, with the given module switches turned on afterwards."""
    hook = RecordingLambda()
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    monkeypatch.setattr(cep, "AGENDA_DERIVER_ARN", "", raising=False)

    real_run = cep.execute_process_event_api_mutation

    async def with_switches(**kwargs: Any) -> Any:
        for name, value in switches.items():
            monkeypatch.setattr(cep, name, value, raising=False)
        # The dispatch sets this switch from its argument, not the module.
        if switches.get("IS_LAMBDA_AGENT_ASSIST_ENABLED"):
            kwargs["agent_assist_args"] = {"is_lambda_agent_assist_enabled": True}
        return await real_run(**kwargs)

    monkeypatch.setattr(cep, "execute_process_event_api_mutation", with_switches)
    process_event(session, message, monkeypatch)
    return hook


def segment_session(schema: Any, meeting: Dict[str, Any]) -> QueuedSession:
    return QueuedSession(
        schema,
        [
            meeting,
            SENTIMENT_RESPONSES["populated"],
            {"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "s1"}},
        ],
    )


@pytest.mark.parametrize("channel", ["REMOTE", "LOCAL", "MEETING_CHAT"])
def test_a_stored_segment_carries_the_meetings_owner_and_shared_with(
    schema, emitted, channel, monkeypatch
):
    session = segment_session(
        schema, _meeting_record(Owner=MEETING_OWNER, SharedWith=MEETING_SHARED_WITH)
    )
    process_event(session, {**SEGMENT_EVENT, "Channel": channel}, monkeypatch)
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert written["Owner"] == MEETING_OWNER
    assert written["SharedWith"] == MEETING_SHARED_WITH
    assert written["Channel"] == channel


def test_a_stored_segment_takes_the_meetings_owner_over_one_the_event_carries(
    schema, emitted, monkeypatch
):
    session = segment_session(schema, _meeting_record(Owner=MEETING_OWNER))
    monkeypatch.setattr(
        cep, "normalize_transcript_segments", lambda m: [{**m, "Owner": "someone-else@example.com"}]
    )
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert written["Owner"] == MEETING_OWNER


def test_a_segment_of_a_meeting_without_an_owner_is_stored_without_one(
    schema, emitted, monkeypatch
):
    session = segment_session(schema, _meeting_record())
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert written.get("Owner") is None
    assert written.get("SharedWith") is None


def test_the_sentiment_write_of_a_segment_carries_the_meetings_owner_too(
    schema, emitted, monkeypatch
):
    """The sentiment write replaces the stored item, so it has to keep the owner."""
    session = segment_session(
        schema, _meeting_record(Owner=MEETING_OWNER, SharedWith=MEETING_SHARED_WITH)
    )
    run_with(
        session,
        {**SEGMENT_EVENT, "Channel": "REMOTE", "Sentiment": "POSITIVE"},
        monkeypatch,
        IS_SENTIMENT_ANALYSIS_ENABLED=True,
    )
    writes = mutation_inputs(session, "addTranscriptSegment")
    assert len(writes) == 2, "expected the segment write and its sentiment write"
    for written in writes:
        assert written["Owner"] == MEETING_OWNER
        assert written["SharedWith"] == MEETING_SHARED_WITH


def test_an_assistant_answer_carries_the_meetings_owner_and_shared_with(
    schema, emitted, monkeypatch
):
    """ADD_AGENT_ASSIST rows are stored like the meeting's other segments."""
    session = QueuedSession(
        schema,
        [
            _meeting_record(Owner=MEETING_OWNER, SharedWith=MEETING_SHARED_WITH),
            {"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "a1"}},
        ],
    )
    process_event(
        session,
        {
            **SEGMENT_EVENT,
            "EventType": "ADD_AGENT_ASSIST",
            "Channel": "CHAT_ASSISTANT",
            "SegmentId": "a1",
            "Transcript": "an answer",
            # The orchestrator's Owner is whoever asked, not the meeting's owner.
            "Owner": "asker@example.com",
        },
        monkeypatch,
    )
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert written["Owner"] == MEETING_OWNER
    assert written["SharedWith"] == MEETING_SHARED_WITH


def test_the_wake_phrase_request_is_made_with_the_owner_the_event_carried(
    schema, emitted, monkeypatch
):
    """The orchestrator passes Owner on as the asker's identity; a spoken wake phrase has none."""
    session = segment_session(schema, _meeting_record(Owner=MEETING_OWNER))
    hook = run_with(
        session,
        {**SEGMENT_EVENT, "Channel": "REMOTE", "Transcript": "ok assistant what is next"},
        monkeypatch,
        IS_LAMBDA_AGENT_ASSIST_ENABLED=True,
        ASYNC_AGENT_ASSIST_ORCHESTRATOR_ARN="arn:aws:lambda:us-east-1:123456789012:function:o",
        wake_phrase_pattern=lambda: re.compile("ok assistant", re.IGNORECASE),
    )
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert written["Owner"] == MEETING_OWNER
    (invocation,) = [i for i in hook.invocations if i["FunctionName"].endswith(":function:o")]
    assert json.loads(invocation["Payload"])["Owner"] is None


def test_get_call_details_returns_the_meetings_owner(schema):
    session = FakeSession(schema, _meeting_record(Owner=MEETING_OWNER))
    details = run(cep.get_call_details(message={"CallId": "call-1"}, appsync_session=session))
    assert details["Owner"] == MEETING_OWNER


class PagedSession(FakeSession):
    """Answers each getTranscriptSegmentsWithSentiment query with the page its nextToken names."""

    def __init__(self, schema: Any, pages: Dict[Any, Any]) -> None:
        super().__init__(schema, None)
        self.pages = pages

    async def execute(self, query: Any) -> Any:
        from graphql import print_ast  # noqa: E402

        self.queries.append(query)
        token = re.search(r'nextToken: "([^"]*)"', print_ast(query))
        return self.pages[token.group(1) if token else None]


def _scored(segment_id: str, end: float) -> Dict[str, Any]:
    return {
        "PK": "trs#call-1",
        "SK": segment_id,
        "CallId": "call-1",
        "Channel": "REMOTE",
        "SegmentId": segment_id,
        "StartTime": end - 1.0,
        "EndTime": end,
        "Sentiment": "POSITIVE",
        "SentimentWeighted": 2.5,
    }


def test_aggregated_sentiment_reads_every_page_of_the_meeting(schema):
    """A long meeting's segments span pages, one of which can be empty."""

    def page(segments, token):
        return {
            "getTranscriptSegmentsWithSentiment": {
                "TranscriptSegmentsWithSentiment": segments,
                "nextToken": token,
            }
        }

    session = PagedSession(
        schema,
        {
            None: page([_scored("s1", 10.0)], "t1"),
            "t1": page([], "t2"),
            "t2": page([_scored("s2", 3600.0)], None),
        },
    )
    result = run(
        cep.execute_get_transcript_segments_query(
            message={"CallId": "call-1"}, appsync_session=session
        )
    )
    listed = result["getTranscriptSegmentsWithSentiment"]["TranscriptSegmentsWithSentiment"]
    assert [s["SegmentId"] for s in listed] == ["s1", "s2"]
    assert len(session.queries) == 3
    assert cep.latest_speech_end_seconds(listed) == 3600.0


def test_a_page_without_the_list_is_returned_as_no_answer(schema):
    session = PagedSession(
        schema,
        {
            None: {
                "getTranscriptSegmentsWithSentiment": {
                    "TranscriptSegmentsWithSentiment": [_scored("s1", 10.0)],
                    "nextToken": "t1",
                }
            },
            "t1": {"getTranscriptSegmentsWithSentiment": None},
        },
    )
    result = run(
        cep.execute_get_transcript_segments_query(
            message={"CallId": "call-1"}, appsync_session=session
        )
    )
    assert result == {"getTranscriptSegmentsWithSentiment": None}


# ── the summary's progress is recorded on the meeting ───────────────────────

SUMMARY_ORCHESTRATOR_ARN = "arn:summary-orchestrator"


def end_meeting(session: Any, monkeypatch, summaries: bool) -> RecordingLambda:
    """An END through the real dispatch, with summaries switched on or off."""
    return run_with(
        session,
        {"EventType": "END", "CallId": "call-1"},
        monkeypatch,
        IS_TRANSCRIPT_SUMMARY_ENABLED=summaries,
        ASYNC_TRANSCRIPT_SUMMARY_ORCHESTRATOR_ARN=SUMMARY_ORCHESTRATOR_ARN,
        TRANSCRIPT_DELETION_FUNCTION_ARN="",
    )


def end_responses(stored_status: str) -> List[Any]:
    """getCall answering with the stored status, then the status write."""
    return [
        {"getCall": {"CallId": "call-1", "Status": stored_status}},
        {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
    ]


def store_summary(session: Any, message: Dict[str, Any], monkeypatch) -> Dict[str, Any]:
    """An ADD_SUMMARY through the real dispatch; the addCallSummaryText input sent."""
    run_with(
        session,
        message,
        monkeypatch,
        TRANSCRIPT_DELETION_FUNCTION_ARN="",
        POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN="",
    )
    (written,) = mutation_inputs(session, "addCallSummaryText")
    return written


def test_ending_a_meeting_with_summaries_on_marks_its_summary_in_progress(
    schema, emitted, monkeypatch
):
    session = QueuedSession(schema, end_responses("STARTED"))
    hook = end_meeting(session, monkeypatch, summaries=True)

    assert [i["FunctionName"] for i in hook.invocations] == [SUMMARY_ORCHESTRATOR_ARN]
    (written,) = mutation_inputs(session, "updateCallStatus")
    assert written["Status"] == "ENDED"
    state = json.loads(written["CallSummaryState"])
    assert state["status"] == "running"
    assert state["trigger"] == "meeting-end"
    assert state["source"] == "generated"
    assert state["startedAt"]


def test_the_in_progress_state_is_published_with_the_ended_status(schema, emitted, monkeypatch):
    """onUpdateCall is filled from the mutation's own selection, so the state
    reaches open meeting pages only if the status write selects it."""
    session = QueuedSession(schema, end_responses("STARTED"))
    end_meeting(session, monkeypatch, summaries=True)
    (status_write,) = [q for q in session.queries if "updateCallStatus(" in print_ast(q)]
    document = print_ast(status_write)
    selection = document[document.index(") {", document.index("updateCallStatus(")) :]
    assert "CallSummaryState" in selection


def test_ending_a_meeting_with_summaries_off_never_marks_a_summary_in_progress(
    schema, emitted, monkeypatch
):
    session = QueuedSession(schema, end_responses("STARTED"))
    hook = end_meeting(session, monkeypatch, summaries=False)
    assert hook.invocations == []
    (written,) = mutation_inputs(session, "updateCallStatus")
    assert "CallSummaryState" not in written


def test_a_redelivered_end_leaves_the_summary_state_alone(schema, emitted, monkeypatch):
    """The summary may already have landed; marking it in progress again would
    hide it behind a spinner that nothing is coming to clear."""
    session = QueuedSession(schema, end_responses("ENDED"))
    hook = end_meeting(session, monkeypatch, summaries=True)
    assert hook.invocations == []
    (written,) = mutation_inputs(session, "updateCallStatus")
    assert "CallSummaryState" not in written


def test_a_stored_summary_marks_the_summary_complete(schema, emitted, monkeypatch):
    text = json.dumps({"SUMMARY": "Sarah Lee walked through the migration plan."})
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    written = store_summary(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": text},
        monkeypatch,
    )
    assert written["CallSummaryText"] == text
    state = json.loads(written["CallSummaryState"])
    assert state["status"] == "idle"
    assert state["trigger"] == "meeting-end"
    assert state["source"] == "generated"
    assert state["updatedAt"]


@pytest.mark.parametrize("text", ["An error occurred.", "No summary available", "  ", None])
def test_a_failed_summary_marks_the_summary_failed_and_stores_no_text(
    schema, emitted, monkeypatch, text
):
    """The text is sent blank, which updateCall.request.vtl does not write, so
    whatever the meeting held survives and the page offers Regenerate."""
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    message = {"EventType": "ADD_SUMMARY", "CallId": "call-1"}
    if text is not None:
        message["CallSummaryText"] = text
    written = store_summary(session, message, monkeypatch)
    assert written["CallSummaryText"] == ""
    state = json.loads(written["CallSummaryState"])
    assert state["status"] == "failed"
    assert state["trigger"] == "meeting-end"
    assert state["message"]
    assert state["updatedAt"]


@pytest.mark.parametrize(
    "text",
    [
        "Nothing to summarise: the meeting has no transcript",
        "  nothing to summarise: the meeting has no transcript.  ",
    ],
)
def test_a_meeting_with_nothing_to_summarise_marks_the_summary_empty_and_stores_no_text(
    schema, emitted, monkeypatch, text
):
    """The summariser's answer for a meeting with no transcript is recorded as
    its own outcome, not as a failure, and is not stored as the summary."""
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    written = store_summary(
        session,
        {"EventType": "ADD_SUMMARY", "CallId": "call-1", "CallSummaryText": text},
        monkeypatch,
    )
    assert written["CallSummaryText"] == ""
    state = json.loads(written["CallSummaryState"])
    assert state["status"] == "empty"
    assert state["trigger"] == "meeting-end"
    assert state["source"] == "generated"
    assert state["message"] == "Nothing to summarise: the meeting has no transcript"
    assert state["updatedAt"]


def test_a_meeting_with_nothing_to_summarise_does_not_start_the_summary_deletion_delay(
    schema, emitted, monkeypatch
):
    """No summary was written, so the transcript deletion is not told one was."""
    session = QueuedSession(schema, [{"addCallSummaryText": {"CallId": "call-1"}}])
    hook = run_with(
        session,
        {
            "EventType": "ADD_SUMMARY",
            "CallId": "call-1",
            "CallSummaryText": "Nothing to summarise: the meeting has no transcript",
        },
        monkeypatch,
        TRANSCRIPT_DELETION_FUNCTION_ARN="arn:aws:lambda:us-east-1:123456789012:function:deletion",
        POST_CALL_SUMMARY_LAMBDA_HOOK_FUNCTION_ARN="",
    )
    assert hook.invocations == []


def test_the_shared_update_writes_no_blank_value():
    """What a failed summary's write relies on to leave the stored text alone."""
    # pylint: disable=import-outside-toplevel
    from lma_api.appsync import Context
    from lma_api.ops import meeting_writes

    request = meeting_writes.update_call_request(
        Context(arguments={"input": {"CallId": "c", "CallSummaryText": ""}}, identity={})
    )
    assert "CallSummaryText" not in request["update"]["expressionNames"].values()


# ── the language of each segment, and the meeting's detected languages ──────


@pytest.fixture
def noted_languages(monkeypatch) -> Dict[str, set]:
    """A fresh record of the languages this environment has written per meeting."""
    noted: Dict[str, set] = {}
    monkeypatch.setattr(cep, "DETECTED_LANGUAGES_NOTED", noted)
    return noted


class LanguageWriteSession(QueuedSession):
    """A segment-path session whose addCallDetectedLanguage writes fail with ``error``."""

    def __init__(self, schema: Any, meeting: Dict[str, Any], error: Exception) -> None:
        super().__init__(
            schema,
            [
                meeting,
                SENTIMENT_RESPONSES["populated"],
                {"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "s1"}},
            ],
        )
        self.error = error

    async def execute(self, query: Any) -> Any:
        if "addCallDetectedLanguage" in print_ast(query):
            self.queries.append(query)
            raise self.error
        return await super().execute(query)


def test_a_segment_is_stored_with_the_language_it_was_identified_in(
    schema, emitted, noted_languages, monkeypatch
):
    session = segment_session(schema, _meeting_record())
    process_event(session, {**SEGMENT_EVENT, "LanguageCode": "es-US"}, monkeypatch)
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert written["LanguageCode"] == "es-US"


def test_a_segment_without_a_language_is_stored_without_one_and_adds_none(
    schema, emitted, noted_languages, monkeypatch
):
    session = segment_session(schema, _meeting_record())
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)
    (written,) = mutation_inputs(session, "addTranscriptSegment")
    assert "LanguageCode" not in written
    assert mutation_inputs(session, "addCallDetectedLanguage") == []


def test_the_meetings_detected_languages_are_written_once_per_new_language(
    schema, emitted, noted_languages, monkeypatch
):
    """The record getCall returns can predate this environment's own write, as it
    does here: every read answers with no languages listed. Only the first segment
    in each language writes; the rest of the meeting's segments do not."""
    writes: List[Dict[str, Any]] = []
    for language in ("en-US", "en-US", "es-US", "en-US", "es-US"):
        session = segment_session(schema, _meeting_record())
        process_event(session, {**SEGMENT_EVENT, "LanguageCode": language}, monkeypatch)
        writes.extend(mutation_inputs(session, "addCallDetectedLanguage"))
    assert writes == [
        {"CallId": "call-1", "LanguageCode": "en-US"},
        {"CallId": "call-1", "LanguageCode": "es-US"},
    ]


def test_a_language_the_meeting_already_lists_is_not_written_again(
    schema, emitted, noted_languages, monkeypatch
):
    """A language another environment added reaches this one through getCall."""
    session = segment_session(schema, _meeting_record(DetectedLanguages=["en-US", "es-US"]))
    process_event(session, {**SEGMENT_EVENT, "LanguageCode": "es-US"}, monkeypatch)
    assert mutation_inputs(session, "addCallDetectedLanguage") == []
    assert mutation_inputs(session, "addTranscriptSegment")[0]["LanguageCode"] == "es-US"


def test_a_language_already_listed_by_the_time_it_is_written_is_taken_as_done(
    schema, emitted, noted_languages, monkeypatch
):
    """The write's condition fails for a language another environment added in
    the meantime; that is the outcome wanted, so nothing is retried later."""
    rejected = TransportQueryError(
        "item put condition failure", errors=[{"message": "item put condition failure"}]
    )
    session = LanguageWriteSession(schema, _meeting_record(), rejected)
    process_event(session, {**SEGMENT_EVENT, "LanguageCode": "fr-FR"}, monkeypatch)
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 1
    assert noted_languages == {"call-1": {"fr-FR"}}
    assert not cep.LOGGER.at_level("WARNING")


def test_a_failed_language_write_keeps_the_segment_and_is_tried_again(
    schema, emitted, noted_languages, monkeypatch
):
    failure = TransportQueryError("throttled", errors=[{"message": "throttled"}])
    session = LanguageWriteSession(schema, _meeting_record(), failure)
    process_event(session, {**SEGMENT_EVENT, "LanguageCode": "fr-FR"}, monkeypatch)
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 1
    assert metric_names.TRANSCRIPT_SEGMENT_WRITE_FAILED not in emitted.counts
    assert noted_languages.get("call-1") == set()
    assert any("could not add detected language" in m for m in cep.LOGGER.at_level("WARNING"))

    retry = segment_session(schema, _meeting_record())
    process_event(retry, {**SEGMENT_EVENT, "LanguageCode": "fr-FR"}, monkeypatch)
    assert mutation_inputs(retry, "addCallDetectedLanguage") == [
        {"CallId": "call-1", "LanguageCode": "fr-FR"}
    ]


def test_get_call_details_returns_the_meetings_detected_languages(schema):
    session = FakeSession(schema, _meeting_record(DetectedLanguages=["en-US"]))
    details = run(cep.get_call_details(message={"CallId": "call-1"}, appsync_session=session))
    assert details["DetectedLanguages"] == ["en-US"]
    assert "DetectedLanguages" in print_ast(session.queries[0])


# ── a rejoined meeting: a later capture session reopens it ──────────────────
#
# A rejoin (docs/virtual-participant.md#rejoin) allows a later session number on
# the meeting record. That session's START finds the meeting already created,
# and startCallSession makes it live again -- once. The END of the session then
# finds the meeting open, so the end-of-meeting work runs again over the whole
# transcript.

ALREADY_EXISTS = TransportQueryError(
    "Item already exists",
    errors=[{"message": "Item already exists", "errorType": "DynamoDB"}],
)
SESSION_REFUSED = TransportQueryError(
    "item put condition failure",
    errors=[{"message": "item put condition failure", "errorType": "DynamoDB"}],
)
REOPENED = {"startCallSession": {"CallId": "call-1", "Status": "STARTED"}}
# The meeting record as the rejoin left it: session 2 allowed, at 317 s.
ALLOWED = {"getCall": {"CallId": "call-1", "SessionNumber": 2, "SessionOffsetSeconds": 317}}

REJOINED_START = {
    "EventType": "START",
    "CallId": "call-1",
    "AgentId": "someone@example.com",
    "SessionNumber": 2,
}


def process_start_with_hook(session: Any, message: Dict[str, Any], monkeypatch) -> RecordingLambda:
    """Runs a START event with a start-of-call hook configured; returns the hook."""
    hook = RecordingLambda()
    monkeypatch.setattr(cep, "START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN", "arn:hook", raising=False)
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    monkeypatch.setattr(cep, "SETTINGS", {}, raising=False)
    run(
        cep.execute_process_event_api_mutation(
            message=message,
            appsync_session=session,
            agent_assist_args={},
            sentiment_analysis_args={},
        )
    )
    return hook


def test_the_start_of_an_allowed_session_reopens_the_meeting_and_runs_the_hook_once(
    schema, emitted, monkeypatch
):
    session = QueuedSession(schema, [ALREADY_EXISTS, ALLOWED, REOPENED])
    hook = process_start_with_hook(session, dict(REJOINED_START), monkeypatch)

    (sent,) = mutation_inputs(session, "startCallSession")
    # With where the session starts, so it is listed in Call.Sessions.
    assert sent == {"CallId": "call-1", "SessionNumber": "2", "SessionOffsetSeconds": "317"}
    assert [json.loads(i["Payload"])["SessionNumber"] for i in hook.invocations] == [2]
    assert metric_names.MEETINGS_STARTED not in emitted.counts, "it is the same meeting"


@pytest.mark.parametrize(
    "record",
    [
        {"getCall": {"CallId": "call-1", "SessionNumber": 3, "SessionOffsetSeconds": 900}},
        {"getCall": {"CallId": "call-1", "SessionNumber": 2, "SessionOffsetSeconds": None}},
        {"getCall": {"CallId": "call-1", "SessionNumber": 2, "SessionOffsetSeconds": "x"}},
        {"getCall": None},
    ],
    ids=["another-session", "no-offset", "unusable-offset", "no-record"],
)
def test_a_session_starts_without_an_offset_the_record_does_not_give_for_it(
    schema, emitted, record, monkeypatch
):
    """Another session's offset would put the session's recording at the wrong
    place; without one the session still starts, only unlisted."""
    session = QueuedSession(schema, [ALREADY_EXISTS, record, REOPENED])
    process_start_with_hook(session, dict(REJOINED_START), monkeypatch)
    assert mutation_inputs(session, "startCallSession") == [
        {"CallId": "call-1", "SessionNumber": "2"}
    ]


def test_a_session_starts_when_its_offset_cannot_be_read(schema, emitted, monkeypatch):
    unreadable = TransportQueryError("boom", errors=[{"message": "boom", "errorType": "Unknown"}])
    monkeypatch.setattr(
        cep, "execute_gql_query_with_retries", _without_retries(cep.execute_gql_query_with_retries)
    )
    session = QueuedSession(schema, [ALREADY_EXISTS, unreadable, REOPENED])
    hook = process_start_with_hook(session, dict(REJOINED_START), monkeypatch)
    assert mutation_inputs(session, "startCallSession") == [
        {"CallId": "call-1", "SessionNumber": "2"}
    ]
    assert len(hook.invocations) == 1, "the session started"


def test_a_session_start_against_an_older_schema_sends_no_offset(schema, emitted, monkeypatch):
    """During a stack update the API can run a schema without the field."""
    older = _schema_without(schema, "StartCallSessionInput", "SessionOffsetSeconds")
    session = QueuedSession(older, [ALREADY_EXISTS, REOPENED])
    process_start_with_hook(session, dict(REJOINED_START), monkeypatch)
    assert mutation_inputs(session, "startCallSession") == [
        {"CallId": "call-1", "SessionNumber": "2"}
    ]
    assert len(session.queries) == 2, "no read of the offset"


# ── each recording link is stored with its capture session ──────────────────
#
# The meeting page's player plays each session's recording at the session's
# place on the transcript timeline, so each link is stored beside its session.


def _without_retries(execute: Any) -> Any:
    async def once(*args: Any, **kwargs: Any) -> Any:
        return await execute(*args, **{**kwargs, "max_retries": 0})

    return once


def _schema_without(schema: Any, type_name: str, field: str) -> Any:
    text = SCHEMA_FILE.read_text(encoding="utf-8")
    start = text.index(f"input {type_name} {{")
    end = text.index("}", start)
    block = text[start:end]
    lines = [line for line in block.split("\n") if not line.strip().startswith(f"{field}:")]
    older = text[:start] + "\n".join(lines) + text[end:]
    assert older != text
    return build_ast_schema(parse(APPSYNC_PRELUDE + older), assume_valid_sdl=True)


RECORDING_EVENTS = {
    "audio": ("ADD_S3_RECORDING_URL", "RecordingUrl", "updateRecordingUrl"),
    "video": ("ADD_S3_VIDEO_RECORDING_URL", "VideoRecordingUrl", "updateVideoRecordingUrl"),
}


def _recording_event(kind: str, **extra: Any) -> Dict[str, Any]:
    event_type, field, _ = RECORDING_EVENTS[kind]
    return {"EventType": event_type, "CallId": "call-1", field: f"https://b/{kind}", **extra}


@pytest.mark.parametrize("kind", sorted(RECORDING_EVENTS))
def test_a_recording_link_is_stored_with_the_session_its_event_names(
    schema, emitted, kind, monkeypatch
):
    _, field, mutation = RECORDING_EVENTS[kind]
    session = QueuedSession(schema, [{mutation: {"CallId": "call-1"}}])
    process_event(session, _recording_event(kind, SessionNumber=3), monkeypatch)
    (sent,) = mutation_inputs(session, mutation)
    assert sent[f"{field}Session"] == "3"
    assert "SessionNumber" not in sent, "the meeting's SessionNumber is not the link's"
    assert sent[field] == f"https://b/{kind}"
    assert len(session.queries) == 1, "the event named its session; nothing was read"


def test_an_additional_recording_is_written_as_one_with_its_session(schema, emitted, monkeypatch):
    """The resolver appends it to RecordingUrls without replacing RecordingUrl
    (updateCall.request.vtl), so the flag must reach the mutation's input."""
    session = QueuedSession(schema, [{"updateRecordingUrl": {"CallId": "call-1"}}])
    process_event(
        session,
        _recording_event("audio", SessionNumber=2, AdditionalRecording=True),
        monkeypatch,
    )
    (sent,) = mutation_inputs(session, "updateRecordingUrl")
    assert sent["AdditionalRecording"] is True
    assert sent["RecordingUrlSession"] == "2"
    assert sent["RecordingUrl"] == "https://b/audio"


def test_a_sessions_own_recording_is_not_written_as_an_additional_one(schema, emitted, monkeypatch):
    session = QueuedSession(schema, [{"updateRecordingUrl": {"CallId": "call-1"}}])
    process_event(session, _recording_event("audio", SessionNumber=1), monkeypatch)
    (sent,) = mutation_inputs(session, "updateRecordingUrl")
    assert "AdditionalRecording" not in sent


@pytest.mark.parametrize("kind", sorted(RECORDING_EVENTS))
@pytest.mark.parametrize(
    ("started", "expected"), [(None, "1"), (2, "2")], ids=["never-rejoined", "in-session-2"]
)
def test_a_recording_link_without_a_session_takes_the_meetings_current_one(
    schema, emitted, kind, started, expected, monkeypatch
):
    _, field, mutation = RECORDING_EVENTS[kind]
    meeting = {"getCall": {"CallId": "call-1", "Status": "ENDED", "SessionStartedNumber": started}}
    session = QueuedSession(schema, [meeting, {mutation: {"CallId": "call-1"}}])
    process_event(session, _recording_event(kind), monkeypatch)
    (sent,) = mutation_inputs(session, mutation)
    assert sent[f"{field}Session"] == expected


@pytest.mark.parametrize("kind", sorted(RECORDING_EVENTS))
def test_a_recording_link_of_a_meeting_that_cannot_be_read_is_stored_without_a_session(
    schema, emitted, kind, monkeypatch
):
    _, field, mutation = RECORDING_EVENTS[kind]
    session = QueuedSession(schema, [{"getCall": None}, {mutation: {"CallId": "call-1"}}])
    process_event(session, _recording_event(kind), monkeypatch)
    (sent,) = mutation_inputs(session, mutation)
    assert f"{field}Session" not in sent
    assert sent[field] == f"https://b/{kind}"


@pytest.mark.parametrize("kind", sorted(RECORDING_EVENTS))
def test_a_stored_recording_link_tells_the_deletion_function(
    schema, emitted, kind, deletion_function, monkeypatch
):
    _, _, mutation = RECORDING_EVENTS[kind]
    session = QueuedSession(schema, [{mutation: {"CallId": "call-1"}}])
    process_event(session, _recording_event(kind, SessionNumber=1), monkeypatch)
    assert _deletion_payloads(deletion_function) == [
        {"CallId": "call-1", "Trigger": "recording-added"}
    ]


@pytest.mark.parametrize("kind", sorted(RECORDING_EVENTS))
def test_a_failure_to_tell_the_deletion_function_of_a_recording_fails_the_record(
    schema, emitted, kind, deletion_function, monkeypatch
):
    def refuse(**_kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("throttled")

    monkeypatch.setattr(deletion_function, "invoke", refuse)
    _, _, mutation = RECORDING_EVENTS[kind]
    session = QueuedSession(schema, [{mutation: {"CallId": "call-1"}}])
    with pytest.raises(RuntimeError, match="throttled"):
        process_event(session, _recording_event(kind, SessionNumber=1), monkeypatch)


@pytest.mark.parametrize("kind", sorted(RECORDING_EVENTS))
def test_a_recording_link_against_an_older_schema_names_no_session(
    schema, emitted, kind, monkeypatch
):
    _, field, mutation = RECORDING_EVENTS[kind]
    input_type = "UpdateRecordingUrlInput" if kind == "audio" else "UpdateVideoRecordingUrlInput"
    older = _schema_without(schema, input_type, f"{field}Session")
    session = QueuedSession(older, [{mutation: {"CallId": "call-1"}}])
    process_event(session, _recording_event(kind, SessionNumber=2), monkeypatch)
    (sent,) = mutation_inputs(session, mutation)
    assert f"{field}Session" not in sent


def test_a_redelivered_start_of_a_session_does_not_run_the_hook_again(schema, emitted, monkeypatch):
    session = QueuedSession(schema, [ALREADY_EXISTS, ALLOWED, SESSION_REFUSED])
    hook = process_start_with_hook(session, dict(REJOINED_START), monkeypatch)

    assert len(mutation_inputs(session, "startCallSession")) == 1
    assert hook.invocations == []
    assert any("not started" in m for m in cep.LOGGER.at_level("INFO"))


def test_a_start_naming_no_later_session_never_tries_to_reopen_the_meeting(
    schema, emitted, monkeypatch
):
    session = QueuedSession(schema, [ALREADY_EXISTS])
    message = {key: value for key, value in REJOINED_START.items() if key != "SessionNumber"}
    hook = process_start_with_hook(session, message, monkeypatch)

    assert mutation_inputs(session, "startCallSession") == []
    assert hook.invocations == []


def test_a_new_meeting_naming_a_session_is_created_without_a_reopen(schema, emitted, monkeypatch):
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = QueuedSession(schema, [created])
    hook = process_start_with_hook(session, dict(REJOINED_START), monkeypatch)

    assert mutation_inputs(session, "startCallSession") == []
    assert len(hook.invocations) == 1


def test_the_end_of_a_reopened_session_runs_the_end_of_meeting_work_again(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED", "SessionStartedNumber": 2}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(
        session, {"EventType": "END", "CallId": "call-1", "SessionNumber": 2}, monkeypatch
    )
    assert _deletion_payloads(deletion_function) == [
        {"CallId": "call-1", "Trigger": "meeting-ended"}
    ]
    assert [i["Status"] for i in mutation_inputs(session, "updateCallStatus")] == ["ENDED"]
    assert metric_names.MEETINGS_ENDED not in emitted.counts, "the meeting ended once already"


def test_the_end_of_an_earlier_session_leaves_a_reopened_meeting_live(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(
        schema,
        [{"getCall": {"CallId": "call-1", "Status": "STARTED", "SessionStartedNumber": 3}}],
    )
    process_event(
        session, {"EventType": "END", "CallId": "call-1", "SessionNumber": 2}, monkeypatch
    )
    assert mutation_inputs(session, "updateCallStatus") == []
    assert _deletion_payloads(deletion_function) == []


def test_an_end_naming_no_session_still_ends_a_reopened_meeting(
    schema, emitted, deletion_function, monkeypatch
):
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "STARTED", "SessionStartedNumber": 2}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert [i["Status"] for i in mutation_inputs(session, "updateCallStatus")] == ["ENDED"]


def test_only_the_not_started_marker_counts_as_a_session_not_started():
    assert cep.was_session_started(cep.SESSION_NOT_STARTED) is False
    assert cep.was_session_started(REOPENED) is True
    assert cep.was_session_started(None) is False


# ── the transcript deletion of a rejoined meeting ───────────────────────────
#
# A pending deletion is cancelled only once the rejoined session has started.
# A session that never starts -- the launch failed, or the Virtual Participant
# was not admitted -- leaves the ended meeting and its deletion schedule alone.


def _start_with_deletion(schema, responses, monkeypatch) -> List[Dict[str, Any]]:
    monkeypatch.setattr(cep, "TRANSCRIPT_DELETION_FUNCTION_ARN", DELETION_ARN)
    session = QueuedSession(schema, responses)
    hook = process_start_with_hook(session, dict(REJOINED_START), monkeypatch)
    return [
        json.loads(invocation["Payload"])
        for invocation in hook.invocations
        if invocation["FunctionName"] == DELETION_ARN
    ]


def test_a_started_session_cancels_the_pending_transcript_deletion(schema, emitted, monkeypatch):
    payloads = _start_with_deletion(schema, [ALREADY_EXISTS, ALLOWED, REOPENED], monkeypatch)
    assert payloads == [{"CallId": "call-1", "Trigger": "meeting-reopened", "SessionNumber": 2}]


def test_a_session_that_was_not_started_leaves_the_deletion_alone(schema, emitted, monkeypatch):
    payloads = _start_with_deletion(schema, [ALREADY_EXISTS, ALLOWED, SESSION_REFUSED], monkeypatch)
    assert payloads == []


def test_a_failure_to_queue_the_cancel_does_not_fail_the_start(schema, emitted, monkeypatch):
    class FailingForDeletion(RecordingLambda):
        def invoke(self, **kwargs: Any) -> Dict[str, Any]:
            if kwargs["FunctionName"] == DELETION_ARN:
                raise RuntimeError("throttled")
            return super().invoke(**kwargs)

    hook = FailingForDeletion()
    monkeypatch.setattr(cep, "TRANSCRIPT_DELETION_FUNCTION_ARN", DELETION_ARN)
    monkeypatch.setattr(cep, "START_OF_CALL_LAMBDA_HOOK_FUNCTION_ARN", "arn:hook", raising=False)
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    monkeypatch.setattr(cep, "SETTINGS", {}, raising=False)
    run(
        cep.execute_process_event_api_mutation(
            message=dict(REJOINED_START),
            appsync_session=QueuedSession(schema, [ALREADY_EXISTS, ALLOWED, REOPENED]),
            agent_assist_args={},
            sentiment_analysis_args={},
        )
    )
    assert any(
        "could not tell the transcript deletion" in m for m in cep.LOGGER.at_level("EXCEPTION")
    )
    assert [i["FunctionName"] for i in hook.invocations] == ["arn:hook"]


def test_the_end_of_a_session_that_never_started_leaves_the_deletion_alone(
    schema, emitted, deletion_function, monkeypatch
):
    """The Virtual Participant was not admitted: no START for session 2 arrived,
    so the meeting is still ENDED from session 1, with its deletion scheduled."""
    session = QueuedSession(
        schema,
        [
            {"getCall": {"CallId": "call-1", "Status": "ENDED", "SessionStartedNumber": None}},
            {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
        ],
    )
    process_event(
        session, {"EventType": "END", "CallId": "call-1", "SessionNumber": 2}, monkeypatch
    )
    assert _deletion_payloads(deletion_function) == []
    assert metric_names.MEETINGS_ENDED not in emitted.counts


# ── a rejoined session that cannot reopen a meeting whose transcript is deleted ──
#
# A scheduled deletion that runs between the rejoin and the session's START makes
# startCallSession refuse. The relaunched Virtual Participant is then ended, and
# any segment that still arrives for the meeting is not written.

DELETED_AT = "2026-11-18T11:00:00+00:00"
REJOINED_START_WITH_VP = {**REJOINED_START, "VirtualParticipantId": "vp-1"}


def _refused_start(schema, meeting, vp_row, monkeypatch) -> QueuedSession:
    session = QueuedSession(
        schema,
        [
            ALREADY_EXISTS,
            ALLOWED,
            SESSION_REFUSED,
            {"getCall": {"CallId": "call-1", **meeting}},
            {"getVirtualParticipant": vp_row},
            {"endVirtualParticipant": {"id": "vp-1"}},
            {"updateVirtualParticipant": {"id": "vp-1"}},
        ],
    )
    process_start_with_hook(session, dict(REJOINED_START_WITH_VP), monkeypatch)
    return session


def test_a_session_refused_because_the_transcript_was_deleted_ends_its_virtual_participant(
    schema, emitted, monkeypatch
):
    session = _refused_start(
        schema,
        {"TranscriptDeletedAt": DELETED_AT},
        {"id": "vp-1", "CallId": "call-1", "sessionNumber": 2},
        monkeypatch,
    )
    assert mutation_inputs(session, "endVirtualParticipant") == [
        {"id": "vp-1", "endReason": cep.TRANSCRIPT_DELETED_END_REASON}
    ]
    assert mutation_inputs(session, "updateVirtualParticipant") == [
        {"id": "vp-1", "errorMessage": cep.TRANSCRIPT_DELETED_END_REASON}
    ]


def test_a_redelivered_start_of_a_live_meeting_ends_no_virtual_participant(
    schema, emitted, monkeypatch
):
    session = _refused_start(
        schema, {}, {"id": "vp-1", "CallId": "call-1", "sessionNumber": 2}, monkeypatch
    )
    assert mutation_inputs(session, "endVirtualParticipant") == []


@pytest.mark.parametrize(
    "vp_row",
    [
        {"id": "vp-1", "CallId": "another-call", "sessionNumber": 2},
        {"id": "vp-1", "CallId": "call-1", "sessionNumber": 3},
        None,
    ],
)
def test_only_the_virtual_participant_that_rejoined_as_this_session_is_ended(
    schema, emitted, vp_row, monkeypatch
):
    session = _refused_start(schema, {"TranscriptDeletedAt": DELETED_AT}, vp_row, monkeypatch)
    assert mutation_inputs(session, "endVirtualParticipant") == []


def test_a_segment_for_a_meeting_whose_transcript_was_deleted_is_not_written(
    schema, emitted, monkeypatch
):
    session = segment_session(schema, _meeting_record(TranscriptDeletedAt=DELETED_AT))
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)
    assert mutation_inputs(session, "addTranscriptSegment") == []
    assert mutation_inputs(session, "updateCallAggregation") == []
    assert metric_names.TRANSCRIPT_SEGMENTS_WRITTEN not in emitted.counts


def test_a_segment_for_a_meeting_with_its_transcript_is_written(schema, emitted, monkeypatch):
    session = segment_session(schema, _meeting_record())
    process_event(session, dict(SEGMENT_EVENT), monkeypatch)
    assert len(mutation_inputs(session, "addTranscriptSegment")) == 1


def test_a_late_end_of_the_first_session_leaves_a_rejoined_meeting_live(
    schema, emitted, deletion_function, monkeypatch
):
    """The Virtual Participant names session 1 in its END too, so this is told apart."""
    session = QueuedSession(
        schema,
        [{"getCall": {"CallId": "call-1", "Status": "STARTED", "SessionStartedNumber": 2}}],
    )
    process_event(
        session, {"EventType": "END", "CallId": "call-1", "SessionNumber": 1}, monkeypatch
    )
    assert mutation_inputs(session, "updateCallStatus") == []
    assert _deletion_payloads(deletion_function) == []


class EchoingTranscriptHook:
    """A transcript hook that hands each segment back unchanged, as a new dict."""

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls += 1
        return {"Payload": io.BytesIO(kwargs["Payload"].encode("utf-8"))}


def test_a_segment_of_a_deleted_transcript_is_dropped_with_a_transcript_hook_set(
    schema, emitted, monkeypatch
):
    """The hook's answer replaces the segment with a new dict; the duration
    update is still left out."""
    hook = EchoingTranscriptHook()
    session = segment_session(schema, _meeting_record(TranscriptDeletedAt=DELETED_AT))
    run_with(
        session,
        dict(SEGMENT_EVENT),
        monkeypatch,
        TRANSCRIPT_LAMBDA_HOOK_FUNCTION_ARN="arn:transcript-hook",
        LAMBDA_HOOK_CLIENT=hook,
    )
    assert hook.calls == 1, "the hook ran, so the segment is a dict of its own"
    assert mutation_inputs(session, "addTranscriptSegment") == []
    assert mutation_inputs(session, "updateCallAggregation") == []


# ── live guidance ────────────────────────────────────────────────────────────

GUIDANCE_ARN = "arn:aws:lambda:us-east-1:123456789012:function:stack-LiveGuidanceAnalyzer"


class RecordingScheduler:
    """EventBridge Scheduler: the follow-up schedules made."""

    def __init__(self) -> None:
        self.made: List[Dict[str, Any]] = []

    def create_schedule(self, **kwargs: Any) -> Dict[str, Any]:
        self.made.append(kwargs)
        return {"ScheduleArn": f"arn:aws:scheduler:::schedule/{kwargs['Name']}"}


FOLLOW_UP_GROUP = "stack-LivePassFollowUpScheduleGroup"
FOLLOW_UP_ROLE = "arn:aws:iam::123456789012:role/stack-LivePassFollowUpSchedulerRole"


@pytest.fixture
def follow_ups(monkeypatch) -> RecordingScheduler:
    scheduler = RecordingScheduler()
    monkeypatch.setattr(cep, "scheduler_client", lambda: scheduler)
    monkeypatch.setattr(cep, "FOLLOW_UP_SCHEDULE_GROUP", FOLLOW_UP_GROUP)
    monkeypatch.setattr(cep, "FOLLOW_UP_SCHEDULER_ROLE_ARN", FOLLOW_UP_ROLE)
    return scheduler


def _follow_ups(scheduler: RecordingScheduler, function_arn: str) -> List[Dict[str, Any]]:
    return [
        json.loads(m["Target"]["Input"])
        for m in scheduler.made
        if m["Target"]["Arn"] == function_arn
    ]


@pytest.fixture
def guidance_hook(monkeypatch, follow_ups) -> RecordingLambda:
    hook = RecordingLambda()
    monkeypatch.setattr(cep, "LIVE_GUIDANCE_ANALYZER_ARN", GUIDANCE_ARN)
    monkeypatch.setattr(cep, "GUIDANCE_RUN_QUEUED", {})
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    monkeypatch.setattr(cep, "live_guidance_settings", lambda: (False, 90.0, True))
    monkeypatch.setattr(cep, "live_guidance_min_segments", lambda: 2)
    return hook


def _guided(schema: Any, enabled: Any = True) -> QueuedSession:
    meeting = {"CallId": "call-1", "Status": "STARTED"}
    if enabled is not None:
        meeting["GuidanceEnabled"] = enabled
    return QueuedSession(
        schema,
        [
            {"getCall": meeting},
            SENTIMENT_RESPONSES["populated"],
            {"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "s1"}},
        ],
    )


def _guidance_runs(hook: RecordingLambda) -> List[Dict[str, Any]]:
    return [
        json.loads(invocation["Payload"])
        for invocation in hook.invocations
        if invocation["FunctionName"] == GUIDANCE_ARN
    ]


def test_a_meeting_with_guidance_on_queues_a_run_at_most_every_interval(
    schema, emitted, guidance_hook, follow_ups, monkeypatch
):
    """With two segments a run: the first segment alone queues no run, but a follow-up."""
    now = {"t": 0.0}
    monkeypatch.setattr(cep.time, "monotonic", lambda: now["t"])
    for at, end in ((1000.0, 10.0), (1030.0, 20.0), (1095.0, 30.0), (1125.0, 40.0)):
        now["t"] = at
        process_event(_guided(schema), _segment(end), monkeypatch)
    assert _guidance_runs(guidance_hook) == [
        {"CallId": "call-1", "Trigger": "auto"},
        {"CallId": "call-1", "Trigger": "auto"},
    ]
    assert all(i["InvocationType"] == "Event" for i in guidance_hook.invocations)
    # At 1000 and 1095, each run an interval later unless a run comes first.
    assert _follow_ups(follow_ups, GUIDANCE_ARN) == [
        {"CallId": "call-1", "Trigger": "pause"},
        {"CallId": "call-1", "Trigger": "pause"},
    ]
    assert {m["GroupName"] for m in follow_ups.made} == {FOLLOW_UP_GROUP}
    assert {m["Target"]["RoleArn"] for m in follow_ups.made} == {FOLLOW_UP_ROLE}


def test_a_failure_to_queue_a_follow_up_does_not_fail_the_segment(
    schema, emitted, guidance_hook, follow_ups, monkeypatch
):
    def refuse(**_kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("throttled")

    monkeypatch.setattr(follow_ups, "create_schedule", refuse)
    process_event(_guided(schema), _segment(10.0), monkeypatch)
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 1


def test_no_follow_up_is_made_without_its_schedule_group(
    schema, emitted, guidance_hook, follow_ups, monkeypatch
):
    monkeypatch.setattr(cep, "FOLLOW_UP_SCHEDULE_GROUP", "")
    process_event(_guided(schema), _segment(10.0), monkeypatch)
    assert follow_ups.made == []


def test_a_follow_up_runs_once_an_interval_from_now_and_deletes_itself():
    from datetime import datetime, timezone  # noqa: PLC0415

    now = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
    schedule = cep.follow_up_schedule(GUIDANCE_ARN, "Sprint 42 planning", now, 90.0)
    assert schedule["ScheduleExpression"] == "at(2026-11-29T10:01:35)"
    # Never early: a fraction of a second rounds up.
    later = cep.follow_up_schedule(GUIDANCE_ARN, "m", now.replace(microsecond=400000), 90.0)
    assert later["ScheduleExpression"] == "at(2026-11-29T10:01:36)"
    assert schedule["ScheduleExpressionTimezone"] == "UTC"
    assert schedule["ActionAfterCompletion"] == "DELETE"
    assert schedule["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert schedule["Target"]["RetryPolicy"]["MaximumRetryAttempts"] == 0
    assert json.loads(schedule["Target"]["Input"]) == {
        "CallId": "Sprint 42 planning",
        "Trigger": "pause",
    }
    # A schedule name: at most 64 of [0-9a-zA-Z-_.], one per pass, meeting and second.
    name = schedule["Name"]
    assert len(name) <= 64 and all(c.isalnum() or c in "-_." for c in name)
    assert cep.follow_up_schedule(WHITEBOARDS_ARN, "Sprint 42 planning", now, 90.0)["Name"] != name
    assert cep.follow_up_schedule(GUIDANCE_ARN, "Other meeting", now, 90.0)["Name"] != name


def test_a_follow_up_made_twice_for_the_same_moment_is_one(
    schema, emitted, guidance_hook, follow_ups, monkeypatch
):
    from botocore.exceptions import ClientError  # noqa: PLC0415

    def conflict(**_kwargs: Any) -> Dict[str, Any]:
        raise ClientError({"Error": {"Code": "ConflictException"}}, "CreateSchedule")

    monkeypatch.setattr(follow_ups, "create_schedule", conflict)
    cep.queue_follow_up(GUIDANCE_ARN, "call-1", 90.0)


class GateTable:
    """DynamoDB: the meetings' shared gate rows, with update_item's conditions."""

    def __init__(self) -> None:
        self.rows: Dict[Any, Dict[str, Any]] = {}
        self.fail: Any = None

    def update_item(self, **kwargs: Any) -> Dict[str, Any]:
        if self.fail:
            raise self.fail
        from botocore.exceptions import ClientError  # noqa: PLC0415

        key = (kwargs["Key"]["PK"]["S"], kwargs["Key"]["SK"]["S"])
        row = self.rows.setdefault(key, {})
        values = {k: float(v["N"]) for k, v in kwargs["ExpressionAttributeValues"].items()}
        condition = kwargs.get("ConditionExpression")
        held = {
            None: True,
            "attribute_not_exists(QueuedAt)": "QueuedAt" not in row,
            "QueuedAt = :queued": row.get("QueuedAt") == values.get(":queued"),
            "attribute_not_exists(FollowUpAt)": "FollowUpAt" not in row,
            "FollowUpAt = :was": row.get("FollowUpAt") == values.get(":was"),
        }[condition]
        if not held:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        update = kwargs["UpdateExpression"]
        if "ADD Seen" in update:
            row["Seen"] = row.get("Seen", 0) + 1
            row["ExpiresAfter"] = values[":ttl"]
        if "QueuedAt = :now" in update:
            row["QueuedAt"] = values[":now"]
            row.pop("FollowUpAt", None)
        if "FollowUpAt = :at" in update:
            row["FollowUpAt"] = values[":at"]
        return {"Attributes": {k: {"N": repr(v)} for k, v in row.items()}}


@pytest.fixture
def gate_table(monkeypatch) -> GateTable:
    table = GateTable()
    monkeypatch.setattr(cep, "LIVE_PASS_GATE_TABLE_NAME", "stack-EventSourcingTable")
    monkeypatch.setattr(cep, "gate_client", lambda: table)
    return table


def test_segments_processed_in_different_environments_queue_the_first_run_together(
    schema, emitted, guidance_hook, follow_ups, gate_table, monkeypatch
):
    """The shared gate row counts every environment's segments: two here, then one there."""
    now = {"t": 1000.0}
    monkeypatch.setattr(cep.time, "time", lambda: now["t"])
    process_event(_guided(schema), _segment(10.0), monkeypatch)
    # Another environment: its own gate has seen nothing of the meeting.
    monkeypatch.setattr(cep, "GUIDANCE_RUN_QUEUED", {})
    now["t"] = 1020.0
    process_event(_guided(schema), _segment(20.0), monkeypatch)
    assert _guidance_runs(guidance_hook) == [{"CallId": "call-1", "Trigger": "auto"}]
    assert _follow_ups(follow_ups, GUIDANCE_ARN) == [{"CallId": "call-1", "Trigger": "pause"}]
    row = gate_table.rows[("gd#call-1", "gate")]
    assert row["Seen"] == 2 and row["QueuedAt"] == 1020.0
    # Two days on: the segment's own expiry, the transcript's, is later.
    assert row["ExpiresAfter"] == 1020 + cep.LIVE_PASS_GATE_TTL_SECONDS
    assert "FollowUpAt" not in row


def test_a_run_is_invoked_once_the_batch_that_made_up_the_number_is_stored(
    schema, emitted, guidance_hook, follow_ups, monkeypatch
):
    """The run reads the table: it is invoked after the batch's segments are written."""
    monkeypatch.setattr(cep, "live_guidance_min_segments", lambda: 1)
    for end in (10.0, 20.0):
        run(
            cep.execute_process_event_api_mutation(
                message=_segment(end),
                appsync_session=_guided(schema),
                agent_assist_args={},
                sentiment_analysis_args={},
            )
        )
        monkeypatch.setattr(cep, "GUIDANCE_RUN_QUEUED", {})
    assert _guidance_runs(guidance_hook) == []
    # One run for the meeting, however many of the batch's segments queued it.
    assert cep.queue_pending_live_runs() == 1
    assert _guidance_runs(guidance_hook) == [{"CallId": "call-1", "Trigger": "auto"}]
    assert cep.queue_pending_live_runs() == 0


def test_a_run_another_environment_queued_first_is_not_queued_again(
    schema, emitted, guidance_hook, follow_ups, gate_table, monkeypatch
):
    monkeypatch.setattr(cep.time, "time", lambda: 1000.0)
    gate_table.rows[("gd#call-1", "gate")] = {"Seen": 1, "QueuedAt": 900.0, "FollowUpAt": 1090.0}
    original = gate_table.update_item

    def raced(**kwargs: Any) -> Dict[str, Any]:
        answer = original(**kwargs)
        if "ADD Seen" in kwargs["UpdateExpression"]:
            gate_table.rows[("gd#call-1", "gate")]["QueuedAt"] = 999.0
        return answer

    monkeypatch.setattr(gate_table, "update_item", raced)
    process_event(_guided(schema), _segment(10.0), monkeypatch)
    assert _guidance_runs(guidance_hook) == []


def test_a_gate_row_that_cannot_be_written_gates_in_this_environment(
    schema, emitted, guidance_hook, follow_ups, gate_table, monkeypatch
):
    gate_table.fail = RuntimeError("throttled")
    for end in (10.0, 20.0):
        process_event(_guided(schema), _segment(end), monkeypatch)
    assert _guidance_runs(guidance_hook) == [{"CallId": "call-1", "Trigger": "auto"}]
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 2


@pytest.mark.parametrize("enabled", [False, None])
def test_with_guidance_off_no_run_is_queued(schema, emitted, guidance_hook, monkeypatch, enabled):
    process_event(_guided(schema, enabled), _segment(10.0), monkeypatch)
    assert _guidance_runs(guidance_hook) == []


def test_a_partial_segment_queues_no_guidance_run(schema, emitted, guidance_hook, monkeypatch):
    process_event(_guided(schema), _segment(10.0, partial=True), monkeypatch)
    assert _guidance_runs(guidance_hook) == []


def test_guidance_turned_off_for_the_deployment_queues_no_run(
    schema, emitted, guidance_hook, monkeypatch
):
    monkeypatch.setattr(cep, "live_guidance_settings", lambda: (False, 90.0, False))
    process_event(_guided(schema), _segment(10.0), monkeypatch)
    assert _guidance_runs(guidance_hook) == []


def test_a_failure_to_queue_a_guidance_run_does_not_fail_the_segment(
    schema, emitted, guidance_hook, monkeypatch
):
    def refuse(**_kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("throttled")

    monkeypatch.setattr(guidance_hook, "invoke", refuse)
    process_event(_guided(schema), _segment(10.0), monkeypatch)
    assert emitted.counts.get(metric_names.TRANSCRIPT_SEGMENTS_WRITTEN) == 1


@pytest.mark.parametrize(
    "settings, event_value, expected",
    [
        ((False, 90.0, True), None, "GuidanceEnabled: false"),
        ((True, 90.0, True), None, "GuidanceEnabled: true"),
        ((True, 90.0, False), None, "GuidanceEnabled: false"),
        ((False, 90.0, True), True, "GuidanceEnabled: true"),
        ((True, 90.0, True), False, "GuidanceEnabled: false"),
    ],
)
def test_a_new_meeting_gets_its_guidance_choice_else_the_deployments(
    schema, emitted, monkeypatch, settings, event_value, expected
):
    monkeypatch.setattr(cep, "live_guidance_settings", lambda: settings)
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    event = {"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"}
    if event_value is not None:
        event["GuidanceEnabled"] = event_value
    process_event(session, event, monkeypatch)
    assert expected in print_ast(session.queries[0])


# ── the whiteboards' assistant ───────────────────────────────────────────────

WHITEBOARDS_ARN = "arn:aws:lambda:us-east-1:123456789012:function:stack-MeetingWhiteboards"


@pytest.fixture
def whiteboards_hook(monkeypatch, follow_ups) -> RecordingLambda:
    hook = RecordingLambda()
    monkeypatch.setattr(cep, "MEETING_WHITEBOARDS_ARN", WHITEBOARDS_ARN)
    monkeypatch.setattr(cep, "WHITEBOARD_RUN_QUEUED", {})
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    monkeypatch.setattr(cep, "meeting_whiteboards_settings", lambda: (False, 180.0, True))
    needed = {"playbook": None}

    def min_segments(has_playbook: bool) -> int:
        needed["playbook"] = has_playbook
        return 1

    monkeypatch.setattr(cep, "meeting_whiteboards_min_segments", min_segments)
    hook.needed = needed
    return hook


def _with_whiteboards(schema: Any, enabled: Any = True, playbook: Any = None) -> QueuedSession:
    meeting = {"CallId": "call-1", "Status": "STARTED"}
    if enabled is not None:
        meeting["WhiteboardsEnabled"] = enabled
    if playbook is not None:
        meeting["Playbook"] = playbook
    return QueuedSession(
        schema,
        [
            {"getCall": meeting},
            SENTIMENT_RESPONSES["populated"],
            {"addTranscriptSegment": {"CallId": "call-1", "SegmentId": "s1"}},
        ],
    )


def _whiteboard_runs(hook: RecordingLambda) -> List[Dict[str, Any]]:
    return [
        json.loads(invocation["Payload"])
        for invocation in hook.invocations
        if invocation["FunctionName"] == WHITEBOARDS_ARN
    ]


def test_a_meeting_with_whiteboards_on_queues_a_run_at_most_every_interval(
    schema, emitted, whiteboards_hook, follow_ups, monkeypatch
):
    now = {"t": 0.0}
    monkeypatch.setattr(cep.time, "monotonic", lambda: now["t"])
    for at, end in ((1000.0, 10.0), (1100.0, 20.0), (1185.0, 30.0)):
        now["t"] = at
        process_event(_with_whiteboards(schema), _segment(end), monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == [
        {"CallId": "call-1", "Trigger": "auto"},
        {"CallId": "call-1", "Trigger": "auto"},
    ]
    assert all(i["InvocationType"] == "Event" for i in whiteboards_hook.invocations)
    assert _follow_ups(follow_ups, WHITEBOARDS_ARN) == [{"CallId": "call-1", "Trigger": "pause"}]
    assert whiteboards_hook.needed["playbook"] is False


def test_whiteboard_runs_are_gated_on_their_own_row(
    schema, emitted, whiteboards_hook, follow_ups, gate_table, monkeypatch
):
    monkeypatch.setattr(cep.time, "time", lambda: 1000.0)
    process_event(_with_whiteboards(schema), _segment(10.0), monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == [{"CallId": "call-1", "Trigger": "auto"}]
    assert list(gate_table.rows) == [("wb#call-1", "gate")]


def test_a_gate_row_never_outlives_the_transcript_it_counts(gate_table, monkeypatch):
    monkeypatch.setattr(cep.time, "time", lambda: 1000.0)
    assert cep.shared_live_run_gate("gd#", "call-1", 90.0, 10, expires=5000)[1] == 90.0
    assert gate_table.rows[("gd#call-1", "gate")]["ExpiresAfter"] == 5000


def test_a_playbook_meeting_s_whiteboards_need_its_early_segments(
    schema, emitted, whiteboards_hook, monkeypatch
):
    process_event(
        _with_whiteboards(schema, playbook={"SkillId": "sprint-planning"}),
        _segment(10.0),
        monkeypatch,
    )
    assert whiteboards_hook.needed["playbook"] is True


def test_the_segments_a_whiteboard_run_needs_are_fewer_for_a_playbook(monkeypatch):
    monkeypatch.setattr(cep, "read_setting", lambda *_a, **_k: {"minNewSegments": 15})
    assert cep.meeting_whiteboards_min_segments(False) == 15
    assert cep.meeting_whiteboards_min_segments(True) == 5
    monkeypatch.setattr(cep, "read_setting", lambda *_a, **_k: {"minNewSegments": 3})
    assert cep.meeting_whiteboards_min_segments(True) == 3


def test_the_whiteboard_gate_waits_less_for_a_playbook_meeting_s_first_runs_only():
    assert cep.whiteboard_interval(180.0, False) == 180.0
    assert cep.whiteboard_interval(180.0, True) == 45
    assert cep.whiteboard_interval(180.0, True, 2) == 45
    assert cep.whiteboard_interval(180.0, True, 3) == 180.0
    assert cep.whiteboard_interval(30.0, True) == 30.0


def test_the_gate_s_early_runs_match_the_whiteboards_function():
    """The processor's gate and meeting_whiteboards agree on the early runs."""
    source = (
        Path(__file__).resolve().parent.parent / "meeting_whiteboards" / "index.py"
    ).read_text(encoding="utf-8")
    interval = re.search(r"^PLAYBOOK_EARLY_RUN_INTERVAL_SECONDS = (\d+)$", source, re.M)
    runs = re.search(r"^PLAYBOOK_EARLY_RUNS = (\d+)$", source, re.M)
    assert interval and runs
    import pure  # noqa: PLC0415 - the AWS-free half, beside this module

    assert int(interval.group(1)) == pure.WHITEBOARD_PLAYBOOK_INTERVAL_SECONDS
    assert int(runs.group(1)) == pure.WHITEBOARD_PLAYBOOK_EARLY_RUNS


@pytest.mark.parametrize("runs_counted, queued", [(1, True), (3, False)])
def test_the_shared_gate_queues_a_playbook_meeting_s_run_sooner_only_for_its_first_runs(
    schema, emitted, whiteboards_hook, follow_ups, gate_table, monkeypatch, runs_counted, queued
):
    now = {"t": 1000.0}
    monkeypatch.setattr(cep.time, "time", lambda: now["t"])
    # The last run began 50 s ago and read every segment but the ones below.
    gate_table.rows[("wb#call-1", "gate")] = {
        "Seen": 20.0,
        "ReadSeen": 20.0,
        "RunAt": 950.0,
        "RunsCounted": float(runs_counted),
    }
    for end in range(1, 7):
        process_event(
            _with_whiteboards(schema, playbook={"SkillId": "sprint-planning"}),
            _segment(float(end)),
            monkeypatch,
        )
    assert (len(_whiteboard_runs(whiteboards_hook)) >= 1) is queued


@pytest.mark.parametrize("runs_counted, delay", [(1, 45), (3, 180.0)])
def test_a_playbook_meeting_s_follow_up_waits_the_interval_its_shared_gate_used(
    schema, emitted, whiteboards_hook, gate_table, monkeypatch, runs_counted, delay
):
    now = {"t": 1000.0}
    monkeypatch.setattr(cep.time, "time", lambda: now["t"])
    queued: List[float] = []
    monkeypatch.setattr(
        cep, "queue_follow_up", lambda arn, call_id, seconds: queued.append(seconds)
    )
    # The last run began 10 s ago, within either interval, and read every
    # segment before this one, so the segment queues a follow-up, not a run.
    gate_table.rows[("wb#call-1", "gate")] = {
        "Seen": 20.0,
        "ReadSeen": 20.0,
        "RunAt": 990.0,
        "RunsCounted": float(runs_counted),
    }
    process_event(
        _with_whiteboards(schema, playbook={"SkillId": "sprint-planning"}),
        _segment(1.0),
        monkeypatch,
    )
    assert _whiteboard_runs(whiteboards_hook) == []
    assert queued == [delay]
    assert gate_table.rows[("wb#call-1", "gate")]["FollowUpAt"] == 1000.0 + delay


def test_a_playbook_meeting_queues_its_next_whiteboard_run_sooner(
    schema, emitted, whiteboards_hook, follow_ups, monkeypatch
):
    now = {"t": 0.0}
    monkeypatch.setattr(cep.time, "monotonic", lambda: now["t"])
    for at, end in ((1000.0, 10.0), (1050.0, 20.0)):
        now["t"] = at
        process_event(
            _with_whiteboards(schema, playbook={"SkillId": "sprint-planning"}),
            _segment(end),
            monkeypatch,
        )
    assert len(_whiteboard_runs(whiteboards_hook)) == 2


@pytest.mark.parametrize("enabled", [False, None])
def test_with_whiteboards_off_no_run_is_queued_for_a_segment(
    schema, emitted, whiteboards_hook, monkeypatch, enabled
):
    process_event(_with_whiteboards(schema, enabled), _segment(10.0), monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == []


def test_a_partial_segment_queues_no_whiteboard_run(schema, emitted, whiteboards_hook, monkeypatch):
    process_event(_with_whiteboards(schema), _segment(10.0, partial=True), monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == []


def test_whiteboards_turned_off_for_the_deployment_queue_no_run(
    schema, emitted, whiteboards_hook, monkeypatch
):
    monkeypatch.setattr(cep, "meeting_whiteboards_settings", lambda: (False, 180.0, False))
    process_event(_with_whiteboards(schema), _segment(10.0), monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == []


def test_a_meeting_that_ends_queues_live_guidances_run_at_the_end_once(
    schema, emitted, guidance_hook, monkeypatch
):
    for status in ("STARTED", "ENDED"):
        session = QueuedSession(
            schema,
            [
                {"getCall": {"CallId": "call-1", "Status": status}},
                {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
            ],
        )
        process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert _guidance_runs(guidance_hook) == [{"CallId": "call-1", "Trigger": "meeting-ended"}]
    assert all(i["InvocationType"] == "Event" for i in guidance_hook.invocations)


def test_a_meeting_that_ends_queues_the_last_whiteboard_run_once(
    schema, emitted, whiteboards_hook, monkeypatch
):
    for status in ("STARTED", "ENDED"):
        session = QueuedSession(
            schema,
            [
                {"getCall": {"CallId": "call-1", "Status": status, "WhiteboardsEnabled": True}},
                {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
            ],
        )
        process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == [{"CallId": "call-1", "Trigger": "final"}]
    assert "WhiteboardsEnabled" in print_ast(session.queries[0])


@pytest.mark.parametrize("enabled", [False, None])
def test_a_meeting_with_whiteboards_off_queues_no_whiteboard_run_at_its_end(
    schema, emitted, whiteboards_hook, monkeypatch, enabled
):
    meeting = {"CallId": "call-1", "Status": "STARTED"}
    if enabled is not None:
        meeting["WhiteboardsEnabled"] = enabled
    session = QueuedSession(
        schema,
        [{"getCall": meeting}, {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}}],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == []


def test_a_meeting_that_could_not_be_read_at_its_end_still_queues_the_whiteboard_run(
    schema, emitted, whiteboards_hook, monkeypatch
):
    session = QueuedSession(
        schema,
        [{"getCall": None}, {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}}],
    )
    process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)
    assert _whiteboard_runs(whiteboards_hook) == [{"CallId": "call-1", "Trigger": "final"}]


# ── custom vocabulary suggestions ───────────────────────────────────────────

VOCABULARY_FUNCTION = "stack-VocabularySuggestions"


@pytest.fixture
def vocabulary_hook(monkeypatch) -> RecordingLambda:
    hook = RecordingLambda()
    monkeypatch.setattr(cep, "VOCABULARY_SUGGESTIONS_ARN", VOCABULARY_FUNCTION)
    monkeypatch.setattr(cep, "LAMBDA_HOOK_CLIENT", hook, raising=False)
    return hook


def _vocabulary_passes(hook: RecordingLambda) -> List[Dict[str, Any]]:
    return [
        json.loads(invocation["Payload"])
        for invocation in hook.invocations
        if invocation["FunctionName"] == VOCABULARY_FUNCTION
    ]


def _end_twice(schema: Any, monkeypatch) -> None:
    for status in ("STARTED", "ENDED"):
        session = QueuedSession(
            schema,
            [
                {"getCall": {"CallId": "call-1", "Status": status}},
                {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}},
            ],
        )
        process_event(session, {"EventType": "END", "CallId": "call-1"}, monkeypatch)


def test_a_meeting_that_ends_queues_one_vocabulary_pass_while_the_setting_is_on(
    schema, emitted, vocabulary_hook, monkeypatch
):
    monkeypatch.setattr(cep, "vocabulary_suggestions_on", lambda: True)
    _end_twice(schema, monkeypatch)
    assert _vocabulary_passes(vocabulary_hook) == [{"CallId": "call-1", "Trigger": "meeting-end"}]
    assert all(i["InvocationType"] == "Event" for i in vocabulary_hook.invocations)


def test_no_vocabulary_pass_is_queued_while_the_setting_is_off(
    schema, emitted, vocabulary_hook, monkeypatch
):
    monkeypatch.setattr(cep, "vocabulary_suggestions_on", lambda: False)
    _end_twice(schema, monkeypatch)
    assert _vocabulary_passes(vocabulary_hook) == []


@pytest.mark.parametrize("saved, expected", [({"vocabularySuggestions": True}, True), ({}, False)])
def test_the_vocabulary_setting_is_read_from_the_transcription_section(
    monkeypatch, saved, expected
):
    reads = []

    def read_setting(section, setting, default=None, **_kwargs):
        reads.append((section, setting))
        return saved.get(setting, default)

    monkeypatch.setattr(cep, "read_setting", read_setting)
    assert cep.vocabulary_suggestions_on() is expected
    assert reads == [("transcription", "vocabularySuggestions")]


def test_a_vocabulary_setting_that_cannot_be_read_is_off(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("table unreachable")

    monkeypatch.setattr(cep, "read_setting", broken)
    assert cep.vocabulary_suggestions_on() is False


@pytest.mark.parametrize(
    "settings, event_value, expected",
    [
        ((False, 180.0, True), None, "WhiteboardsEnabled: false"),
        ((True, 180.0, True), None, "WhiteboardsEnabled: true"),
        ((True, 180.0, False), None, "WhiteboardsEnabled: false"),
        ((False, 180.0, True), True, "WhiteboardsEnabled: true"),
        ((True, 180.0, True), False, "WhiteboardsEnabled: false"),
    ],
)
def test_a_new_meeting_gets_its_whiteboards_choice_else_the_deployments(
    schema, emitted, monkeypatch, settings, event_value, expected
):
    monkeypatch.setattr(cep, "meeting_whiteboards_settings", lambda: settings)
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    event = {"EventType": "START", "CallId": "call-1", "AgentId": "someone@example.com"}
    if event_value is not None:
        event["WhiteboardsEnabled"] = event_value
    process_event(session, event, monkeypatch)
    assert expected in print_ast(session.queries[0])


def test_a_start_event_with_an_empty_participant_list_creates_the_meeting_with_an_empty_list(
    schema, emitted, monkeypatch
):
    """A Virtual Participant started with no one on its list sends an empty list:
    the meeting is created, with an empty list rather than none at all."""
    created = {"createCall": {"CallId": "call-1", "Owner": "someone@example.com"}}
    session = FakeSession(schema, created)
    process_event(
        session,
        {
            "EventType": "START",
            "CallId": "call-1",
            "AgentId": "someone@example.com",
            "Participants": [],
        },
        monkeypatch,
    )
    sent = print_ast(session.queries[0])
    assert "Participants: []" in sent
    assert emitted.counts.get(metric_names.MEETINGS_STARTED) == 1


def test_an_end_with_a_failure_reason_stores_it_with_the_ended_status(schema):
    """An uploaded meeting that could not be transcribed is ended with its reason:
    the END's FailureReason reaches updateCallStatus, and the write selects it so
    onUpdateCall delivers it to a meeting page that is open."""
    reason = "Amazon Transcribe could not transcribe the file."
    session = FakeSession(schema, {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}})
    message = {
        "EventType": "END",
        "CallId": "call-1",
        "AgentId": "someone@example.com",
        "CustomerPhoneNumber": "Other Participant",
        "FailureReason": reason,
    }
    run(cep.execute_update_call_status_mutation(message=message, appsync_session=session))
    sent = print_ast(session.queries[0])
    assert f'FailureReason: "{reason}"' in sent
    assert "Status: ENDED" in sent
    # Written in the input, and selected in the response.
    assert sent.count("FailureReason") == 2


def test_an_end_without_a_failure_reason_writes_none(schema):
    session = FakeSession(schema, {"updateCallStatus": {"CallId": "call-1", "Status": "ENDED"}})
    message = {"EventType": "END", "CallId": "call-1", "AgentId": "someone@example.com"}
    run(cep.execute_update_call_status_mutation(message=message, appsync_session=session))
    assert "FailureReason:" not in print_ast(session.queries[0])


def test_a_follow_up_for_a_function_given_by_name_targets_its_arn(follow_ups, monkeypatch):
    # The stack gives the invoked functions by name; the scheduler takes an ARN.
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    cep.queue_follow_up("stack-LiveGuidanceAnalyzer", "Sprint 42 planning", 90.0)
    assert [m["Target"]["Arn"] for m in follow_ups.made] == [GUIDANCE_ARN]
    # An ARN is used as it is; a name with no Region to place it makes none.
    assert cep.lambda_target_arn(GUIDANCE_ARN) == GUIDANCE_ARN
    monkeypatch.delenv("AWS_REGION")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    assert cep.lambda_target_arn("stack-LiveGuidanceAnalyzer") == ""
