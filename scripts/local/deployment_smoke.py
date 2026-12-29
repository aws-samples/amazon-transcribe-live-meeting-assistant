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
   WebSocket, and the meeting to be readable with ``getCall``; when the
   deployment's meeting consent mode is not off, START carries Stream Audio's
   consent step, and the meeting's consent record must hold it;
5. creates an MCP API key as the MCP Servers page does (``generateMCPApiKey``),
   connects to ``/mcp`` with an MCP client (the ``mcp`` package's streamable
   HTTP client), lists the tools, calls ``list_meetings`` and requires the
   meeting in its answer with ``hasTranscript``; requires a request with no
   key, a wrong key or a browser page's other origin to be refused; then
   revokes the key;
6. with ``--assistant`` (Amazon Bedrock on), asks the meeting assistant a
   question (``sendChatMessage``) and requires a complete answer over
   ``onAddChatToken``, then requires the end-of-meeting summary;
7. with ``--assistant`` and ``--stream-url`` (the server's internal stream
   endpoint), writes a scripted meeting into the call data stream and requires
   each AI feature a local deployment turns on to have done its work
   (``ai_smoke``): the wake phrase, live guidance, whiteboards (read promptly
   while their runs go on), the agenda, speaker naming and the summary, whose
   action items and topics ``get_meeting_summary`` must list over MCP.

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
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
STREAM_NAME = "lma-local-call-data"
#: The longest a listMeetingWhiteboards call may take while whiteboard runs go on.
WHITEBOARD_READ_SECONDS = 15.0
DEFAULT_WAV = (
    REPO / "utilities" / "load-simulator" / "lma_load" / "fixtures" / "stereo-demo-call.wav"
)


