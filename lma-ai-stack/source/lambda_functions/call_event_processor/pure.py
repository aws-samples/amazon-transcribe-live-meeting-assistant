# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Computation from call_event_processor that touches nothing outside itself.

`call_event_processor.py` cannot be imported without aiohttp, aws_lambda_powertools
and a Lambda layer on the path, so none of the logic inside it was reachable from a
test. These functions are the parts that only transform their arguments, moved here
so they can be called directly. Nothing else changed: `call_event_processor`
imports them from here (as a sibling at the function root, the way lambda_function.py
imports batch_item_failures) and its behaviour is identical.

The same idea as `decideAttendeeAction` in the Virtual Participant's `teams.ts` —
the decision worth testing is separated from the I/O that surrounds it. Where a
function previously read module state (the wake-phrase pattern came from a global
`SETTINGS` dict), it now takes that state as an argument, which is what makes it
testable rather than merely importable.

No AWS imports here, deliberately. Anything needing a boto3 client or a GraphQL
session belongs in call_event_processor.py, not in this module.
"""

from __future__ import annotations

import json
from statistics import fmean
from typing import Any, Callable, Dict, List, Literal, NamedTuple, Optional, Pattern, TypedDict

SentimentLabelType = Literal["NEGATIVE", "MIXED", "NEUTRAL", "POSITIVE"]
# The speech channels sentiment is aggregated for (lma_channels.SPEECH_CHANNELS).
ChannelType = Literal["REMOTE", "LOCAL"]
SentimentPeriodType = Literal["QUARTER"]

# The meeting timeline is divided into this many equal periods.
QUARTER_COUNT = 4


class SentimentEntry(TypedDict):
    """Sentiment Shape

    Held in a list per channel
    """

    Id: str
    BeginOffsetMillis: float
    EndOffsetMillis: float
    Sentiment: SentimentLabelType
    Score: float


class SentimentPerChannel(TypedDict):
    """StatePerChannel Shape

    Holds state per channel under StatePerCallId. Use to keep values needed
    for statistics and aggregations.
    """

    SentimentList: List[SentimentEntry]


class SentimentByPeriodEntry(TypedDict):
    """Sentiment By Period Shape"""

    BeginOffsetMillis: float
    EndOffsetMillis: float
    Score: float


class Sentiment(TypedDict):
    """Sentiment Shape"""

    OverallSentiment: Dict[ChannelType, float]
    SentimentByPeriod: Dict[SentimentPeriodType, Dict[ChannelType, List[SentimentByPeriodEntry]]]


def get_sentiment_per_quarter(
    sentiment_list: List[SentimentEntry],
) -> List[SentimentByPeriodEntry]:
    """Average the sentiment scores into four equal periods of the meeting.

    Always returns exactly `QUARTER_COUNT` entries, so the chart has a fixed
    number of points whatever the input. A period containing no sentiment gets
    zeroes, which the UI renders as a gap rather than as neutral sentiment.

    Segments are assigned to a period by their END offset, and the boundaries are
    exclusive at the start and inclusive at the end — so a segment ending exactly
    on a boundary belongs to the earlier period and is never counted twice.
    """
    sorted_sentiment = sorted(sentiment_list, key=lambda i: i["BeginOffsetMillis"])
    min_begin_time: float = (
        min(
            sorted_sentiment,
            key=lambda i: i["BeginOffsetMillis"],
        ).get("BeginOffsetMillis", 0.0)
        if sorted_sentiment
        else 0.0
    )
    max_end_time: float = (
        max(sorted_sentiment, key=lambda i: i["EndOffsetMillis"]).get("EndOffsetMillis", 0.0)
        if sorted_sentiment
        else 0.0
    )
    time_range: float = max_end_time - min_begin_time
    time_ranges = (
        (
            max((min_begin_time + time_range * i / QUARTER_COUNT), min_begin_time),
            min((min_begin_time + time_range * (i + 1) / QUARTER_COUNT), max_end_time),
        )
        for i in range(QUARTER_COUNT)
    )
    quarters = (
        [
            s
            for s in sorted_sentiment
            if s["EndOffsetMillis"] > time_range[0] and s["EndOffsetMillis"] <= time_range[1]
        ]
        for time_range in time_ranges
    )
    sentiment_per_quarter = [
        SentimentByPeriodEntry(
            {
                "Score": fmean((i["Score"] for i in quarter)) if quarter else 0,
                "BeginOffsetMillis": (
                    min((i["BeginOffsetMillis"] for i in quarter)) if quarter else 0
                ),
                "EndOffsetMillis": (max((i["EndOffsetMillis"] for i in quarter)) if quarter else 0),
            }
        )
        for quarter in quarters
    ]

    return sentiment_per_quarter


def matches_wake_phrase(pattern: Optional[Pattern[str]], transcript: str) -> bool:
    """Whether a transcript should wake the Meeting Assistant.

    The pattern is passed in rather than read from module state, which is the only
    change from the original: the caller still supplies the compiled regex from
    the deployment's settings, so the decision is unchanged.

    Matched with `search`, not `fullmatch`, so the phrase can appear anywhere in
    the utterance. `None` means no pattern is configured and nothing wakes it.
    """
    if pattern is None:
        return False
    return pattern.search(transcript) is not None


class SegmentAnalyses(NamedTuple):
    """Which per-segment analyses a stored transcript segment is given."""

    sentiment: bool
    agent_assist: bool


def segment_analyses(
    *,
    is_speech: bool,
    is_partial: bool,
    sentiment_enabled: bool,
    agent_assist_enabled: bool,
    wake_pattern: Callable[[], Optional[Pattern[str]]],
    transcript: str,
) -> SegmentAnalyses:
    """Whether a segment gets Amazon Comprehend sentiment, and wakes the Meeting Assistant.

    Both read what was said, so both are for a final segment on a speech
    channel only. A message typed in the meeting chat (the MEETING_CHAT
    channel) is stored like a segment but gets neither: its sentiment would be
    counted with the speakers', and a wake phrase typed in the chat is not
    somebody asking the assistant aloud. ``is_speech`` is the caller's
    ``lma_channels.is_speech_channel(channel)``; it is passed in so this module
    keeps no imports outside the standard library. ``wake_pattern`` is called
    only for a segment that could wake the assistant, because reading it reads
    the configuration.
    """
    final_speech = is_speech and not is_partial
    return SegmentAnalyses(
        sentiment=final_speech and sentiment_enabled,
        agent_assist=final_speech
        and agent_assist_enabled
        and matches_wake_phrase(wake_pattern(), transcript),
    )


def convert_keys_to_uppercamelcase(d: Dict[str, Any]) -> Dict[str, Any]:
    """Upper-case the first letter of every key, recursively through nested dicts.

    Used to bring an incoming payload's camelCase keys into line with the
    UpperCamelCase the GraphQL schema uses. Only the first character changes; the
    rest of each key is left alone, so `callId` becomes `CallId` and `CallId`
    stays as it is.
    """
    new_dict: Dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            new_dict[k[0].upper() + k[1:]] = convert_keys_to_uppercamelcase(v)
        else:
            new_dict[k[0].upper() + k[1:]] = v
    return new_dict


def merge_dicts(d1: Dict[Any, Any], d2: Dict[Any, Any]) -> Dict[Any, Any]:
    """`d1` overlaid with `d2`, without modifying either.

    `d2` wins on a shared key. Returns a new dict, so a caller holding `d1` does
    not see it change underneath them.
    """
    new_dict = d1.copy()
    new_dict.update(d2)
    return new_dict


def normalize_event_keys(message: Dict[str, Any]) -> Dict[str, Any]:
    """A decoded Kinesis payload with UpperCamelCase keys and its Metadata merged in.

    What the call event processor's dispatch does first to every event, kept here
    so that anything else reading an event's CallId or EventType reads them the
    way the dispatch does. Raises ``ValueError`` (a ``json.JSONDecodeError``) when
    ``Metadata`` is a string that is not JSON, as the dispatch always has.
    """
    message = convert_keys_to_uppercamelcase(message)
    metadata_str = message.get("Metadata", None)
    if metadata_str is not None:
        metadata = convert_keys_to_uppercamelcase(json.loads(metadata_str))
        message = merge_dicts(message, metadata)
    return message


# The event types that create a meeting record (the dispatch maps both to START).
START_EVENT_TYPES = frozenset({"START", "STARTED"})


def call_ids_started_in(payloads: List[Any]) -> frozenset:
    """The CallIds of the meetings a START record in this Kinesis batch creates.

    Every producer writes a meeting's records with its CallId as the partition
    key, so they reach the processor in order. A meeting whose START is not in
    the batch therefore had its START processed by an earlier invocation, and a
    meeting record missing now is not one still being created. One whose START
    is in the batch is: the batch's records are processed concurrently, so a
    later event of that meeting can run before its record exists. A payload that
    cannot be read as an event is skipped; at worst a meeting is left out of the
    set, which only means its events are treated as they always have been.
    """
    started = set()
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        try:
            event = normalize_event_keys(payload)
        except (TypeError, ValueError, AttributeError, IndexError):
            continue
        call_id = event.get("CallId")
        if event.get("EventType") in START_EVENT_TYPES and isinstance(call_id, str) and call_id:
            started.add(call_id)
    return frozenset(started)


def agenda_derivation_due(
    call_id: Optional[str],
    end_time: Any,
    after_seconds: float,
    already_queued: "set[str]",
) -> bool:
    """Whether a final segment should queue the automatic agenda pass.

    True once the meeting's transcript reaches ``after_seconds`` from its start,
    the first time this execution environment sees that for the meeting. The
    environment-local set only keeps a busy meeting from queueing a pass per
    segment; it is not what makes the pass run once. Other environments queue it
    too, and the deriver's own conditional claim on the meeting record is what
    lets only one of them reach the model. ``after_seconds`` of 0 or less turns
    the automatic pass off.
    """
    if not call_id or after_seconds <= 0 or call_id in already_queued:
        return False
    try:
        return float(end_time) >= after_seconds
    except (TypeError, ValueError):
        return False


#: The least time between two live guidance runs; the setting's schema minimum.
GUIDANCE_MIN_INTERVAL_SECONDS = 60.0
#: The shipped Seconds between runs, used when the setting cannot be read.
GUIDANCE_DEFAULT_INTERVAL_SECONDS = 90.0


def guidance_settings(raw: Any) -> "tuple[bool, float, bool]":
    """Meeting Assistant › Live guidance, as the processor needs it.

    Whether a new meeting starts with live guidance on, the seconds between
    runs (never under the schema's minimum), and whether live guidance is
    available at all (its runs-per-meeting cap is not 0).
    """
    raw = raw if isinstance(raw, dict) else {}
    try:
        interval = float(raw.get("intervalSeconds", GUIDANCE_DEFAULT_INTERVAL_SECONDS))
    except (TypeError, ValueError):
        interval = GUIDANCE_DEFAULT_INTERVAL_SECONDS
    if interval != interval:  # NaN
        interval = GUIDANCE_DEFAULT_INTERVAL_SECONDS
    try:
        available = int(raw.get("maxRunsPerMeeting", 1)) > 0
    except (TypeError, ValueError):
        available = True
    return (
        raw.get("defaultEnabled") is True,
        max(GUIDANCE_MIN_INTERVAL_SECONDS, interval),
        available,
    )


#: The shipped Seconds between whiteboard runs, used when the setting cannot be read.
WHITEBOARD_DEFAULT_INTERVAL_SECONDS = 180.0


def whiteboard_settings(raw: Any) -> "tuple[bool, float, bool]":
    """Meeting Assistant › Whiteboards, as the processor needs it: whether a new
    meeting starts with the assistant's updates on, the seconds between runs
    (never under the schema's minimum), and whether they are available at all
    (the runs-per-meeting cap is not 0). Read as guidance_settings reads its own.
    """
    raw = raw if isinstance(raw, dict) else {}
    try:
        interval = float(raw.get("intervalSeconds", WHITEBOARD_DEFAULT_INTERVAL_SECONDS))
    except (TypeError, ValueError):
        interval = WHITEBOARD_DEFAULT_INTERVAL_SECONDS
    if interval != interval:  # NaN
        interval = WHITEBOARD_DEFAULT_INTERVAL_SECONDS
    try:
        available = int(raw.get("maxRunsPerMeeting", 1)) > 0
    except (TypeError, ValueError):
        available = True
    return (
        raw.get("defaultEnabled") is True,
        max(GUIDANCE_MIN_INTERVAL_SECONDS, interval),
        available,
    )


#: What a finished speech segment queues for a meeting's periodic pass (live_run_gate).
QUEUE_RUN = "run"
QUEUE_FOLLOW_UP = "follow-up"
#: The shipped New transcript segments a live guidance run needs.
GUIDANCE_DEFAULT_MIN_SEGMENTS = 10
#: The shipped New transcript segments a whiteboard run needs, and what a
#: meeting running a playbook needs for its first runs (meeting_whiteboards'
#: PLAYBOOK_EARLY_RUN_SEGMENTS).
WHITEBOARD_DEFAULT_MIN_SEGMENTS = 15
WHITEBOARD_PLAYBOOK_MIN_SEGMENTS = 5
#: The longest a meeting running a playbook waits between its first whiteboard
#: runs, and how many runs that is: meeting_whiteboards'
#: PLAYBOOK_EARLY_RUN_INTERVAL_SECONDS and PLAYBOOK_EARLY_RUNS, which
#: test_graphql_response_handling holds these to.
WHITEBOARD_PLAYBOOK_INTERVAL_SECONDS = 45
WHITEBOARD_PLAYBOOK_EARLY_RUNS = 3


def whiteboard_interval(interval: float, has_playbook: bool, runs: Optional[float] = None) -> float:
    """Seconds the gate waits between whiteboard runs of a meeting.

    ``runs`` is how many runs of the meeting's whiteboards have counted, as the
    runs write it on the shared gate row (``RunsCounted``), or None where it is
    not known. A meeting running a playbook waits less only for its first runs.
    """
    if not has_playbook or (runs is not None and runs >= WHITEBOARD_PLAYBOOK_EARLY_RUNS):
        return interval
    return min(interval, WHITEBOARD_PLAYBOOK_INTERVAL_SECONDS)


#: The most meetings one execution environment keeps a gate for.
MAX_GATES = 5000


def min_segments_setting(raw: Any, default: int) -> int:
    """A section's New transcript segments a run needs, at least 1."""
    raw = raw if isinstance(raw, dict) else {}
    try:
        value = int(raw.get("minNewSegments", default))
    except (TypeError, ValueError):
        value = default
    # The analyzer's bounds for the setting.
    return min(500, max(1, value))


class RunGate:  # pylint: disable=too-few-public-methods
    """What one execution environment knows of a meeting's periodic pass.

    ``last_queued``: when it last queued a run, or None. ``unread``: finished
    speech segments it has seen since. ``follow_up_at``: when the follow-up
    queued for those segments arrives, or None.
    """

    __slots__ = ("last_queued", "unread", "follow_up_at")

    def __init__(self) -> None:
        self.last_queued: Optional[float] = None
        self.unread = 0
        self.follow_up_at: Optional[float] = None


def live_run_gate(
    call_id: Optional[str],
    now: float,
    interval_seconds: float,
    min_segments: int,
    gates: "Dict[str, RunGate]",
) -> Optional[str]:
    """What a meeting's finished speech segment queues: a run, a follow-up, or nothing.

    A run (QUEUE_RUN) is queued once ``min_segments`` segments have been seen
    since the last run this environment queued, and at most once every
    ``interval_seconds``; so a meeting's first run waits for something to read
    rather than starting on its first segment and then holding the next one
    back for an interval. Until a run is queued, the first unread segment
    queues one follow-up (QUEUE_FOLLOW_UP), delivered ``interval_seconds``
    later, which runs on whatever is unread then: what was said before a pause
    is read about an interval later instead of waiting for more speech or the
    meeting's end.

    Only this environment's view: the pass's own conditional claim on the
    meeting is what holds the interval and the runs-per-meeting cap across
    environments, so a follow-up that finds a recent run, or nothing new,
    stops after that write. Bounded as the claim is: at most one follow-up per
    interval per meeting here.
    """
    if not call_id:
        return None
    gate = gates.get(call_id)
    if gate is None:
        if len(gates) >= MAX_GATES:
            gates.clear()
        gate = gates[call_id] = RunGate()
    gate.unread += 1
    due = gate.last_queued is None or now - gate.last_queued >= interval_seconds
    if due and gate.unread >= max(1, int(min_segments)):
        gate.last_queued = now
        gate.unread = 0
        gate.follow_up_at = None
        return QUEUE_RUN
    if gate.follow_up_at is None or now >= gate.follow_up_at:
        gate.follow_up_at = now + interval_seconds
        return QUEUE_FOLLOW_UP
    return None


class SharedGateStep(NamedTuple):
    """What a meeting's shared gate row queues, and the conditional write that takes it.

    ``values`` are plain numbers, for the caller to type for DynamoDB. The
    condition holds only while the row is as it was read, so of the execution
    environments that read the same row, one queues.
    """

    decision: str
    update: str
    condition: str
    values: Dict[str, float]


def _gate_number(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def shared_gate_step(
    row: Dict[str, Any], now: float, interval_seconds: float, min_segments: int
) -> Optional[SharedGateStep]:
    """What a meeting's finished speech segment queues, from the meeting's shared gate row.

    The rule is live_run_gate's, over counts every execution environment
    shares, and over what the runs themselves read. ``row`` is the row after
    this segment was counted:

    * ``Seen``, the meeting's finished speech segments, counted here;
    * ``ReadSeen`` and ``RunAt``, the count when the last run that counted
      claimed the meeting and when it began, written by that run (lma_live_pass),
      a follow-up after a pause included; a run that found too few new segments
      writes only what it read, so it neither restarts the interval nor leaves
      the segments an earlier run read counted as unread;
    * ``QueuedAt``, when a run was last queued here, which the run clears as it
      finishes: until then, or for an interval if it never does, no other run is
      queued;
    * ``FollowUpAt``, when the follow-up last queued arrives.

    A meeting's segments reach whichever environment is free, so a count kept in
    one environment can stay short of ``min_segments`` while the meeting has said
    far more; and an environment cannot see what a follow-up read.
    """
    seen = _gate_number(row.get("Seen")) or 0.0
    read = _gate_number(row.get("ReadSeen")) or 0.0
    run_at = _gate_number(row.get("RunAt"))
    queued_at = _gate_number(row.get("QueuedAt"))
    follow_up_at = _gate_number(row.get("FollowUpAt"))
    due = (run_at is None or now - run_at >= interval_seconds) and (
        queued_at is None or now - queued_at >= interval_seconds
    )
    if due and seen - read >= max(1, int(min_segments)):
        values: Dict[str, float] = {":now": now}
        condition = "attribute_not_exists(QueuedAt)"
        if queued_at is not None:
            condition = "QueuedAt = :queued"
            values[":queued"] = queued_at
        return SharedGateStep(QUEUE_RUN, "SET QueuedAt = :now REMOVE FollowUpAt", condition, values)
    if follow_up_at is None or now >= follow_up_at:
        values = {":at": now + interval_seconds}
        condition = "attribute_not_exists(FollowUpAt)"
        if follow_up_at is not None:
            condition = "FollowUpAt = :was"
            values[":was"] = follow_up_at
        return SharedGateStep(QUEUE_FOLLOW_UP, "SET FollowUpAt = :at", condition, values)
    return None


def apply_meeting_access(segment: Dict[str, Any], meeting: Dict[str, Any]) -> None:
    """Gives a transcript segment its meeting's Owner and SharedWith, in place.

    ``meeting`` is what ``get_call_details`` read from the meeting record, so the
    access fields come from the record rather than from the event. SharedWith is
    the meeting's, None included, as it has always been for a segment. Owner is
    set when the meeting has one; a meeting without one leaves the segment's
    Owner as normalization made it (from a verified access token, or None).

    Every write of a segment to ``addTranscriptSegment`` replaces the whole
    item, so each write of the same segment -- the transcript, then its
    sentiment -- has to carry these fields.
    """
    segment["SharedWith"] = meeting.get("SharedWith")
    owner = meeting.get("Owner")
    if owner is not None:
        segment["Owner"] = owner


# The meeting record's capture context fields (Call.CaptureSource and the three
# beside it in schema.graphql), which START carries and UPDATE_CAPTURE_CONTEXT
# changes. See docs/websocket-streaming-api.md#capture-context.
CAPTURE_CONTEXT_FIELDS = (
    "CaptureSource",
    "TranscriptionEngine",
    "TranscriptionLanguage",
    "SpeakerSeparation",
)


def capture_context_fields(message: Dict[str, Any]) -> Dict[str, str]:
    """The capture context fields an event sets: each one it carries as a
    non-blank string. A field it leaves out keeps the value already stored."""
    return {
        field: message[field].strip()
        for field in CAPTURE_CONTEXT_FIELDS
        if isinstance(message.get(field), str) and message[field].strip()
    }


def session_number_of(record: Any, key: str = "SessionNumber") -> int:
    """The capture session that ``record[key]`` names.

    A meeting has one session unless it is rejoined (docs/virtual-participant.md#rejoin).
    A Virtual Participant names its session in every START and END, the first
    session's included. Events from streaming clients, the stale-meeting reaper
    and older VP releases name none, which is read as session 1. A meeting
    record carries ``SessionStartedNumber`` once a later session has started.
    A number below 2 is the first session too, and a bool is not read as a number.
    """
    if not isinstance(record, dict):
        return 1
    value = record.get(key)
    if isinstance(value, bool):
        return 1
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 1
    return number if number > 1 else 1


#: Longest chat sender name stored in Call.TranscriptionPause.
MAX_PAUSED_BY_LENGTH = 200


def transcription_pause_state(message: Dict[str, Any], now_iso: str) -> Optional[str]:
    """Call.TranscriptionPause for an UPDATE_TRANSCRIPTION_PAUSE event, or None
    when the event does not say whether transcription is paused.

    A JSON string, always written whole, so a resume replaces the pause (and its
    sender) rather than leaving fields of it behind: the Call update resolver
    skips blank values, so a field cannot be cleared by writing it empty.
    ``{"Paused": true, "At": ..., "By": ...}`` for a pause, ``By`` only when
    the chat showed a sender; ``{"Paused": false, "At": ...}`` for a resume.
    ``At`` is when the Virtual Participant saw the command, or ``now_iso`` when
    the event does not carry it.
    """
    paused = message.get("Paused")
    if not isinstance(paused, bool):
        return None
    changed_at = message.get("ChangedAt")
    at = changed_at.strip() if isinstance(changed_at, str) and changed_at.strip() else now_iso
    state: Dict[str, Any] = {"Paused": paused, "At": at}
    paused_by = message.get("PausedBy")
    if paused and isinstance(paused_by, str) and paused_by.strip():
        state["By"] = paused_by.strip()[:MAX_PAUSED_BY_LENGTH]
    return json.dumps(state, separators=(",", ":"))


#: How many meetings an execution environment remembers the languages of before
#: forgetting them all; forgetting costs at most one conditional write per
#: language of a meeting it sees again.
DETECTED_LANGUAGES_MEMORY = 5000


def language_to_record(
    call_id: Optional[str],
    language_code: Optional[str],
    stored_languages: Any,
    noted: "Dict[str, set[str]]",
) -> Optional[str]:
    """The language a segment adds to its meeting's DetectedLanguages, or None.

    ``stored_languages`` is the list ``getCall`` returned for the meeting, which
    the processor reads for every segment anyway, and ``noted`` the languages
    this execution environment has already written per meeting. Both are
    needed: the record read for a segment can predate the write made for an
    earlier segment of the same batch, and without ``noted`` every segment of a
    batch in a new language would write it again. Neither is what keeps the
    list free of repeats -- other environments write too, and the write's own
    condition does that -- so this only decides whether a write is worth making.

    A language returned here is noted at once, so a second segment in the same
    batch does not ask again; ``forget_language`` takes it back when the write
    did not succeed.
    """
    if not call_id or not isinstance(language_code, str) or not language_code.strip():
        return None
    code = language_code.strip()
    stored = stored_languages if isinstance(stored_languages, list) else []
    if code in stored:
        return None
    seen = noted.get(call_id)
    if seen is not None and code in seen:
        return None
    if seen is None:
        if len(noted) >= DETECTED_LANGUAGES_MEMORY:
            noted.clear()
        seen = noted.setdefault(call_id, set())
    seen.add(code)
    return code


def forget_language(call_id: str, language_code: str, noted: "Dict[str, set[str]]") -> None:
    """Undo ``language_to_record`` for a write that failed, so a later segment retries it."""
    seen = noted.get(call_id)
    if seen is not None:
        seen.discard(language_code)


# The owner a meeting is created for when its START names nobody.
SYSTEM_OWNER = "system@lma.aws"


def meeting_owner(message: Dict[str, Any], owner_from_token: Callable[[Any], Optional[str]]) -> str:
    """The user a START event creates its meeting for.

    In order: the event's ``Owner``, which the WebSocket transcriber sets to the
    caller whose access token it verified (only the stack's own IAM roles write
    to the call data stream); else the username of the event's ``AccessToken``,
    as ``owner_from_token`` verifies it; else ``AgentId``, which the Virtual
    Participant and the upload processor set to the user they act for and send
    without a token. ``owner_from_token`` is not called when ``Owner`` is set.
    """
    owner = message.get("Owner")
    if isinstance(owner, str) and owner:
        return owner
    token_owner = owner_from_token(message.get("AccessToken"))
    if isinstance(token_owner, str) and token_owner:
        return token_owner
    agent_id = message.get("AgentId")
    return agent_id if isinstance(agent_id, str) and agent_id else SYSTEM_OWNER
