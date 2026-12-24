# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A live streamed meeting, watched in the web UI, for test_live_meeting_ui.py.

Synthesizes a short two-channel conversation with Amazon Polly neural voices
(16 kHz PCM: two voices on the meeting channel, one on the microphone channel,
each turn well over 2.5 s), and streams it in real time to the stack's
WebSocket transcriber (``LMAWebsocketEndpoint``) as the Cognito test user, as
the Stream Audio page does. While it streams, headless Chromium signs in as
the same user and opens the meeting's page. The probe records:

* when each turn's key word first shows in the page, and which of them were
  spoken after the page had loaded, so they can only have arrived live;
* every WebSocket the page opened (``ui_browser.SocketLog``): the realtime
  WebSocket API's (``RealtimeUrl``), with the fields the page subscribed to and
  the frames it received, and any other;
* every API request the page made, by field (``ui_browser.api_operation``),
  and any request to an AppSync host;
* a question to the meeting assistant typed into the page's chat: the text of
  its answer as it grows (sampled every 150 ms), until it is complete.

The realtime mode is the stack's, or ``LMA_REALTIME_MODE`` (``poll`` makes the
page read ``changesSince`` instead of holding a WebSocket; ``ui_browser``).
The meeting is tracked for the run's cleanup (``meeting_cleanup``). Cost: one
streamed meeting of about a minute (Amazon Transcribe), Polly for about a
minute of speech, and one meeting assistant answer.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import boto3
import cognito_test_user
import meeting_cleanup
import transcriber_auth
import ui_browser
from ws_stream_probe import _mint_tokens, _outputs

RATE = 16000
GAP_S = 0.5
#: (channel, voice, text, key word). The key words are what the page is
#: searched for: plain words Amazon Transcribe spells one way.
TURNS: tuple[tuple[str, str, str, str], ...] = (
    ("left", "Joanna", "Good morning everyone, this is the weekly planning meeting for the orchard project.", "orchard"),
    ("right", "Amy", "Thanks. The first item is the pineapple shipment, which arrives on Thursday at the north warehouse.", "pineapple"),
    ("left", "Matthew", "Great. I will ask the logistics team to prepare three trucks for that delivery.", "logistics"),
    ("right", "Amy", "The second item is the budget review, which moves to next Tuesday afternoon.", "budget"),
    ("left", "Joanna", "Understood. Let us also confirm the marketing launch date before Friday.", "marketing"),
    ("right", "Amy", "I will send the calendar invitation to the whole team this afternoon.", "invitation"),
    ("left", "Matthew", "One more thing. The volunteers asked for a list of the warehouse safety rules.", "volunteers"),
    ("right", "Amy", "I can write that list. The code word for the visitors' entrance is marigold.", "entrance"),
    ("left", "Joanna", "Perfect, that settles it. Goodbye for now, and see you all next week.", "goodbye"),
)
QUESTION = "What arrives on Thursday, and where? Answer in two sentences."
PAGE_WAIT_MS = 60_000
LIVE_WAIT_S = 120
ANSWER_WAIT_S = 150
SAMPLE_S = 0.15


@dataclass
class Speech:
    stereo: bytes
    #: (start s, end s, channel, key word)
    turns: list


#: Where the conversation is synthesized when the stack's Region has no neural
#: voices (us-east-2 has none): the audio is test input, so any Region will do.
POLLY_FALLBACK_REGION = "us-east-1"


def polly_client(session: boto3.Session):
    """Polly in the stack's Region if it has the neural voices the turns use,
    otherwise in ``LMA_TEST_POLLY_REGION`` (default ``us-east-1``)."""
    voices = {voice for _channel, voice, _text, _word in TURNS}
    polly = session.client("polly")
    found = {v["Id"] for v in polly.describe_voices(Engine="neural").get("Voices", [])}
    if voices <= found:
        return polly
    region = os.environ.get("LMA_TEST_POLLY_REGION") or POLLY_FALLBACK_REGION
    return session.client("polly", region_name=region)


def synthesize(session: boto3.Session) -> Speech:
    """The conversation as interleaved 16-bit stereo PCM (left: meeting, right: microphone)."""
    polly = polly_client(session)
    left, right, turns, t = bytearray(), bytearray(), [], 2.0
    lead = bytes(int(2.0 * RATE) * 2)
    left += lead
    right += lead
    gap = bytes(int(GAP_S * RATE) * 2)
    for channel, voice, text, word in TURNS:
        pcm = polly.synthesize_speech(
            Text=text, VoiceId=voice, Engine="neural", OutputFormat="pcm", SampleRate=str(RATE)
        )["AudioStream"].read()
        silence = bytes(len(pcm))
        (left if channel == "left" else right).extend(pcm + gap)
        (right if channel == "left" else left).extend(silence + gap)
        duration = len(pcm) / 2 / RATE
        turns.append((t, t + duration, channel, word))
        t += duration + GAP_S
    tail = bytes(int(3.0 * RATE) * 2)
    left += tail
    right += tail
    stereo = bytearray()
    for i in range(0, len(left), 2):
        stereo += left[i : i + 2] + right[i : i + 2]
    return Speech(bytes(stereo), turns)


