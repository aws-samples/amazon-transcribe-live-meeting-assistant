# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The metrics LMA publishes, as data rather than as scattered string literals.

This module is the single source of truth for the metric names, and it is
imported by three different readers:

* ``metrics_utils.emf``, which refuses to emit a name that is not listed here,
  so a typo at a call site fails in the emitter rather than creating a second,
  near-identical series nobody is watching;
* the Lambda functions that emit, which name a metric by its constant;
* a static gate under ``lma-ai-stack/test/`` which checks every entry against
  the dashboard and the alarms in ``lma-main.yaml``.

It therefore imports nothing outside the standard library — see the package
docstring for why that constraint exists.

The metrics the WebSocket transcriber and the Virtual Participant emit are
listed here too, even though nothing in Python emits them. They belong in the
same catalogue because they share the namespace and because the gate that
checks a metric reaches a widget should not have a hole in it wherever the
emitter happens to be TypeScript. The transcriber's own copy of its names lives
in ``lma-websocket-transcriber-stack/source/app/src/metrics/catalogue.ts``, the
Virtual Participant's in
``lma-virtual-participant-stack/backend/src/metrics-catalogue.ts``, and a gate
asserts each agrees with this one.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

# The environment variable every emitter reads to learn its namespace, and the
# name the templates set. Deliberately one name across both languages and every
# component: the namespace is how a dashboard, an alarm and (later) an operator
# asking "what is this stack doing" all find the same series, and a second name
# for it is the start of two half-populated namespaces.
NAMESPACE_ENV_VAR = "METRIC_NAMESPACE"

# The unit strings CloudWatch accepts. Spelled out so a typo in the catalogue
# fails a unit test rather than being rejected per-record at ingestion time,
# where the only symptom is a series that never appears.
CLOUDWATCH_UNITS = frozenset(
    {
        "Seconds",
        "Microseconds",
        "Milliseconds",
        "Bytes",
        "Kilobytes",
        "Megabytes",
        "Gigabytes",
        "Terabytes",
        "Bits",
        "Kilobits",
        "Megabits",
        "Gigabits",
        "Terabits",
        "Percent",
        "Count",
        "Bytes/Second",
        "Kilobytes/Second",
        "Megabytes/Second",
        "Gigabytes/Second",
        "Terabytes/Second",
        "Bits/Second",
        "Kilobits/Second",
        "Megabits/Second",
        "Gigabits/Second",
        "Terabits/Second",
        "Count/Second",
        "None",
    }
)


class Component(str, Enum):
    """Which part of the solution publishes a metric.

    Not a metric dimension — it is how the catalogue records where to look for
    the emitting code, and it lets the gate report a missing widget against the
    component whose author has to fix it.
    """

    CALL_EVENT_PROCESSOR = "call-event-processor"
    #: The meeting lifecycle events (docs/meeting-events.md). Published through
    #: ``lma_events`` in the configuration layer, by the call event processor,
    #: the summary regenerator and the Virtual Participant status publisher.
    MEETING_EVENTS = "meeting-events"
    WEBSOCKET_TRANSCRIBER = "websocket-transcriber"
    VIRTUAL_PARTICIPANT = "virtual-participant"
    #: The realtime publisher of the LMA REST API (``lma_realtime`` in the
    #: configuration layer), run by the API dispatcher.
    REALTIME_PUBLISHER = "realtime-publisher"
    #: The Lambda authorizer of the LMA REST API and realtime WebSocket API
    #: (``api_authorizer``).
    API_AUTHORIZER = "api-authorizer"
    #: The backend API functions the WebSocket transcriber and the Virtual
    #: Participant invoke (``api_dispatcher``'s ``backend_handler``).
    BACKEND_API = "backend-api"


@dataclass(frozen=True)
class MetricDefinition:
    """One metric name, with everything the gates need to check it."""

    name: str
    unit: str
    component: Component
    #: True when the condition this metric records is one the code otherwise
    #: swallows: an exception that is caught and logged, or a path that reports
    #: success having done nothing. Those are the metrics that must have an
    #: alarm and not merely a widget, because the number is the only notice
    #: anybody gets. The gate enforces it.
    records_swallowed_failure: bool
    #: What the number means, in a sentence an operator can act on.
    #:
    #: A reference note for whoever is looking at this file, and nothing reads
    #: it at runtime. `docs/monitoring.md` and the dashboard widget titles are
    #: written by hand and gated separately -- the metric table against the
    #: catalogue's names and units, the widget titles not at all -- so this
    #: field is not where either comes from and cannot be relied on to keep
    #: them honest. Keep it in line with the docs by reading both.
    meaning: str


