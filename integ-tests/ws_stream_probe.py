# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""End-to-end WebSocket audio streaming probe (the transcriber front door).

Connects to the live transcriber WebSocket exactly like the browser Stream Audio
tab / the utilities/websocket-client does — mints a real Cognito access token
(SRP), opens wss://.../api/v1/ws, sends a START control message, streams a REAL
stereo WAV file at real-time pace, sends END, then verifies the full pipeline:

    WS upgrade holds  ->  the speech engine produces segments  ->  Kinesis  ->
    CallEventProcessor  ->  DynamoDB (meeting row `c#<id>` + transcript segments
    `trs#<id>`).

The speech engine is the one the stack gives Stream Audio: Amazon Transcribe by
default, or the ASR MicroVM engine where the stack has it and an admin moved the
source onto it. ``start_fields={"asrEngine": "microvm"}`` asks for the MicroVM
engine for this meeting alone, as the desktop apps' --asr-engine does. The
result's ``transcription_engine`` is the engine the meeting record names.

This exercises, in one shot, every regression this batch hit:
  * @fastify/websocket 11 upgrade ordering (a 500 here => connection drops)
  * fastify 5 boot / audio handling
  * gql 3.5 <-> AppSync (a gql-4 break => no meeting / no segments written)

Requires a Cognito user's credentials, from LMA_TEST_USERNAME / LMA_TEST_PASSWORD
or from a Secrets Manager secret named by LMA_TEST_USER_SECRET_ID — see
cognito_test_user.py.
Uses a bundled real WAV (utilities/load-simulator/lma_load/fixtures/stereo-16k-30s.wav)
by default; override with LMA_TEST_WAV.

Depends on `pycognito` and `websockets` (see integ-tests/requirements.txt). The
test that uses this probe skips if they're absent.

Standalone:
    LMA_TEST_USERNAME=you@x LMA_TEST_PASSWORD=... \
      AWS_PROFILE=default python integ-tests/ws_stream_probe.py lma-integtest1
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

import boto3
import meeting_cleanup

import cognito_test_user
import transcriber_auth

# Default real audio fixture: a two-speaker call recording (8 kHz stereo) that
# Amazon Transcribe turns into real transcript segments. NB the sibling
# stereo-16k-30s.wav is synthetic tone bursts (won't transcribe) — do not use it
# here. We stream only the first LMA_TEST_STREAM_SECONDS of this ~5min clip.
_DEFAULT_WAV = (
    Path(__file__).resolve().parent.parent
    / "utilities/load-simulator/lma_load/fixtures/stereo-demo-call.wav"
)
_STREAM_SECONDS = float(os.environ.get("LMA_TEST_STREAM_SECONDS", "25"))


def _outputs(cfn, stack_name: str) -> dict:
    outs = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]["Outputs"]
    return {o["OutputKey"]: o["OutputValue"] for o in outs}



def _stack_resources(cfn, stack_name):
    """Every resource summary of a stack.

    ListStackResources returns at most 100 resources per page, and the AI
    nested stack has more than that, so a single call can miss the table.
    """
    return [
        r
        for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack_name)
        for r in page["StackResourceSummaries"]
    ]

def _event_sourcing_table(cfn, stack_name: str) -> str:
    resources = _stack_resources(cfn, stack_name)
    ai_stack = next(
        (r["PhysicalResourceId"] for r in resources if r["LogicalResourceId"] == "AISTACK"),
        None,
    )
    if not ai_stack:
        raise RuntimeError("AISTACK nested stack not found")
    ai_resources = _stack_resources(cfn, ai_stack)
    for r in ai_resources:
        if r["LogicalResourceId"] == "EventSourcingTable":
            return r["PhysicalResourceId"]
    raise RuntimeError("EventSourcingTable not found in AISTACK")


def _mint_tokens(region: str, pool_id: str, client_id: str, username: str, password: str) -> dict:
    """Mint Cognito tokens via SRP (the app client typically only allows SRP)."""
    from pycognito import Cognito

    u = Cognito(pool_id, client_id, username=username, user_pool_region=region)
    u.authenticate(password=password)
    return {"access": u.access_token, "id": u.id_token, "refresh": u.refresh_token}


