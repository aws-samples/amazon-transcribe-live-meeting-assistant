# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

#
import bisect
import json
import logging
import os
import re

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

# The channel names and their older spellings (configuration layer).
from lma_channels import (  # pylint: disable=import-error
    STORED_SPEECH_CHANNELS,
    STORED_TRANSCRIPT_CHANNELS,
    is_chat_channel,
)

# The web addresses in a chat message, by rule (configuration layer).
from lma_chat_links import extract_links  # pylint: disable=import-error

# Who spoke each line: the meeting's speaker identity map and speaker modes,
# applied the same way the UI applies them (configuration layer).
from lma_speakers import speaker_namer  # pylint: disable=import-error

# grab environment variables
LCA_CALL_EVENTS_TABLE = os.environ["LCA_CALL_EVENTS_TABLE"]

runtime = boto3.client("runtime.sagemaker")
logger = logging.getLogger(__name__)

issue_remover = re.compile("<span class='issue-pill'>Issue Detected</span>")
html_remover = re.compile("<[^>]*>")

ddb = boto3.resource("dynamodb")
ddbTable = ddb.Table(LCA_CALL_EVENTS_TABLE)


# Upper bound on Query pages for one meeting's transcript. A 1 MB page holds a
# great many segments, so this is far above any real meeting; it exists so that a
# table which keeps handing back a continuation key cannot spin this Lambda for
# its whole timeout.
MAX_TRANSCRIPT_PAGES = 100


def get_call_metadata(callid):
    pk = "c#" + callid
    print(f"Call metadata PK: {pk}")
    try:
        metadata = ddbTable.get_item(Key={"PK": pk, "SK": pk}, TableName=LCA_CALL_EVENTS_TABLE)
    except ClientError as err:
        logger.error(
            "Error getting metadata from LCA Call Events table %s: %s",
            err.response["Error"]["Code"],
            err.response["Error"]["Message"],
        )
        raise
    else:
        return metadata["Item"]


def get_transcripts(callid, include_chat=False):
    """Every final transcript segment for a meeting, across all result pages.

    The two speech channels, and with ``include_chat`` the meeting chat too.

    DynamoDB caps a Query response at 1 MB of items *read*, and applies
    FilterExpression only after that cap. Partial segments are filtered here and
    are numerous, so they consume the budget without appearing in the result --
    which means even a moderately long meeting is spread over several pages. A
    single query returns a silently truncated transcript, and the summary, the
    knowledge base export and the assistant then all describe a partial meeting
    as though it were the whole one. So follow LastEvaluatedKey to the end.
    """
    pk = "trs#" + callid
    print(f"Call transcripts PK: {pk}")
    channels = STORED_TRANSCRIPT_CHANNELS if include_chat else STORED_SPEECH_CHANNELS
    items = []
    start_key = None
    pages = 0
    while pages < MAX_TRANSCRIPT_PAGES:
        query_args = {
            "KeyConditionExpression": Key("PK").eq(pk),
            # Both spellings of the two speech channels: a meeting recorded
            # before 0.4.0 stores CALLER and AGENT.
            "FilterExpression": Attr("Channel").is_in(list(channels)) & Attr("IsPartial").eq(False),
        }
        if start_key:
            query_args["ExclusiveStartKey"] = start_key
        try:
            response = ddbTable.query(**query_args)
        except ClientError as err:
            logger.error(
                "Error getting transcripts from LCA Call Events table %s: %s",
                err.response["Error"]["Code"],
                err.response["Error"]["Message"],
            )
            raise
        items.extend(response.get("Items", []))
        pages += 1
        next_key = response.get("LastEvaluatedKey")
        if not next_key or next_key == start_key:
            # A key identical to the one just used would ask for the same page
            # again forever. Stop rather than spin.
            break
        start_key = next_key
    if pages >= MAX_TRANSCRIPT_PAGES:
        logger.warning(
            "Stopped reading transcript for %s at the %d page limit; "
            "the transcript may be incomplete",
            callid,
            MAX_TRANSCRIPT_PAGES,
        )
    print(f"Read {len(items)} final segments for {callid} over {pages} page(s)")
    return items