# ── meeting lifecycle ───────────────────────────────────────────────────────
#
# One group answering one question: a meeting was asked for — did a transcript
# come out of it, how long did that take, and did anything get dropped on the
# way? The counts come from the Call Event Processor, which is the system of
# record for a meeting and sees every source including uploads. The latency and
# the session counts come from the WebSocket transcriber, which is the only
# place that holds per-meeting state for a live audio session and can therefore
# tell a meeting's first transcript segment from its hundredth.

MEETINGS_STARTED = "MeetingsStarted"
MEETINGS_ENDED = "MeetingsEnded"
TRANSCRIPT_SEGMENTS_WRITTEN = "TranscriptSegmentsWritten"
TRANSCRIPT_SEGMENT_WRITE_FAILED = "TranscriptSegmentWriteFailed"
STREAMING_SESSIONS_STARTED = "StreamingSessionsStarted"
TIME_TO_FIRST_TRANSCRIPT_SEGMENT_MS = "TimeToFirstTranscriptSegmentMs"
STREAMING_SESSIONS_WITHOUT_TRANSCRIPT = "StreamingSessionsWithoutTranscript"
STREAMING_STARTS_NOT_CHECKED = "StreamingStartsNotChecked"
SCREEN_VIDEO_STREAMS_WITHHELD = "ScreenVideoStreamsWithheld"

# ── voice assistant capacity ────────────────────────────────────────────────
#
# Amazon Bedrock allows an account a fixed number of concurrent Nova Sonic
# streams per region, and every Virtual Participant's voice assistant in the
# account and region shares it. The VP degrades when it is refused one, so the
# refusals are counted where they happen.

NOVA_SONIC_STREAMS_THROTTLED = "NovaSonicStreamsThrottled"

# ── meeting lifecycle events ────────────────────────────────────────────────
#
# Whether the events on the stack's meeting event bus are getting there. A
# publish that fails is logged and dropped rather than failing the meeting, so
# the failure count is the only notice of it. The names are spelled out again in
# ``lma_events`` (configuration layer), which cannot import this module; a gate
# asserts they agree.

MEETING_EVENTS_PUBLISHED = "MeetingEventsPublished"
MEETING_EVENTS_PUBLISH_FAILED = "MeetingEventsPublishFailed"

# ── realtime delivery ───────────────────────────────────────────────────────
#
# Whether the LMA REST API's results reach their WebSocket subscribers live.
# Publishing never fails the write before it: a result that is not sent (the
# time budget ran out, the subscriptions could not be read) or a subscription
# that could not be closed after a sharing change is logged and counted. The
# name is spelled out again in ``lma_realtime.publisher`` (configuration
# layer), which cannot import this module; a gate asserts they agree.

REALTIME_PUBLISH_FAILURES = "RealtimePublishFailures"

# ── API access ──────────────────────────────────────────────────────────────
#
# Requests and connections the LMA API's authorizer refused, as a total and per
# reason code (the Reason dimension, a fixed set). Expired tokens are routine;
# a rise in the other reasons is worth a look. The name is spelled out again in
# ``api_authorizer``, which cannot import this module; a gate asserts they agree.

API_AUTHORIZER_DENIALS = "ApiAuthorizerDenials"

# Server errors (HTTP 5xx answers) of the backend API functions, as a total and
# per caller (the Caller dimension: transcriber or virtual-participant). These
# requests do not pass through API Gateway, so its 5XXError metric does not
# count them. The name is spelled out again in ``api_dispatcher``, which cannot
# import this module; a gate asserts they agree.

BACKEND_API_SERVER_ERRORS = "BackendApiServerErrors"