async def _stream_wav(ws_url: str, tokens: dict, call_id: str, wav_path: Path,
                      agent_id: str, max_seconds: float = 35.0,
                      start_fields: dict | None = None) -> str:
    """Stream a real WAV over the websocket at ~real-time pace. Returns final state."""
    wav = wave.open(str(wav_path), "rb")
    rate = wav.getframerate()
    channels = wav.getnchannels()
    sampwidth = wav.getsampwidth()
    chunk_ms = 200
    frames_per_chunk = int(rate * chunk_ms / 1000)

    async with transcriber_auth.connect(ws_url, tokens, max_size=None, open_timeout=25) as ws:
        # NB: do NOT send a `channels` field. The transcriber's CallMetaData
        # uses `channels` as an internal per-channel speaker map (channels['ch_0']
        # = {...}); the browser UI omits it and the transcriber initializes it.
        # Sending `channels: 2` (a count) makes processTranscriptionResults crash
        # with "Cannot create property 'ch_0' on number '2'" and produce zero
        # transcript segments. `channels` (the WAV channel count) is only used
        # locally below to pace/log; it is intentionally not in the START message.
        _ = channels
        await ws.send(json.dumps({
            "callEvent": "START",
            "callId": call_id,
            "remoteSpeakerName": "WS Probe",
            "localSpeakerName": agent_id,
            "samplingRate": rate,
            **(start_fields or {}),
        }))

        deadline = time.monotonic() + max_seconds
        while time.monotonic() < deadline:
            frames = wav.readframes(frames_per_chunk)
            if not frames:
                break
            await ws.send(frames)  # binary PCM
            # Pace slightly faster than real time (half the chunk duration). The
            # transcriber buffers audio in a BlockStream before forwarding to
            # Transcribe; strict real-time pacing over a short clip can leave the
            # last partial block un-flushed. Faster pacing keeps Transcribe fed
            # without overrunning it.
            await asyncio.sleep(chunk_ms / 2000.0)

        state = ws.state.name
        # END carries no samplingRate, as the synthetic meeting kit's does: the
        # recording's header must come from the START (test_recording_header.py).
        await ws.send(json.dumps({"callEvent": "END", "callId": call_id}))
        # brief grace so the END is flushed before we close
        await asyncio.sleep(1.0)
        return state


def _count_segments(ddb, table: str, call_id: str) -> int:
    resp = ddb.query(
        TableName=table,
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": {"S": f"trs#{call_id}"}},
        Select="COUNT",
    )
    return resp.get("Count", 0)


def _meeting_record(ddb, table: str, call_id: str) -> dict | None:
    """The meeting row ``c#<id>``, or None while it has not been written."""
    pk = f"c#{call_id}"
    return ddb.get_item(TableName=table, Key={"PK": {"S": pk}, "SK": {"S": pk}}).get("Item")


def _meeting_exists(ddb, table: str, call_id: str) -> bool:
    return _meeting_record(ddb, table, call_id) is not None


#: The meeting record's TranscriptionEngine values (capture-context.ts in the
#: transcriber), and where each engine's own log lines are.
_ENGINES = {
    "TRANSCRIBE": (
        "Amazon Transcribe",
        "the transcriber log's [TRANSCRIBING] lines for this meeting",
    ),
    "MICROVM_ASR": (
        "the ASR MicroVM engine",
        "the transcriber log's [ASR] lines for this meeting and the MicroVM's runtime "
        "log group (/aws/lambda-microvms/...)",
    ),
}


def transcription_engine(record: dict | None) -> str | None:
    """The engine the meeting record names (TRANSCRIBE or MICROVM_ASR), if any.

    The transcriber writes it with the meeting's start, and writes it again when
    another engine takes the meeting over (a MicroVM that could not start falls
    back to Amazon Transcribe), so it names the engine that transcribed it.
    """
    if not record:
        return None
    return (record.get("TranscriptionEngine") or {}).get("S") or None


