# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Call type field selector"""

from typing import Tuple

from gql.dsl import DSLField, DSLSchema

# The meeting sentiment's per-channel fields. REMOTE and LOCAL are written; AGENT
# and CALLER hold an older meeting's values and are still read. Kept identical to
# the selection of onUpdateCall in the UI, which AppSync fills from this
# mutation's response.
CHANNELS = ("REMOTE", "LOCAL", "AGENT", "CALLER")


def _summary_state(schema: DSLSchema) -> Tuple[DSLField, ...]:
    """Call.CallSummaryState, when the schema the API is running declares it.

    Selected so that the two writes which carry it -- the ENDED status and the
    end-of-meeting summary -- publish it to onUpdateCall, and every other write
    publishes the stored value rather than a null the browser has to paper over.

    Conditional because the schema a selector is built against is the one the
    API is running, which during a stack update can be older than this layer:
    naming a field it does not declare would fail every write the pipeline
    makes. Without the field the browser carries the stored value over, as it
    did before this was selected.
    """
    # pylint: disable-next=protected-access
    if "CallSummaryState" in schema.Call._type.fields:
        return (schema.Call.CallSummaryState,)
    return ()


def _detected_languages(schema: DSLSchema) -> Tuple[DSLField, ...]:
    """Call.DetectedLanguages, when the schema the API is running declares it.

    Selected so that getCall returns it to the call event processor, which adds
    a language only when the meeting does not list it yet, and so that every
    write published to onUpdateCall carries the stored list. Conditional for the
    reason _summary_state is.
    """
    # pylint: disable-next=protected-access
    if "DetectedLanguages" in schema.Call._type.fields:
        return (schema.Call.DetectedLanguages,)
    return ()


def _failure_reason(schema: DSLSchema) -> Tuple[DSLField, ...]:
    """Call.FailureReason, when the schema the API is running declares it.

    Selected so that the ENDED status write of an uploaded meeting that could
    not be transcribed publishes the reason to onUpdateCall, and a meeting page
    open on it shows the reason without a reload. Conditional for the reason
    _summary_state is.
    """
    # pylint: disable-next=protected-access
    if "FailureReason" in schema.Call._type.fields:
        return (schema.Call.FailureReason,)
    return ()


#: The fields the meeting page's player reads to play each capture session's
#: recording at its place on the transcript timeline: every session's links,
#: the session of each, and where each session starts.
SESSION_PLAYBACK_FIELDS = (
    "RecordingUrls",
    "RecordingUrlSessions",
    "VideoRecordingUrls",
    "VideoRecordingUrlSessions",
    "SessionNumber",
    "SessionOffsetSeconds",
    "SessionStartedNumber",
)


def _session_playback(schema: DSLSchema) -> Tuple[DSLField, ...]:
    """The session playback fields the schema the API is running declares.

    Selected so that the write which stores a session's recording link
    publishes every session's links to onUpdateCall, and a meeting page left
    open while a continued meeting ends plays the new session's recording.
    Conditional for the reason _summary_state is.
    """
    # pylint: disable-next=protected-access
    declared = schema.Call._type.fields
    selected = [getattr(schema.Call, name) for name in SESSION_PLAYBACK_FIELDS if name in declared]
    if "Sessions" in declared:
        selected.append(
            schema.Call.Sessions.select(
                schema.CallSession.SessionNumber,
                schema.CallSession.OffsetSeconds,
                schema.CallSession.StartedAt,
            )
        )
    return tuple(selected)


def call_fields(schema: DSLSchema) -> Tuple[DSLField, ...]:
    """Call type field selector"""
    overall_sentiment_select = schema.SentimentAggregation.OverallSentiment.select(
        *(getattr(schema.OverallSentiment, c) for c in CHANNELS)
    )
    sentiment_by_channel_entry_select = (
        schema.SentimentByChannelEntry.BeginOffsetMillis,
        schema.SentimentByChannelEntry.EndOffsetMillis,
        schema.SentimentByChannelEntry.Score,
    )
    sentiment_by_channel_select = (
        getattr(schema.SentimentByChannel, c).select(*sentiment_by_channel_entry_select)
        for c in CHANNELS
    )
    sentiment_type_period_select = schema.SentimentAggregation.SentimentByPeriod.select(
        schema.SentimentByPeriod.QUARTER.select(
            *sentiment_by_channel_select,
        )
    )

    return (
        schema.Call.PK,
        schema.Call.SK,
        schema.Call.CallId,
        schema.Call.Status,
        *_failure_reason(schema),
        schema.Call.CreatedAt,
        schema.Call.UpdatedAt,
        schema.Call.AgentId,
        schema.Call.CallSummaryText,
        *_summary_state(schema),
        *_detected_languages(schema),
        schema.Call.CustomerPhoneNumber,
        schema.Call.SystemPhoneNumber,
        schema.Call.RecordingUrl,
        schema.Call.VideoRecordingUrl,
        *_session_playback(schema),
        schema.Call.Owner,
        schema.Call.SharedWith,
        schema.Call.TotalConversationDurationMillis,
        schema.Call.Sentiment.select(
            overall_sentiment_select,
            sentiment_type_period_select,
        ),
    )
