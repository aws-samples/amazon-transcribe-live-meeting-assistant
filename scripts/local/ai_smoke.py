# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The AI features of a running local deployment, end to end (step 7 of
``deployment_smoke.py``, with Amazon Bedrock on).

A recording long enough for every feature would make the smoke test slow, so
this step writes a scripted meeting's transcript straight into the call data
stream, in the records the transcriber writes (``START``, finished
``ADD_TRANSCRIPT_SEGMENT`` records with diarized ``Speaker`` labels, ``END``),
on the server's internal stream endpoint. Everything after the stream is the
deployed code, as for audio. The meeting is about seven minutes long on its own
timeline, its speakers introduce themselves without being named, it makes
decisions and leaves an open question, and one speaker says the wake phrase.

It then requires, from the meeting's cost record (``getCallCost``, which lists
the Amazon Bedrock use of each feature) and from the meeting itself:

* ``MeetingAssistant``: the assistant answered the wake phrase, in the
  transcript as the assistant's segment;
* ``LiveGuidance``: live guidance read the meeting;
* ``MeetingWhiteboards``: the default whiteboard was written, and reading the
  meeting's whiteboards was answered promptly while its runs went on;
* ``AgendaDerivation``: an agenda was derived;
* ``SpeakerNaming``: the speakers were named from what they said;
* ``Summary``: the summary was written.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Any, Callable

#: Each feature's metering context, as getCallCost reports it.
FEATURES = (
    "MeetingAssistant",
    "LiveGuidance",
    "MeetingWhiteboards",
    "AgendaDerivation",
    "SpeakerNaming",
    "Summary",
)
#: (speaker, text): two people on one microphone, told apart by the speech
#: engine's voice separation, as Stream Audio labels them with Identify separate
#: speakers ticked: the channel's name and a voice id, not a person's name.
VOICE = {"Speaker 1": "Me (spk_0)", "Speaker 2": "Me (spk_1)"}
SCRIPT = (
    ("Speaker 1", "Hi everyone, I'm Maria Lopez and I lead product marketing for the app."),
    ("Speaker 2", "Thanks Maria. I'm Daniel Kim, I run the mobile engineering team."),
    (
        "Speaker 1",
        "Today we need to decide the launch date for the new mobile app and who owns "
        "the press release.",
    ),
    (
        "Speaker 2",
        "Engineering can be code complete by March 3rd if we leave offline mode out of "
        "the first release.",
    ),
    (
        "Speaker 1",
        "Leaving offline mode out is fine with me. Let's decide: we launch on March 17th.",
    ),
    ("Speaker 2", "Agreed, March 17th it is. I will own the release checklist."),
    ("Speaker 1", "I will write the press release and share a draft by March 5th."),
    (
        "Speaker 2",
        "Open question: do we need a security review before launch? I think legal will ask "
        "for one.",
    ),
    ("Speaker 1", "Good point, we don't know yet. Let's ask legal this week."),
    ("Speaker 2", "The budget for the launch campaign is fifty thousand dollars."),
    ("Speaker 1", "Right, fifty thousand, and most of it goes to social media ads."),
    ("Speaker 2", "One risk is that the app store review can take up to a week."),
    ("Speaker 1", "Then we submit the build by March 10th at the latest."),
    ("Speaker 2", "OK assistant, what launch date did we agree on?"),
    (
        "Speaker 1",
        "Let's also compare two ad partners, Acme Ads and Beta Media, on price and reach.",
    ),
    ("Speaker 2", "Acme Ads is cheaper, and Beta Media has the better reach."),
    ("Speaker 1", "We'll go with Acme Ads for the first month and review after that."),
    ("Speaker 2", "Decision noted. Who tells the support team about the launch?"),
    ("Speaker 1", "I'll brief the support team next Monday."),
    ("Speaker 2", "Great, I think that's everything for today. Thanks Maria."),
    ("Speaker 1", "Thanks Daniel, talk next week."),
)
#: Seconds of meeting time per line: the script spans more than the agenda's
#: shipped autoDeriveAfterSeconds (test_the_scripted_meeting_is_long_enough_for_every_feature).
SECONDS_PER_LINE = 22.0


def _record(event: dict, tokens: dict) -> dict:
    return {
        **event,
        "AccessToken": tokens["accessToken"],
        "IdToken": tokens["idToken"],
    }