def no_segments_message(result: dict) -> str:
    """Why a probe whose meeting was created has no transcript segments.

    Names the engine from the meeting record rather than assuming one: Amazon
    Transcribe is the default for every meeting source, and the ASR MicroVM
    engine is used only where the stack has it and the meeting asked for it or
    an admin moved Stream Audio onto it.
    """
    engine = result.get("transcription_engine")
    head = f"connected and meeting created, but 0 transcript segments for {result['call_id']}"
    if engine in _ENGINES:
        name, where = _ENGINES[engine]
        return (
            f"{head}. Its record names {name} as the engine that transcribed it, so "
            f"either that engine returned no text or the segment write path is broken. "
            f"Check {where}, then the CallEventProcessor log (processTranscriptionResults)."
        )
    return (
        f"{head}, and its record names no transcription engine "
        f"(TranscriptionEngine={engine!r}), so the transcriber may not have started "
        f"one. Check the transcriber log's [ASR] and [TRANSCRIBING] lines for this "
        f"meeting, then the CallEventProcessor log (processTranscriptionResults)."
    )


def run_probe(stack_name: str, region: str | None = None,
              wav_path: str | None = None, verify_transcription: bool = True,
              stream_seconds: float | None = None, start_fields: dict | None = None,
              call_id_prefix: str = "ws-probe", call_id: str | None = None) -> dict:
    """Stream the WAV as one meeting and report what reached the meeting record.

    ``call_id`` streams to that meeting (a second connection to a meeting an
    earlier run created); without it a new CallId is made from
    ``call_id_prefix`` and the time.
    """
    session = boto3.Session(region_name=region)
    region = session.region_name
    cfn = session.client("cloudformation")
    ddb = session.client("dynamodb")
    outs = _outputs(cfn, stack_name)

    ws_ep = outs["LMAWebsocketEndpoint"]  # wss://<domain>/api/v1/ws
    client_id = outs["CognitoUserPoolClientId"]
    pool_id = outs.get("MCPServerUserPoolId") or ""
    if not pool_id:
        pool_id = outs.get("CognitoUserPoolTokenIssuerUrl", "").rsplit("/", 1)[-1]

    credentials = cognito_test_user.resolve(region)
    if credentials is None:
        raise cognito_test_user.CredentialsUnavailable(
            f"no Cognito test user configured — {cognito_test_user.describe_sources()}"
        )
    username, password = credentials
    tokens = _mint_tokens(region, pool_id, client_id, username, password)

    wav = Path(wav_path or os.environ.get("LMA_TEST_WAV") or _DEFAULT_WAV)
    if not wav.exists():
        raise FileNotFoundError(f"WAV fixture not found: {wav}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    call_id = call_id or f"{call_id_prefix}-{stamp}"
    meeting_cleanup.track(call_id)
    state = asyncio.run(_stream_wav(ws_ep, tokens, call_id, wav, username,
                                    max_seconds=stream_seconds or _STREAM_SECONDS,
                                    start_fields=start_fields))

    result = {
        "call_id": call_id, "ws_endpoint": ws_ep, "wav": str(wav),
        "final_state": state, "connected": state == "OPEN",
        "meeting_created": False, "segment_count": 0, "table": None,
        "transcription_engine": None,
    }
    if verify_transcription:
        table = _event_sourcing_table(cfn, stack_name)
        result["table"] = table
        # Poll: Transcribe + the KDS->Lambda pipeline take a few seconds after END.
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            record = _meeting_record(ddb, table, call_id)
            if record is not None:
                result["meeting_created"] = True
                result["transcription_engine"] = transcription_engine(record)
                result["segment_count"] = _count_segments(ddb, table, call_id)
                if result["segment_count"] > 0:
                    break
            time.sleep(3)
    return result


def cleanup(stack_name: str, call_id: str, region: str | None = None) -> bool:
    """Delete the synthetic meeting as the product does, with its list row (meeting_cleanup)."""
    return meeting_cleanup.delete_meeting(stack_name, call_id, region=region)


if __name__ == "__main__":
    stack = sys.argv[1] if len(sys.argv) > 1 else "LMA"
    res = run_probe(stack)
    print(json.dumps(res, indent=2))
    ok = res["connected"] and res["meeting_created"] and res["segment_count"] > 0
    print("WS AUDIO E2E OK" if ok else "WS AUDIO E2E FAILED")
    if res["meeting_created"]:
        cleanup(stack, res["call_id"])
        print("cleaned up synthetic call")
    sys.exit(0 if ok else 1)