class SmokeFailed(AssertionError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailed(message)


def mcp_client_transport(url: str, headers: dict) -> Any:
    """The ``mcp`` package's streamable HTTP client transport to ``url``.

    mcp 2.x renamed ``streamablehttp_client`` to ``streamable_http_client`` and
    takes the request headers on the HTTP client it is given; earlier releases
    take them directly.
    """
    import contextlib  # noqa: PLC0415

    try:
        from mcp.client.streamable_http import (  # noqa: PLC0415
            create_mcp_http_client,
            streamable_http_client,
        )
    except ImportError:
        from mcp.client.streamable_http import streamablehttp_client  # noqa: PLC0415

        return streamablehttp_client(url=url, headers=headers)

    @contextlib.asynccontextmanager
    async def transport():
        async with create_mcp_http_client(headers=headers) as http_client:
            async with streamable_http_client(url, http_client=http_client) as streams:
                yield streams

    return transport()


def tool_answer(result: Any) -> Any:
    """An MCP tool call's answer, from its text content (JSON when it is JSON)."""
    text = " ".join(getattr(c, "text", "") for c in result.content)
    # isError in mcp 1.x, is_error in 2.x.
    failed = getattr(result, "is_error", getattr(result, "isError", False))
    check(not failed, f"the MCP tool call failed: {text[:300]}")
    try:
        return json.loads(text)
    except ValueError:
        return text


async def with_mcp_key(
    http: Any, post: Callable, base_url: str, headers: dict, id_token: str, use: Callable
) -> Any:
    """``await use(session, key)`` with an MCP client session on a key made for it,
    revoked afterwards; None when the local user already has a key (one per user,
    and the smoke test does not revoke one it did not make)."""
    from mcp import ClientSession  # noqa: PLC0415

    status, keys = await post("/op/listMCPApiKeys", {"arguments": {}}, id_token)
    check(status == 200 and isinstance(keys, list), f"listMCPApiKeys: HTTP {status} {keys}")
    if keys:
        return None
    status, made = await post("/op/generateMCPApiKey", {"arguments": {"scope": "read"}}, id_token)
    check(
        status == 200 and str((made or {}).get("keyValue", "")).startswith("lma_"),
        f"generateMCPApiKey: HTTP {status} {made}",
    )
    key, prefix = made["keyValue"], made["keyPrefix"]
    try:
        # The checks are made after the client closes: inside its task groups
        # a failed check would be reported as an exception group.
        async with mcp_client_transport(
            f"{base_url}/mcp", {**headers, "x-api-key": key}
        ) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                hello = await session.initialize()
                answers = await use(session, key)
    except BaseException:
        # The key is revoked either way; the first failure is the one reported.
        try:
            await post("/op/revokeMCPApiKey", {"arguments": {"keyPrefix": prefix}}, id_token)
        except Exception:  # noqa: BLE001, S110 - the failure above is the one to report
            pass
        raise
    status, revoked = await post(
        "/op/revokeMCPApiKey", {"arguments": {"keyPrefix": prefix}}, id_token
    )
    check(status == 200 and revoked is True, f"revokeMCPApiKey: HTTP {status} {revoked}")
    return {"key": key, "prefix": prefix, "hello": hello, "answers": answers}


async def check_mcp(
    http: Any, post: Callable, base_url: str, headers: dict, id_token: str, call_id: str
) -> dict:
    """Step 5: an MCP client on the local MCP server, with a key made for it."""
    url = f"{base_url}/mcp"
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    async def use(session: Any, key: str) -> dict:
        refusals = {
            "no key": {},
            "a wrong key": {"x-api-key": "lma_00000000-0000-0000-0000-000000000000"},
            "another origin": {"x-api-key": key, "Origin": "http://example.com"},
        }
        for reason, extra in refusals.items():
            async with http.post(url, json=ping, headers={**headers, **extra}) as response:
                check(
                    response.status == 403,
                    f"an MCP request with {reason} is refused with 403, not {response.status}",
                )
        return {
            "tools": await session.list_tools(),
            "listed": await session.call_tool("list_meetings", {}),
        }

    made = await with_mcp_key(http, post, base_url, headers, id_token, use)
    if made is None:
        return {"skipped": "the local user already has an MCP API key"}
    names = sorted(tool.name for tool in made["answers"]["tools"].tools)
    check("list_meetings" in names, f"tools/list has no list_meetings: {names}")
    listed = tool_answer(made["answers"]["listed"])
    meetings = (listed or {}).get("meetings") if isinstance(listed, dict) else None
    entry = next((m for m in meetings or [] if m.get("meetingId") == call_id), None)
    check(entry is not None, f"list_meetings does not list {call_id}: {str(listed)[:300]}")
    # The meeting was transcribed (its audio is not recorded locally).
    check(entry.get("hasTranscript") is True, f"list_meetings says no transcript: {entry}")
    info = getattr(made["hello"], "server_info", None) or getattr(made["hello"], "serverInfo", None)
    # A revoked key is refused.
    async with http.post(url, json=ping, headers={**headers, "x-api-key": made["key"]}) as response:
        check(response.status == 403, f"a revoked key is refused with 403, not {response.status}")
    return {
        "keyPrefix": made["prefix"],
        "server": getattr(info, "name", ""),
        "tools": len(names),
        "listedMeeting": True,
        "hasTranscript": True,
    }


async def check_mcp_summary(
    http: Any, post: Callable, base_url: str, headers: dict, id_token: str, call_id: str
) -> dict:
    """Step 7: ``get_meeting_summary`` lists the summary's action items and topics."""

    async def use(session: Any, _key: str) -> Any:
        return await session.call_tool("get_meeting_summary", {"meetingId": call_id})

    made = await with_mcp_key(http, post, base_url, headers, id_token, use)
    if made is None:
        return {"skipped": "the local user already has an MCP API key"}
    answer = tool_answer(made["answers"])
    answer = answer if isinstance(answer, dict) else {}
    return {"actionItems": answer.get("actionItems") or [], "topics": answer.get("topics") or []}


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

        # The deployment's meeting consent mode, as Stream Audio reads it.
        status, defaults = await post("/op/getMeetingConsentDefaults", {"arguments": {}}, id_token)
        check(status == 200, f"getMeetingConsentDefaults: HTTP {status} {defaults}")
        consent_mode = str((defaults or {}).get("Mode") or "off")
        summary["consentMode"] = consent_mode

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
            start = {
                "callEvent": "START",
                "callId": call_id,
                "remoteSpeakerName": "Smoke Remote",
                "localSpeakerName": "Smoke Local",
                "samplingRate": rate,
                "clientType": "STREAM_AUDIO",
            }
            if consent_mode in ("notify", "opt_in"):
                # The consent step, as Stream Audio sends it with START.
                start["consent"] = {
                    "mode": consent_mode,
                    "confirmed": True,
                    "method": "verbal",
                    "noticeText": "This meeting is recorded and transcribed (local smoke test).",
                    "lmaUser": "admin",
                    "meetingName": call_id,
                    "client": "Stream Audio/Video",
                }
            await transcriber.send_str(json.dumps(start))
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
        if consent_mode in ("notify", "opt_in"):
            # The transcriber recorded the consent step through its own API function.
            status, consent = await post(
                "/op/getMeetingConsent", {"arguments": {"CallId": call_id}}, id_token
            )
            record = (consent or {}).get("Consent") or {}
            check(
                status == 200
                and record.get("Mode") == consent_mode
                and record.get("NoticePostedAt"),
                f"getMeetingConsent: HTTP {status} {consent}",
            )
            summary["checks"].append(
                f"consent recorded by the transcriber: {record.get('Mode')} {record.get('Status')}"
            )
        summary["meetingStatus"] = call.get("Status")
        summary["checks"].append("getCall reads the meeting")

        # 5. the MCP server, with an MCP API key and an MCP client
        summary["mcp"] = await check_mcp(http, post, args.base_url, headers, id_token, call_id)
        summary["checks"].append(
            "MCP: " + (summary["mcp"].get("skipped") or "a client listed the tools and the meeting")
        )

        # 6. the meeting assistant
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

        # 7. every AI feature, on a scripted meeting written into the stream
        if args.assistant and args.stream_url:
            import ai_smoke  # noqa: PLC0415

            features = await ai_smoke.check_ai_features(
                http, post, args.stream_url, tokens, args.wait * 3, STREAM_NAME
            )
            summary["aiFeatures"] = features
            check(not features["missing"], f"AI features with no Bedrock use: {features}")
            check(
                features["speakerNames"] == ["Maria", "Daniel"],
                f"the speakers were not named: {features}",
            )
            check(features["agenda"], f"no agenda was derived: {features}")
            check(features["wakePhraseAnswer"], f"the wake phrase was not answered: {features}")
            check(features["whiteboardPanelsWritten"], f"the whiteboard is empty: {features}")
            check(features["summary"], f"no summary: {features}")
            # A whiteboard run calls the API for fields its own function serves;
            # those calls, and the smoke test's reads beside them, are answered
            # at once, not after the run (30 s and more while it waited for itself).
            check(
                features["whiteboardListSecondsMax"] < WHITEBOARD_READ_SECONDS,
                f"listMeetingWhiteboards took {features['whiteboardListSecondsMax']} s",
            )
            mcp_summary = await check_mcp_summary(
                http, post, args.base_url, headers, id_token, features["callId"]
            )
            summary["aiFeatures"]["mcpSummary"] = mcp_summary
            if not mcp_summary.get("skipped"):
                check(
                    mcp_summary["actionItems"] and mcp_summary["topics"],
                    f"get_meeting_summary lists no action items or no topics: {mcp_summary}",
                )
            summary["checks"].append(
                "AI features: wake phrase, live guidance, whiteboards, agenda, speaker naming "
                "and summary, with its action items and topics over MCP"
            )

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
    parser.add_argument(
        "--stream-url",
        default="",
        help="the server's internal stream endpoint, for the AI features' scripted meeting",
    )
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