#: Upper bound on Query pages for one meeting's key frames; a meeting keeps at
#: most 1,000, which is a few pages.
MAX_KEYFRAME_PAGES = 20


def get_keyframes(callid):
    """The meeting's key frames of the shared screen, in time order: id, time and text.

    Only the fields a document about the meeting needs, with what the frame
    shows and its title; the images stay where they are. CAMERA frames are
    kept here, so speech while the camera filled the screen is attached to
    that frame and not to the slide before it; the summary leaves them out.
    See docs/meeting-video.md.
    """
    frames = []
    start_key = None
    for _ in range(MAX_KEYFRAME_PAGES):
        query_args = {
            "KeyConditionExpression": Key("PK").eq("kf#" + callid),
            "ProjectionExpression": "FrameId, #t, SlideText, ContentKind, Title",
            "ExpressionAttributeNames": {"#t": "Timestamp"},
        }
        if start_key:
            query_args["ExclusiveStartKey"] = start_key
        response = ddbTable.query(**query_args)
        for item in response.get("Items", []):
            frame = {
                "FrameId": item.get("FrameId"),
                "Timestamp": float(item.get("Timestamp", 0)),
                "SlideText": item.get("SlideText"),
            }
            # Only on frames read since the extractor began storing them.
            for name in ("ContentKind", "Title"):
                if item.get(name):
                    frame[name] = item[name]
            frames.append(frame)
        next_key = response.get("LastEvaluatedKey")
        if not next_key or next_key == start_key:
            break
        start_key = next_key
    return sorted(frames, key=lambda f: f["Timestamp"])


def segment_start(row):
    """When a segment began, in seconds on the meeting's clock (its end if it has no start)."""
    value = row.get("StartTime", row.get("EndTime"))
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def format_clock(seconds):
    """A time from the start of the meeting as [MM:SS], or [H:MM:SS] from an hour."""
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"[{hours}:{minutes:02d}:{secs:02d}]" if hours else f"[{minutes:02d}:{secs:02d}]"


#: How much of a frame's text names it in the timed transcript.
SLIDE_MARK_CHARS = 120
#: The ContentKind of a key frame of the meeting's camera video rather than
#: shared content, as the key frame text extractor stores it.
CAMERA_CONTENT = "CAMERA"


def timed_transcript(segments, lines, frames):
    """The transcript with each line's time, and a line where the shared screen changed.

    ``segments`` and ``lines`` are preprocess_transcripts' input, in the order it
    sorted them, and its output, one line per segment. A key frame adds
    "[MM:SS] (The shared screen changed: <the start of its text>)" at its
    time, so the summary's chapters can begin where a new slide did
    (docs/meeting-video.md). A frame of the meeting's camera video
    (ContentKind CAMERA) adds no line: the shared screen did not change.
    """
    entries = []
    for row, line in zip(segments, lines):
        text = line.strip()
        if text:
            entries.append((segment_start(row), f"{format_clock(segment_start(row))} {text}"))
    for frame in frames or []:
        if frame.get("ContentKind") == CAMERA_CONTENT:
            continue
        first = " ".join((frame.get("SlideText") or "").split())[:SLIDE_MARK_CHARS]
        shown = f": {first}" if first else ""
        entries.append(
            (
                frame["Timestamp"],
                f"{format_clock(frame['Timestamp'])} (The shared screen changed{shown})",
            )
        )
    # Stable, so lines that share a time keep the transcript's order.
    entries.sort(key=lambda entry: entry[0])
    return "".join("\n" + text for _, text in entries)


#: What one frame's "Said" holds at most, the start of what was said; the
#: summary uses no more than this of it (MAX_SAID_CHARS there), and the bound
#: keeps the response well inside a synchronous invoke's 6 MB.
MAX_SAID_CHARS = 3000