class Streamer(threading.Thread):
    """Streams the conversation in real time as one meeting, on a thread of its own."""

    def __init__(self, endpoint: str, tokens: dict, call_id: str, username: str, speech: Speech):
        super().__init__(daemon=True)
        self.endpoint, self.tokens, self.call_id, self.username, self.speech = (
            endpoint,
            tokens,
            call_id,
            username,
            speech,
        )
        self.started_at: float | None = None
        self.error: str | None = None
        self.finished = threading.Event()

    def run(self) -> None:
        try:
            asyncio.run(self._stream())
        except Exception as error:  # noqa: BLE001 - reported by the test
            self.error = f"{type(error).__name__}: {str(error)[:200]}"
        finally:
            self.finished.set()

    def spoken_by(self, offset_s: float) -> float | None:
        """The wall-clock time a point of the audio was sent, or None before streaming."""
        return None if self.started_at is None else self.started_at + offset_s

    async def _stream(self) -> None:
        chunk_ms = 100
        chunk = int(RATE * chunk_ms / 1000) * 4  # 2 channels x 2 bytes
        async with transcriber_auth.connect(self.endpoint, self.tokens, max_size=None, open_timeout=25) as ws:
            # No `channels` field: the transcriber keeps its own per-channel map under that name.
            await ws.send(
                json.dumps(
                    {
                        "callEvent": "START",
                        "callId": self.call_id,
                        "remoteSpeakerName": "Planning team",
                        "localSpeakerName": self.username,
                        "samplingRate": RATE,
                    }
                )
            )
            self.started_at = time.time()
            for index, offset in enumerate(range(0, len(self.speech.stereo), chunk)):
                await ws.send(self.speech.stereo[offset : offset + chunk])
                # Real time: the meeting is live for as long as the conversation lasts.
                delay = self.started_at + (index + 1) * chunk_ms / 1000 - time.time()
                if delay > 0:
                    await asyncio.sleep(delay)
            await ws.send(json.dumps({"callEvent": "END", "callId": self.call_id}))
            await asyncio.sleep(1.0)


def _sign_in(page, app_url: str, username: str, password: str, call_id: str) -> None:
    page.goto(f"{app_url.rstrip('/')}/#/calls/{urllib.parse.quote(call_id, safe='')}")
    page.get_by_label(re.compile("^(Username|Email)$")).first.fill(username)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in").click()
    page.get_by_text(call_id).first.wait_for(timeout=PAGE_WAIT_MS)


def _watch_words(page, streamer: Streamer, speech: Speech, seen: dict) -> None:
    """When each key word first shows in the page (wall-clock), until all have or time is up."""
    shown: dict[str, float] = {}
    deadline = time.time() + LIVE_WAIT_S
    words = [turn[3] for turn in speech.turns]
    while time.time() < deadline and len(shown) < len(words):
        text = page.inner_text("body").lower()
        now = time.time()
        for word in words:
            if word not in shown and word in text:
                shown[word] = now
        page.wait_for_timeout(250)
    seen["words_shown"] = {
        word: {
            "spoken_end": streamer.spoken_by(end),
            "shown": shown.get(word),
        }
        for (_start, end, _channel, word) in speech.turns
    }


ANSWER_DONE = re.compile(r"^\W*Complete\s*$")


def _ask(page, seen: dict) -> None:
    """Ask the meeting assistant in the page's chat, sampling its answer as it grows."""
    frame = page.frame_locator("iframe.meeting-assistant-chat")
    frame.locator("#messageInput").fill(QUESTION)
    asked = time.time()
    frame.locator("#sendButton").click()
    answer = frame.locator(".message.assistant[id^='streaming-message-']").last
    answer.wait_for(timeout=PAGE_WAIT_MS)
    samples: list[str] = []
    complete = False
    deadline = time.time() + ANSWER_WAIT_S
    while time.time() < deadline:
        try:
            text = answer.inner_text(timeout=2000).strip()
        except Exception:  # noqa: BLE001 - the element is replaced while it streams
            text = ""
        if text and (not samples or samples[-1] != text):
            samples.append(text)
        # The step the page shows when the answer is finished reads "✓ Complete";
        # a tool's own step reads "Completed <tool>", which is not the end.
        if frame.locator(".thinking-current-step", has_text=ANSWER_DONE).count():
            complete = True
            break
        time.sleep(SAMPLE_S)
    page.wait_for_timeout(1500)
    final = answer.inner_text().strip() if answer.count() else ""
    seen["answer"] = {
        "asked_at": asked,
        "complete": complete,
        "samples": len(samples),
        "growing": sum(1 for a, b in zip(samples, samples[1:], strict=False) if len(b) > len(a)),
        "first_sample": samples[0][:200] if samples else "",
        "final": final[:600],
    }


