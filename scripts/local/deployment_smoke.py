#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""End-to-end check of a running local deployment (docs/local-deployment.md).

1. signs in as the local user (``/local/sign-in``);
2. opens the realtime WebSocket with the ID token and subscribes to
   ``onAddTranscriptSegment`` for a new meeting;
3. opens the WebSocket transcriber with the access and ID tokens, as the web
   UI's Stream Audio page does, sends START, streams a stereo recording
   (a shipped fixture) faster than real time, and sends END;
4. requires final transcript segments with text to arrive over the realtime
   WebSocket, and the meeting to be readable with ``getCall``;
5. with ``--assistant`` (Amazon Bedrock on), asks the meeting assistant a
   question (``sendChatMessage``) and requires a complete answer over
   ``onAddChatToken``, then requires the end-of-meeting summary.

It prints a JSON summary and exits non-zero on the first failed check.

    python3 scripts/local/deployment_smoke.py [--base-url http://127.0.0.1:8787]
        [--transcriber-url ws://127.0.0.1:8081/api/v1/ws] [--assistant]

The password is read from ``LMA_LOCAL_SMOKE_PASSWORD``. ``--host-header``
names the server as the browser does when the smoke runs on the deployment's
own network (``./lma-local smoke``), where it reaches the server as ``lma``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_WAV = (
    REPO / "utilities" / "load-simulator" / "lma_load" / "fixtures" / "stereo-demo-call.wav"
)


class SmokeFailed(AssertionError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailed(message)


def frames_of(message: dict, subscription: str, field: str) -> list:
    """The ``field`` payloads a realtime frame carries for ``subscription``."""
    if message.get("type") != "data" or message.get("id") != subscription:
        return []
    items = message.get("batch") or [message]
    found = []
    for item in items:
        data = item.get("data") or {}
        value = data.get(field, data)
        if isinstance(value, dict):
            found.append(value)
    return found


async def run(args: argparse.Namespace) -> dict:
    import aiohttp  # noqa: PLC0415

    summary: dict = {"checks": []}
    headers = {"Host": args.host_header} if args.host_header else {}
    origin = f"http://{args.host_header}" if args.host_header else args.base_url
    password = os.environ.get("LMA_LOCAL_SMOKE_PASSWORD", "")
    check(bool(password), "LMA_LOCAL_SMOKE_PASSWORD is not set")
    call_id = f"local-smoke-{uuid.uuid4().hex[:8]}"
    summary["callId"] = call_id
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)

    async with aiohttp.ClientSession(timeout=timeout) as http:

        async def post(path: str, body: dict, token: str | None = None) -> tuple:
            request_headers = {**headers, "Origin": origin, "Content-Type": "application/json"}
            if token:
                request_headers["Authorization"] = token
            async with http.post(
                f"{args.base_url}{path}", json=body, headers=request_headers
            ) as response:
                return response.status, await response.json(content_type=None)

        # 1. health and sign-in
        async with http.get(f"{args.base_url}/local/health", headers=headers) as response:
            health = await response.json(content_type=None)
            check(response.status == 200, f"health: HTTP {response.status}")
        summary["health"] = health
        status, refused = await post(
            "/local/sign-in", {"username": "admin", "password": password + "x"}
        )
        check(status == 401, f"a wrong password is refused with 401, not {status}")
        status, tokens = await post("/local/sign-in", {"username": "admin", "password": password})
        check(status == 200 and tokens.get("idToken"), f"sign-in: HTTP {status} {tokens}")
        id_token, access_token = tokens["idToken"], tokens["accessToken"]
        summary["checks"].append("signed in")

        # 2. the realtime WebSocket
        realtime_url = args.base_url.replace("http", "ws", 1) + "/ws?client=ui"
        realtime = await http.ws_connect(
            realtime_url,
            protocols=("lma-realtime", f"lma-realtime.id-token.{id_token}"),
            headers={**headers, "Origin": origin},
            heartbeat=20,
        )
        await realtime.send_str(
            json.dumps(
                {
                    "action": "subscribe",
                    "id": "segments",
                    "field": "onAddTranscriptSegment",
                    "args": {"CallId": call_id},
                }
            )
        )
        ack = json.loads((await realtime.receive(timeout=15)).data)
        check(ack.get("type") == "ack" and ack.get("id") == "segments", f"subscribe: {ack}")
        summary["checks"].append("subscribed to onAddTranscriptSegment")

        segments: list = []
        chat: list = []

        async def listen() -> None:
            async for message in realtime:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                frame = json.loads(message.data)
                segments.extend(frames_of(frame, "segments", "onAddTranscriptSegment"))
                chat.extend(frames_of(frame, "chat", "onAddChatToken"))

        listener = asyncio.create_task(listen())

        # 3. stream a recording through the transcriber
        transcriber = await http.ws_connect(
            args.transcriber_url,
            protocols=(
                "lma-transcriber",
                f"lma-transcriber.access-token.{access_token}",
                f"lma-transcriber.id-token.{id_token}",
            ),
            headers={"Origin": origin},
            max_msg_size=0,
        )
        with wave.open(str(args.wav), "rb") as recording:
            rate = recording.getframerate()
            check(
                recording.getnchannels() == 2 and recording.getsampwidth() == 2,
                "the fixture is 16-bit stereo",
            )
            await transcriber.send_str(
                json.dumps(
                    {
                        "callEvent": "START",
                        "callId": call_id,
                        "remoteSpeakerName": "Smoke Remote",
                        "localSpeakerName": "Smoke Local",
                        "samplingRate": rate,
                        "clientType": "STREAM_AUDIO",
                    }
                )
            )
            chunk = int(rate * 0.2)
            started = time.monotonic()
            while time.monotonic() - started < args.seconds / args.speed:
                frames = recording.readframes(chunk)
                if not frames:
                    break
                await transcriber.send_bytes(frames)
                await asyncio.sleep(0.2 / args.speed)
        await transcriber.send_str(json.dumps({"callEvent": "END", "callId": call_id}))
        await asyncio.sleep(1)
        await transcriber.close()
        summary["checks"].append(f"streamed {args.seconds:.0f} s of audio at {rate} Hz")

        # 4. transcript segments over the realtime WebSocket
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            finals = [
                s
                for s in segments
                if not s.get("IsPartial") and (s.get("Transcript") or "").strip()
            ]
            if len(finals) >= args.min_segments:
                break
            await asyncio.sleep(1)
        finals = [
            s for s in segments if not s.get("IsPartial") and (s.get("Transcript") or "").strip()
        ]
        summary["segments"] = {"received": len(segments), "final": len(finals)}
        summary["transcript"] = " ".join(s["Transcript"] for s in finals)[:400]
        check(
            len(finals) >= args.min_segments,
            f"{len(finals)} final transcript segments arrived over the realtime WebSocket "
            f"({len(segments)} frames); expected at least {args.min_segments}",
        )
        summary["checks"].append(
            f"{len(finals)} final transcript segments over the realtime WebSocket"
        )
        status, call = await post("/op/getCall", {"arguments": {"CallId": call_id}}, id_token)
        check(
            status == 200 and (call or {}).get("CallId") == call_id,
            f"getCall: HTTP {status} {call}",
        )
        summary["meetingStatus"] = call.get("Status")
        summary["checks"].append("getCall reads the meeting")

        # 5. the meeting assistant
        if args.assistant:
            status, sent = await post(
                "/op/sendChatMessage",
                {
                    "arguments": {
                        "input": {
                            "CallId": call_id,
                            "Message": "In one sentence, what is this meeting about?",
                            "ConversationHistory": [],
                        }
                    }
                },
                id_token,
            )
            check(
                status == 200 and (sent or {}).get("MessageId"),
                f"sendChatMessage: HTTP {status} {sent}",
            )
            message_id = sent["MessageId"]
            await realtime.send_str(
                json.dumps(
                    {
                        "action": "subscribe",
                        "id": "chat",
                        "field": "onAddChatToken",
                        "args": {"CallId": call_id, "MessageId": message_id},
                    }
                )
            )
            deadline = time.monotonic() + args.wait
            while time.monotonic() < deadline and not any(t.get("IsComplete") for t in chat):
                await asyncio.sleep(1)
            complete = [t for t in chat if t.get("IsComplete")]
            answer = (complete[-1].get("Token") if complete else "") or ""
            summary["assistant"] = {"tokens": len(chat), "answer": answer[:400]}
            check(
                bool(complete) and answer.strip(),
                f"no complete assistant answer ({len(chat)} tokens)",
            )
            summary["checks"].append("the meeting assistant answered")

            # The end-of-meeting summary, written by Amazon Bedrock after END.
            deadline = time.monotonic() + args.wait
            state: dict = {}
            while time.monotonic() < deadline:
                status, call = await post(
                    "/op/getCall", {"arguments": {"CallId": call_id}}, id_token
                )
                try:
                    state = json.loads((call or {}).get("CallSummaryState") or "{}")
                except ValueError:
                    state = {}
                # "idle": a summary was produced (call_event_processor's
                # _summary_outcome_state); any status but "running" or
                # "pending" is final.
                if state.get("status") and state.get("status") not in ("running", "pending"):
                    break
                await asyncio.sleep(3)
            summary["summaryState"] = state.get("status")
            text = (call or {}).get("CallSummaryText") or ""
            check(
                state.get("status") == "idle" and bool(text),
                f"the meeting summary is {state or 'not written'}",
            )
            summary["checks"].append("the meeting summary was generated")

        listener.cancel()
        await realtime.close()
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8787")
    parser.add_argument("--transcriber-url", default="ws://127.0.0.1:8081/api/v1/ws")
    parser.add_argument(
        "--host-header", default="", help="the Host the server is named by (on the compose network)"
    )
    parser.add_argument(
        "--wav", type=Path, default=Path(os.environ.get("LMA_LOCAL_SMOKE_WAV", DEFAULT_WAV))
    )
    parser.add_argument(
        "--seconds", type=float, default=40.0, help="how much of the recording to stream"
    )
    parser.add_argument("--speed", type=float, default=2.0, help="how much faster than real time")
    parser.add_argument("--wait", type=float, default=120.0, help="seconds to wait for results")
    parser.add_argument("--min-segments", type=int, default=2)
    parser.add_argument("--assistant", action="store_true", help="also ask the meeting assistant")
    args = parser.parse_args(argv)
    try:
        summary = asyncio.run(run(args))
    except SmokeFailed as failed:
        print(json.dumps({"result": "FAILED", "reason": str(failed)}, indent=2))
        return 1
    summary["result"] = "PASSED"
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