def attach_said(frames, segments, condense, include_speaker, metadata, name_speaker=None):
    """Give each frame "Said": the transcript spoken while it was on screen.

    A frame is on screen from its Timestamp until the next frame's, and the last
    one until the end of the meeting; a segment belongs to the frame on screen
    when it began. The lines are formatted as the transcript is, speaker names
    included, so the summary's screen share section can say what was
    said about each slide (docs/meeting-video.md).
    """
    starts = [frame["Timestamp"] for frame in frames]
    by_frame = [[] for _ in frames]
    for row in segments:
        # The last frame that went up at or before the segment began (frames
        # are in time order); none before the first frame.
        index = bisect.bisect_right(starts, segment_start(row)) - 1
        if index >= 0:
            by_frame[index].append(row)
    for frame, rows in zip(frames, by_frame):
        said = "".join(
            preprocess_transcripts(rows, condense, include_speaker, metadata, name_speaker)
        ).strip()
        frame["Said"] = said[:MAX_SAID_CHARS]
    return frames


def speaker_namer_for(segments, metadata):
    """Names each segment's speaker as the meeting page does.

    This function is the single chokepoint for every LLM-facing transcript --
    the summary prompts, the knowledge-base export and the meeting assistant's
    summary all come through here -- so if names were resolved only in the
    browser, the UI would show 'Bob' while every summary still said 'spk_0'.
    The rules (the identity map, and whether the voices under one name are one
    person or several) are lma_speakers', shared with the UI.

    The name the user typed for the remote side on the Stream Audio form stands
    in for the 'Other Participant' placeholder on the REMOTE channel, as it does
    on screen.
    """
    call_metadata = metadata or {}
    return speaker_namer(
        [row for row in segments if not is_chat_channel(row.get("Channel"))],
        call_metadata.get("SpeakerIdentities"),
        call_metadata.get("CustomerPhoneNumber"),
    )


# ── the meeting chat ─────────────────────────────────────────────────────────
#
# Asked for with IncludeChat, the messages typed in the meeting chat (channel
# MEETING_CHAT, docs/virtual-participant.md#meeting-chat-in-the-transcript) are
# interleaved with the speech as "[chat] <sender>: <text>", and returned on their
# own as "chat" and "chatLinks", with the files shared in the chat that the VP
# recorded as "chatAttachments" (chat_attachments). A message is typed by any
# participant, so it is cleaned before it goes near a prompt: its line breaks
# become " / ", so it stays on its one line and cannot start a line of its own
# that reads as speech,
# and "<" and ">" become "‹" and "›", so it cannot close or open the tags that a
# prompt wraps the transcript and the chat in.

#: What marks a typed line in the transcript.
CHAT_MARK = "[chat]"

#: The speaker of a chat message whose sender the platform did not show.
UNKNOWN_SENDER = "Unknown sender"

#: Bounds on what the chat adds to one response. The VP stores up to 3,000
#: messages of up to about 4,000 characters, and the chat is returned in three
#: forms (the transcript, the timed transcript and "chat"), all inside a
#: synchronous invoke's 6 MB; past these a message is cut, and past the total
#: the later messages are left out of the text (their links are still listed).
MAX_CHAT_MESSAGE_CHARS = 1000
MAX_CHAT_CHARS = 100_000
MAX_CHAT_LINKS = 200
#: The most chat attachments returned. The VP records far fewer in one meeting.
MAX_CHAT_ATTACHMENTS = 200

#: An attachment's id as the VP writes it (attachmentIdFor) and the
#: chat attachments resolver accepts it.
ATTACHMENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CHAT_LINE_BREAKS = re.compile(r"\s*[\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029]+\s*")


def clean_chat_text(text):
    """A chat message or sender on one line, without angle brackets."""
    one_line = _CHAT_LINE_BREAKS.sub(" / ", text if isinstance(text, str) else "")
    one_line = one_line.replace("<", "\u2039").replace(">", "\u203a")
    one_line = " ".join(one_line.split())
    # A message that began or ended with a line break.
    while one_line.startswith("/ ") or one_line == "/":
        one_line = one_line[2:]
    while one_line.endswith(" /"):
        one_line = one_line[:-2]
    return one_line.strip()