def answer_frames(sockets: list, asked_at: float) -> dict[str, Any]:
    """What the page's realtime sockets received about the answer, for diagnosis
    when it does not arrive whole: the frames on its onAddChatToken
    subscriptions after the question, by type, the time of the last one, the
    other frames, and the sockets opened or closed meanwhile."""
    chat_ids = set()
    for socket in sockets:
        for frame in socket.sent:
            try:
                message = json.loads(frame)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("field") == "onAddChatToken":
                chat_ids.add(message.get("id"))
    chat: dict[str, int] = {}
    other: dict[str, int] = {}
    last_chat = None
    for socket in sockets:
        for at, kind, sub_id in socket.frames:
            if at < asked_at:
                continue
            if sub_id in chat_ids:
                chat[kind] = chat.get(kind, 0) + 1
                last_chat = at if last_chat is None else max(last_chat, at)
            else:
                other[kind] = other.get(kind, 0) + 1
    return {
        "chat_frames": chat,
        "last_chat_frame_s": round(last_chat - asked_at, 1) if last_chat else None,
        "other_frames": other,
        "sockets_opened": sum(1 for s in sockets if s.frames and s.frames[0][0] >= asked_at),
        "sockets_closed": sum(1 for s in sockets if s.closed_at and s.closed_at >= asked_at),
    }


def run_probe(stack_name: str, region: str | None = None) -> dict[str, Any]:
    """Stream the meeting, watch it in the page, ask the assistant; what was observed."""
    from playwright.sync_api import sync_playwright  # pylint: disable=import-outside-toplevel

    session = boto3.Session(region_name=region)
    region = session.region_name
    outputs = _outputs(session.client("cloudformation"), stack_name)
    credentials = cognito_test_user.resolve(region)
    if credentials is None:
        raise cognito_test_user.CredentialsUnavailable(
            f"no Cognito test user configured — {cognito_test_user.describe_sources()}"
        )
    username, password = credentials
    pool_id = outputs.get("CognitoUserPoolTokenIssuerUrl", "").rsplit("/", 1)[-1]
    tokens = _mint_tokens(region, pool_id, outputs["CognitoUserPoolClientId"], username, password)
    app_url = outputs["ApplicationCloudfrontEndpoint"]
    realtime = outputs.get("RealtimeUrl") or ""

    speech = synthesize(session)
    call_id = f"live-ui-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}"
    meeting_cleanup.track(call_id)
    seen: dict[str, Any] = {
        "call_id": call_id,
        "realtime_mode": ui_browser.realtime_mode() or "stack",
        "realtime_url": realtime,
        "audio_s": round(len(speech.stereo) / 4 / RATE, 1),
    }
    streamer = Streamer(outputs["LMAWebsocketEndpoint"], tokens, call_id, username, speech)
    streamer.start()
    sockets = ui_browser.SocketLog()
    operations: list[str] = []
    appsync_requests: list[str] = []

    def on_request(request) -> None:
        host = urllib.parse.urlparse(request.url).hostname or ""
        if ".appsync-api." in host or ".appsync-realtime-api." in host:
            appsync_requests.append(host)
        if request.method == "POST":
            name = ui_browser.api_operation(request.url, request.post_data)
            if name:
                operations.append(name)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = ui_browser.new_context(browser, viewport={"width": 1500, "height": 1000}).new_page()
            sockets.attach(page)
            page.on("request", on_request)
            # The meeting exists once the START is processed; its page is opened then.
            deadline = time.time() + 60
            while streamer.started_at is None and time.time() < deadline and not streamer.finished.is_set():
                time.sleep(0.2)
            time.sleep(4)
            _sign_in(page, app_url, username, password, call_id)
            seen["page_loaded_at"] = time.time()
            _watch_words(page, streamer, speech, seen)
            streamer.join(timeout=LIVE_WAIT_S)
            changes_before = operations.count("changesSince")
            _ask(page, seen)
            seen["answer"]["changes_since_reads"] = operations.count("changesSince") - changes_before
            if realtime:
                seen["answer"]["realtime"] = answer_frames(sockets.to(realtime), seen["answer"]["asked_at"])
            seen["sockets"] = [
                {"host": s.host, "received": s.received, "closed": s.closed} for s in sockets.sockets
            ]
            seen["realtime_sockets"] = len(sockets.to(realtime)) if realtime else 0
            seen["realtime_frames"] = sum(s.received for s in sockets.to(realtime)) if realtime else 0
            seen["subscribed"] = sorted(set(sockets.subscribed_fields(realtime))) if realtime else []
        finally:
            browser.close()
    seen["stream_error"] = streamer.error
    seen["operations"] = sorted(set(operations))
    seen["changes_since_requests"] = operations.count("changesSince")
    seen["appsync_requests"] = sorted(set(appsync_requests))
    return seen