CATALOGUE: tuple[MetricDefinition, ...] = (
    MetricDefinition(
        name=MEETINGS_STARTED,
        unit="Count",
        component=Component.CALL_EVENT_PROCESSOR,
        records_swallowed_failure=False,
        meaning=(
            "A meeting record was created. At most once per meeting: a "
            "redelivered start event finds the record already there and is not "
            "counted again -- which also means a first delivery whose own "
            "earlier attempt stored the meeting and then failed in transit is "
            "not counted at all, so this can read slightly low."
        ),
    ),
    MetricDefinition(
        name=MEETINGS_ENDED,
        unit="Count",
        component=Component.CALL_EVENT_PROCESSOR,
        records_swallowed_failure=False,
        meaning=(
            "A meeting was marked ended, on the write that closed it. At most "
            "once per meeting: a redelivered END finds it already ENDED. Read "
            "against MeetingsStarted over a long window rather than a short "
            "one, since a live meeting is legitimately started and not ended."
        ),
    ),
    MetricDefinition(
        name=TRANSCRIPT_SEGMENTS_WRITTEN,
        unit="Count",
        component=Component.CALL_EVENT_PROCESSOR,
        records_swallowed_failure=False,
        meaning=(
            "Transcript segment writes that AppSync accepted. Counts partial "
            "segments as well as final ones, so it tracks pipeline throughput "
            "rather than the number of things said."
        ),
    ),
    MetricDefinition(
        name=TRANSCRIPT_SEGMENT_WRITE_FAILED,
        unit="Count",
        component=Component.CALL_EVENT_PROCESSOR,
        records_swallowed_failure=True,
        meaning=(
            "Transcript segment writes that failed. These are gathered with "
            "return_exceptions=True and collected into the invocation's result, "
            "so the invocation succeeds and AWS/Lambda Errors stays flat. "
            "Nothing retries the record on this failure's account either, "
            "though another record in the same batch raising would redeliver "
            "it along with the rest of the tail. This metric is the only notice "
            "that a transcript line was lost, which is why it is alarmed."
        ),
    ),
    MetricDefinition(
        name=STREAMING_SESSIONS_STARTED,
        unit="Count",
        component=Component.WEBSOCKET_TRANSCRIBER,
        records_swallowed_failure=False,
        meaning=(
            "A live audio session opened for a meeting, and the denominator for "
            "StreamingSessionsWithoutTranscript. One per audio session, not per "
            "meeting: a client that reconnects for the same meeting opens a "
            "second session and is counted again, where MeetingsStarted is not. "
            "Counts only meetings streamed through the transcriber -- a Virtual "
            "Participant transcribes in its own container and writes to Kinesis "
            "itself, and an uploaded recording opens no live session, so "
            "neither is counted here though both reach MeetingsStarted."
        ),
    ),
    MetricDefinition(
        name=TIME_TO_FIRST_TRANSCRIPT_SEGMENT_MS,
        unit="Milliseconds",
        component=Component.WEBSOCKET_TRANSCRIBER,
        records_swallowed_failure=False,
        meaning=(
            "Milliseconds from a meeting's audio session opening to its first "
            "transcript segment reaching Kinesis. Emitted once per session. "
            "Dominated by when somebody first speaks, not by pipeline latency, "
            "so read the shape of the distribution and not a single value, and "
            "do not alarm on it — a quiet meeting is not a broken one. The "
            "alarm for a meeting that produced nothing at all is on "
            "StreamingSessionsWithoutTranscript."
        ),
    ),
    MetricDefinition(
        name=STREAMING_SESSIONS_WITHOUT_TRANSCRIPT,
        unit="Count",
        component=Component.WEBSOCKET_TRANSCRIBER,
        records_swallowed_failure=True,
        meaning=(
            "A meeting's audio session closed having produced no transcript "
            "segment at all, after running long enough that silence is a fault "
            "rather than somebody changing their mind. Nothing else reports "
            "this: the session closes normally, the meeting record reaches "
            "ENDED, and the meeting page shows an empty transcript with no "
            "error anywhere. Alarmed for that reason. Covers only meetings "
            "streamed through the transcriber, so a Virtual Participant that "
            "transcribes nothing is not counted -- it has no equivalent yet."
        ),
    ),
    MetricDefinition(
        name=STREAMING_STARTS_NOT_CHECKED,
        unit="Count",
        component=Component.WEBSOCKET_TRANSCRIBER,
        # The client is sent the refusal and can try again, so this is graphed
        # rather than alarmed.
        records_swallowed_failure=False,
        meaning=(
            "A START was refused because the meeting record could not be read "
            "through the AppSync API after its retries, so whether the caller "
            "may capture that meeting could not be checked. The client is told "
            "and may try again. A reconnect that resumes the session held for "
            "the same caller on the task is not refused and is not counted. A "
            "sustained value means new and continued meetings streamed through "
            "the transcriber are being turned away at START."
        ),
    ),
    MetricDefinition(
        name=SCREEN_VIDEO_STREAMS_WITHHELD,
        unit="Count",
        component=Component.WEBSOCKET_TRANSCRIBER,
        # Nothing is lost: the setting says no video is kept. Graphed so an
        # administrator can see earlier desktop builds still in use.
        records_swallowed_failure=False,
        meaning=(
            "A START_VIDEO was accepted and its video discarded, because Meeting "
            "Recording > Record screen video from streaming clients is off and "
            "the client did not declare that it handles a refusal: an earlier "
            "Desktop Capture App build. No video, key frame or upload is kept. "
            "Clients that declare it are refused instead and are not counted. A "
            "sustained value means users still run a desktop build that should "
            "be updated."
        ),
    ),
    MetricDefinition(
        name=NOVA_SONIC_STREAMS_THROTTLED,
        unit="Count",
        component=Component.VIRTUAL_PARTICIPANT,
        # Graphed, without an alarm of its own. Each refusal is handled where
        # it happens -- a translator keeps the session it has, the lookup
        # acknowledgement is rendered later or skipped, a wake phrase is
        # retried -- and Amazon Bedrock counts the same refusals in its own
        # AWS/Bedrock InvocationThrottles (measured: four refused streams read
        # as four), which the bedrock-throttling alarm already reads
        # account-wide. This metric attributes them to this stack.
        records_swallowed_failure=False,
        meaning=(
            "Amazon Bedrock refused to open a Nova Sonic stream because the "
            "account's concurrent-stream quota for the model was reached in that "
            "region. One per refused attempt, so a wake phrase retried four "
            "times counts four. A sustained non-zero value means voice "
            "assistants are degrading: translators staying on one session, "
            "assistants not answering a wake phrase."
        ),
    ),
    MetricDefinition(
        name=MEETING_EVENTS_PUBLISHED,
        unit="Count",
        component=Component.MEETING_EVENTS,
        records_swallowed_failure=False,
        meaning=(
            "A meeting lifecycle event was accepted by the stack's meeting event "
            "bus: Meeting Started, Meeting Ended, Summary Ready or Virtual "
            "Participant Status Changed. Counts events put on the bus, whether or "
            "not any rule matches them."
        ),
    ),
    MetricDefinition(
        name=MEETING_EVENTS_PUBLISH_FAILED,
        unit="Count",
        component=Component.MEETING_EVENTS,
        records_swallowed_failure=True,
        meaning=(
            "A meeting lifecycle event could not be put on the meeting event bus "
            "after its retries, or the bus rejected it. The meeting itself is "
            "unaffected and the event is not sent again, so a consumer of the bus "
            "misses it; polling list_meetings reconciles. Alarmed for that reason."
        ),
    ),
    MetricDefinition(
        name=REALTIME_PUBLISH_FAILURES,
        unit="Count",
        component=Component.REALTIME_PUBLISHER,
        records_swallowed_failure=True,
        meaning=(
            "Results of the LMA REST API not delivered live to their WebSocket "
            "subscribers, or subscriptions not closed after a sharing change. The "
            "write succeeded and the result is in the 24-hour realtime journal, "
            "which a reconnecting or polling client reads. Alarmed."
        ),
    ),
    MetricDefinition(
        name=BACKEND_API_SERVER_ERRORS,
        unit="Count",
        component=Component.BACKEND_API,
        records_swallowed_failure=False,
        meaning=(
            "Requests of the WebSocket transcriber or the Virtual Participant to "
            "their backend API function answered with a server error (5xx), per "
            "caller. These do not reach API Gateway's 5XXError metric. Alarmed."
        ),
    ),
    MetricDefinition(
        name=API_AUTHORIZER_DENIALS,
        unit="Count",
        component=Component.API_AUTHORIZER,
        records_swallowed_failure=False,
        meaning=(
            "REST API requests and realtime WebSocket connections the LMA API's "
            "authorizer refused, in total and by reason (the Reason dimension: "
            "missing_token, malformed, expired, revoked, ...). Each refusal is also "
            "one line in the authorizer's log. Expired tokens are routine; a rise "
            "in the others is worth a look."
        ),
    ),
)


BY_NAME: dict[str, MetricDefinition] = {metric.name: metric for metric in CATALOGUE}


def names_for(component: Component) -> tuple[str, ...]:
    """Every metric name the given component publishes."""
    return tuple(metric.name for metric in CATALOGUE if metric.component is component)


def must_be_alarmed() -> tuple[str, ...]:
    """Metric names whose condition is invisible unless an alarm notifies.

    A number nobody is paged on, recording an error nobody saw, is not
    observability — so the gate uses this to require an alarm, not a widget.
    """
    return tuple(metric.name for metric in CATALOGUE if metric.records_swallowed_failure)