def chat_sender(row):
    """Who typed a chat message, cleaned like its text."""
    return clean_chat_text(row.get("Speaker")) or UNKNOWN_SENDER


def chat_text(row):
    """A chat message's text, cleaned and cut to MAX_CHAT_MESSAGE_CHARS."""
    text = clean_chat_text(row.get("Transcript"))
    if len(text) > MAX_CHAT_MESSAGE_CHARS:
        text = text[:MAX_CHAT_MESSAGE_CHARS].rstrip() + " [...]"
    return text


def bounded_chat(rows):
    """The chat messages that go into the text, in time order, and how many were left out.

    A message with no text once cleaned is left out and not counted; past
    MAX_CHAT_CHARS of text, every later message is left out and counted.
    """
    kept = []
    used = 0
    omitted = 0
    for row in sorted(rows, key=segment_start):
        text = chat_text(row)
        if not text:
            continue
        if omitted or used + len(text) > MAX_CHAT_CHARS:
            omitted += 1
            continue
        used += len(text)
        kept.append(row)
    return kept, omitted


def chat_document(rows, omitted):
    """The "chat" field: one "[MM:SS] <sender>: <text>" line per message."""
    lines = [
        f"{format_clock(segment_start(row))} {chat_sender(row)}: {chat_text(row)}" for row in rows
    ]
    if omitted:
        lines.append(f"({omitted} later message(s) are not included)")
    return "\n".join(lines)


def chat_links(rows):
    """The "chatLinks" field: each address shared, once, with who shared it and when.

    Read from every message's stored text, not the cleaned and cut one, so an
    address past the cut or in a message left out of the text is still listed.
    """
    links = []
    seen = set()
    for row in sorted(rows, key=segment_start):
        for url in extract_links(row.get("Transcript")):
            if url in seen:
                continue
            seen.add(url)
            links.append({"url": url, "sender": chat_sender(row), "time": segment_start(row)})
            if len(links) >= MAX_CHAT_LINKS:
                return links
    return links


def get_chat_attachment_records(callid):
    """The meeting's chat attachment items (PK "att#<CallId>", SK "a#<AttachmentId>").

    The list is a supplement to the chat: when it cannot be read, the chat is
    returned without it rather than not at all.
    """
    pk = "att#" + callid
    items = []
    start_key = None
    for _ in range(MAX_TRANSCRIPT_PAGES):
        query_args = {"KeyConditionExpression": Key("PK").eq(pk)}
        if start_key:
            query_args["ExclusiveStartKey"] = start_key
        try:
            response = ddbTable.query(**query_args)
        except ClientError as err:
            logger.warning(
                "Could not read the chat attachments of %s: %s",
                callid,
                err.response["Error"]["Code"],
            )
            return []
        items.extend(response.get("Items", []))
        next_key = response.get("LastEvaluatedKey")
        if not next_key or next_key == start_key or len(items) >= MAX_CHAT_ATTACHMENTS:
            break
        start_key = next_key
    return [item for item in items if str(item.get("SK", "")).startswith("a#")]


def _attachment_time(record):
    try:
        return max(0.0, float(record.get("Timestamp") or 0))
    except (TypeError, ValueError):
        return 0.0


def chat_attachments(records, chat_rows):
    """The "chatAttachments" field: each file shared in the chat, with who shared it and when.

    One entry per attachment record, in time order: its id, its file name and
    AI title cleaned as a chat message is (they come from the meeting), whether
    its content was stored (only a stored one can be opened), and the sender
    and time of the chat line that carried it.
    """
    senders = {str(row.get("SegmentId")): chat_sender(row) for row in chat_rows}
    out = []
    for record in sorted(records, key=lambda r: (_attachment_time(r), str(r.get("AttachmentId")))):
        attachment_id = record.get("AttachmentId")
        if not isinstance(attachment_id, str) or not ATTACHMENT_ID.match(attachment_id):
            continue
        out.append(
            {
                "attachmentId": attachment_id,
                "fileName": clean_chat_text(record.get("FileName"))[:MAX_CHAT_MESSAGE_CHARS]
                or "attachment",
                "title": clean_chat_text(record.get("Title"))[:MAX_CHAT_MESSAGE_CHARS],
                "stored": record.get("Status") == "STORED",
                "sender": senders.get(str(record.get("SegmentId")), UNKNOWN_SENDER),
                "time": _attachment_time(record),
            }
        )
        if len(out) >= MAX_CHAT_ATTACHMENTS:
            break
    return out