def meeting_records(call_id: str, tokens: dict, now: Callable[[], str]) -> list:
    """The transcriber's records for the scripted meeting, in order."""
    records = [
        _record(
            {
                "EventType": "START",
                "CallId": call_id,
                "CustomerPhoneNumber": "Other Participant",
                "SystemPhoneNumber": "System",
                "AgentId": "Me",
                "CreatedAt": now(),
            },
            tokens,
        )
    ]
    for index, (speaker, text) in enumerate(SCRIPT):
        start = index * SECONDS_PER_LINE
        records.append(
            _record(
                {
                    "EventType": "ADD_TRANSCRIPT_SEGMENT",
                    "CallId": call_id,
                    "Channel": "AGENT",
                    "SegmentId": f"{call_id}-{index:03d}",
                    "StartTime": start,
                    "EndTime": start + SECONDS_PER_LINE - 2,
                    "Transcript": text,
                    "IsPartial": False,
                    "CreatedAt": now(),
                    "UpdatedAt": now(),
                    "Speaker": VOICE[speaker],
                },
                tokens,
            )
        )
    records.append(
        _record(
            {
                "EventType": "END",
                "CallId": call_id,
                "CustomerPhoneNumber": "Other Participant",
                "SystemPhoneNumber": "System",
            },
            tokens,
        )
    )
    return records


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())


def _contexts(cost: Any) -> set:
    return {t.get("Context") for t in (cost or {}).get("ContextTotals") or [] if t.get("Cost")}


async def check_ai_features(
    http: Any, post: Callable, stream_url: str, tokens: dict, wait: float, stream_name: str
) -> dict:
    """Write the scripted meeting into the stream and require every feature's work."""
    call_id = f"local-ai-smoke-{uuid.uuid4().hex[:8]}"
    id_token = tokens["idToken"]
    records = meeting_records(call_id, tokens, _now)

    async def put(record: dict) -> None:
        body = {
            "StreamName": stream_name,
            "PartitionKey": call_id,
            "Data": base64.b64encode(json.dumps(record).encode()).decode(),
        }
        async with http.post(
            stream_url,
            data=json.dumps(body),
            headers={
                "X-Amz-Target": "Kinesis_20131202.PutRecord",
                "Content-Type": "application/x-amz-json-1.1",
            },
        ) as response:
            if response.status != 200:
                raise AssertionError(f"PutRecord: HTTP {response.status} {await response.text()}")

    # The START first, so the meeting exists before its segments; the segments
    # as a meeting produces them, a little apart, so live passes see them come.
    await put(records[0])
    await asyncio.sleep(2)
    for record in records[1:-1]:
        await put(record)
        await asyncio.sleep(0.5)
    # Time for the assistant to answer the wake phrase before the meeting ends.
    await asyncio.sleep(15)
    await put(records[-1])

    deadline = time.monotonic() + wait
    found: set = set()
    call: dict = {}
    boards: dict = {}
    board_reads: list = []
    while time.monotonic() < deadline:
        _status, cost = await post("/op/getCallCost", {"arguments": {"CallId": call_id}}, id_token)
        found = _contexts(cost)
        _status, call = await post("/op/getCall", {"arguments": {"CallId": call_id}}, id_token)
        started = time.monotonic()
        _status, boards = await post(
            "/op/listMeetingWhiteboards", {"arguments": {"CallId": call_id}}, id_token
        )
        board_reads.append(time.monotonic() - started)
        if set(FEATURES) <= found and (call or {}).get("CallSummaryText"):
            break
        await asyncio.sleep(5)
    call = call or {}
    written = [
        panel.get("Title")
        for board in (boards or {}).get("Items") or []
        for panel in board.get("Panels") or []
        if (panel.get("Content") or "").strip()
    ]
    identities = call.get("SpeakerIdentities") or ""
    answers: list = []
    token = None
    while True:
        arguments = {"callId": call_id, **({"nextToken": token} if token else {})}
        _status, page = await post("/op/getTranscriptSegments", {"arguments": arguments}, id_token)
        page = page if isinstance(page, dict) else {}
        answers.extend(
            item.get("Transcript") or ""
            for item in page.get("TranscriptSegments") or page.get("Items") or []
            if item.get("Channel") == "AGENT_ASSISTANT"
        )
        token = page.get("nextToken") or page.get("NextToken")
        if not token:
            break
    result = {
        "callId": call_id,
        "featuresUsingBedrock": sorted(found),
        "missing": [f for f in FEATURES if f not in found],
        "speakerNames": [n for n in ("Maria", "Daniel") if n in identities],
        "wakePhraseAnswer": next((a.strip()[:200] for a in answers if a.strip()), ""),
        "agenda": bool((call.get("Agenda") or "").strip()),
        "whiteboardPanelsWritten": written,
        # The slowest listMeetingWhiteboards call while the meeting's runs went on.
        "whiteboardListSecondsMax": round(max(board_reads, default=0.0), 1),
        "summary": bool(call.get("CallSummaryText")),
    }
    return result


__all__ = ["FEATURES", "SCRIPT", "check_ai_features", "meeting_records"]