def preprocess_transcripts(transcripts, condense, includeSpeaker, metadata=None, name_speaker=None):
    """One text line per segment, "<speaker>: <text>" with includeSpeaker.

    ``name_speaker`` names a segment's speaker. It is built from the WHOLE
    transcript (see speaker_namer_for), because whether the voices under one
    name are one person or several is a property of the meeting: a caller
    formatting an excerpt -- one key frame's speech -- passes the meeting's.
    Without it, one is built from ``transcripts``.
    """
    data = []
    if name_speaker is None:
        name_speaker = speaker_namer_for(transcripts, metadata)
    transcripts.sort(key=lambda x: x["EndTime"])
    for row in transcripts:
        if is_chat_channel(row.get("Channel")):
            # Typed, not spoken: marked, cleaned, and never renamed from the
            # identity map, which names voices.
            transcript = f"{CHAT_MARK} "
            if includeSpeaker:
                transcript += f"{chat_sender(row)}: "
            data.append("\n" + transcript + chat_text(row))
            continue
        transcript = row["Transcript"]
        # prefix Speaker name to transcript segments if "IncludeSpeaker" parameter is set to True.
        if includeSpeaker:
            # For LMA 'OK Assistant' answers, we should keep assistant replies as part of the transcript for any contextual followup 'OK Assistant' questions.
            if row["Channel"] == "AGENT_ASSISTANT":
                # Add the 'MeetingAssistant:' prefix for assistant messages
                transcript = "MeetingAssistant: " + transcript
            else:
                # Add the 'Speaker:' prefix for Transcript segments if "Speaker" field is present
                speakerName = name_speaker(row)
                if speakerName:
                    transcript = speakerName.strip() + ": " + transcript

        if condense:
            # Strips UI markup only. Filler words are deliberately left in: see
            # the note on remove_html below.
            transcript = remove_issues(transcript)
            transcript = remove_html(transcript).strip()
            if len(transcript) > 1:
                transcript = "\n" + transcript
        else:
            transcript = "\n" + transcript
        data.append(transcript)
    return data


def remove_issues(transcript_string):
    return re.sub(issue_remover, "", transcript_string)


def remove_html(transcript_string):
    """Strip the HTML the web UI renders, which is noise in a prompt.

    Condensing removes *markup*, not speech. A filler-word pass used to run here
    too, deleting "um", "uh", "mhm" and "like" -- but the models these transcripts
    are summarised by are untroubled by disfluent speech, so the pass bought
    nothing a model cared about while corrupting real words: the pattern had no
    trailing word boundary, so "umbrella" became "brella" and "Likewise" became
    "wise". Worse, most of its saving came from deleting every "like", including
    the meaning-bearing ones -- "looks like it needs sign-off" lost its verb.

    There is also no token pressure for it to relieve: nothing trims the
    transcript on the way in, and the model's maxTokens bounds the output, not
    the input. If transcript quality needs improving, that belongs in the ASR
    configuration, not in a regex over its output.
    """
    return re.sub(html_remover, "", transcript_string)


def segment_list(speech, chat_rows, name_speaker):
    """The segments as ``{segmentId, startTime, endTime, speaker}``, in time order.

    Asked for with IncludeSegments. Speech is named as the transcript names it;
    a chat message by its sender.
    """
    entries = []
    for row in speech:
        entries.append((row, name_speaker(row) if name_speaker else row.get("Speaker")))
    for row in chat_rows:
        entries.append((row, chat_sender(row)))
    out = []
    for row, speaker in entries:
        if not row.get("SegmentId"):
            continue
        start = segment_start(row)
        try:
            end = float(row.get("EndTime", start))
        except (TypeError, ValueError):
            end = start
        out.append(
            {
                "segmentId": str(row["SegmentId"]),
                "startTime": start,
                "endTime": end,
                "speaker": str(speaker or ""),
            }
        )
    out.sort(key=lambda entry: entry["startTime"])
    return out


def lambda_handler(event, context):
    print("Received event: " + json.dumps(event, indent=2))

    # Setup model input data using text (utterances) received from LCA
    data = json.loads(json.dumps(event))
    callid = data["CallId"]

    preProcess = False
    if "ProcessTranscript" in data:
        preProcess = data["ProcessTranscript"]

    includeSpeaker = False
    if "IncludeSpeaker" in data:
        includeSpeaker = data["IncludeSpeaker"]

    # The chat only when asked for: a custom summary function, the knowledge
    # base export and the meeting assistant read this function for what was
    # said, and expect speech alone.
    include_chat = bool(data.get("IncludeChat"))

    # Read the meeting row before assembling the text: it carries the speaker
    # identity map that turns a stored voice id into a name.
    metadata = get_call_metadata(callid)
    rows = get_transcripts(callid, include_chat=include_chat)
    speech = [row for row in rows if not is_chat_channel(row.get("Channel"))]
    chat_rows = [row for row in rows if is_chat_channel(row.get("Channel"))] if include_chat else []
    chat_in_text, chat_omitted = bounded_chat(chat_rows)
    segments = speech + chat_in_text
    # Named from the whole of the speech, once, for the transcript and the key
    # frames alike.
    name_speaker = speaker_namer_for(speech, metadata)
    transcripts = preprocess_transcripts(
        segments, preProcess, includeSpeaker, metadata, name_speaker
    )
    transcript_string = "".join(transcripts)
    response = {"transcript": transcript_string, "metadata": metadata}
    keyframes = None
    if data.get("IncludeKeyframes") or data.get("IncludeTimes"):
        keyframes = get_keyframes(callid)
    if data.get("IncludeTimes"):
        # segments and transcripts are in the same order, one line per
        # segment, as preprocess_transcripts left them.
        response["timedTranscript"] = timed_transcript(segments, transcripts, keyframes)
    if data.get("IncludeKeyframes"):
        # What was said while each frame was up: speech, not the chat.
        response["keyframes"] = attach_said(
            keyframes, speech, preProcess, includeSpeaker, metadata, name_speaker
        )
    if include_chat:
        response["chat"] = chat_document(chat_in_text, chat_omitted)
        response["chatLinks"] = chat_links(chat_rows)
        response["chatAttachments"] = chat_attachments(
            get_chat_attachment_records(callid) if chat_rows else [], chat_rows
        )
    if data.get("IncludeSegments"):
        # Each segment's id and times, with its speaker as named: what the
        # summary's structured action items are placed on the timeline with.
        response["segments"] = segment_list(speech, chat_in_text, name_speaker)
    # Log the shape of the response rather than the response. Everything this
    # function returns is meeting content, and the counts are what is actually
    # useful when diagnosing a short or empty transcript.
    print(
        f"Fetch Transcript response: {len(transcript_string)} characters "
        f"over {len(transcripts)} segment(s)"
        + (
            f", {len(chat_in_text)} chat message(s) ({chat_omitted} left out), "
            f"{len(response['chatLinks'])} link(s), "
            f"{len(response['chatAttachments'])} attachment(s)"
            if include_chat
            else ""
        )
    )
    return response


# Test case
if __name__ == "__main__":
    lambda_handler(
        {
            "CallId": "2359fb61-f612-4fe9-bce2-839061c328f9",
            "ProcessTranscript": False,
            "LastNTurns": 20,
        },
        {},
    )
