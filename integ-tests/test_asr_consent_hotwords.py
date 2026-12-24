# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An ASR MicroVM session that asks for the hotword "LMA" is biased towards it; others are not.

See docs/microvm-asr.md ("Hotwords") and docs/meeting-consent.md ("Spoken
replies"), and issue #1096.

While consent is awaited, a Virtual Participant on the ASR MicroVM engine opens a
listening session with ``hotwords: ["LMA"]`` in its config; transcription's own
sessions send none. This test drives a MicroVM the way the VP does, through the
stack's launcher and the MicroVM's WebSocket, without a meeting:

``test_a_session_with_the_lma_hotword_recognises_it_more_often_than_one_without``
    Polly replies addressed to "LMA" (four voices, three replies) and sentences
    without it (*"Alma said she would join the call later."*, *"The lamb and the
    llama walked to the farm."*), each followed by silence, narrow-band with noise
    added at 10 dB SNR, are streamed in real time to two sessions on one MicroVM:
    one with the hotword and one without. The ``ready`` echo must report the
    hotword for the first session (the deployed bundle supports it) and none for
    the second. The biased session must recognise "LMA" in at least as many
    replies as the unbiased one, and in at least ``MIN_BIASED_FOUND`` of them,
    and write "LMA" for no sentence without it. It prints both counts.

Measured offline on 2026-12-24 with the default bundle's final model (Parakeet
TDT 0.6B v3, sherpa-onnx 1.13.4) through the runtime's own engine code: at 10 dB
SNR, 34 of 40 replies without the hotword and 40 of 40 with it, no false "LMA"
in 24 sentences without it.

Opt-in, with ``LMA_TEST_ASR_HOTWORDS=1``: about three minutes of MicroVM time
(about $0.03) and a few seconds of Polly. Skips without the ASR MicroVM stack.
The MicroVM is released in a ``finally``.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import time
import uuid

import boto3
import pytest

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(
        os.environ.get("LMA_TEST_ASR_HOTWORDS") != "1",
        reason="opt-in: set LMA_TEST_ASR_HOTWORDS=1 (about three minutes of ASR MicroVM time)",
    ),
]

websockets = pytest.importorskip("websockets")

RATE = 16000
CHUNK = 3200
GAP_S = 3.0
VOICES = ("Joanna", "Matthew", "Amy", "Kendra")
REPLIES = ("LMA, I consent.", "LMA, I object.", "LMA, are you there?")
CONTROLS = ("Alma said she would join the call later.", "The lamb and the llama walked to the farm.")
# Of the 12 replies; the offline measurement found all of them at this SNR.
MIN_BIASED_FOUND = 10
LMA = re.compile(r"(^|[^a-z])l\.? ?m\.? ?a($|[^a-z])", re.IGNORECASE)


def _nested_asr_stack(cfn, stack_name: str) -> str | None:
    try:
        detail = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId="ASRMICROVMSTACK")[
            "StackResourceDetail"
        ]
    except cfn.exceptions.ClientError:
        return None
    status = detail.get("ResourceStatus", "")
    physical = detail.get("PhysicalResourceId")
    return physical if physical and "COMPLETE" in status and "DELETE" not in status else None


def _degrade(pcm: bytes, snr_db: float, seed: int) -> bytes:
    """A narrow band (each pair of samples averaged) with white noise at ``snr_db``."""
    samples = [int.from_bytes(pcm[i : i + 2], "little", signed=True) for i in range(0, len(pcm) - 1, 2)]
    narrow: list[float] = []
    for i in range(0, len(samples) - 1, 2):
        value = (samples[i] + samples[i + 1]) / 2
        narrow += [value, value]
    power = sum(v * v for v in narrow) / max(1, len(narrow))
    sigma = math.sqrt(power / 10 ** (snr_db / 10))
    rng = random.Random(seed)
    out = bytearray()
    for value in narrow:
        out += int(max(-32768, min(32767, value + rng.gauss(0, sigma)))).to_bytes(2, "little", signed=True)
    return bytes(out)


def _speech(session: boto3.Session) -> tuple[bytes, list[tuple[float, float, bool]]]:
    """The clips one after another with silence between, and each clip's span and kind."""
    polly = session.client("polly")
    silence = bytes(int(GAP_S * RATE) * 2)
    parts, spans, t = [silence], [], GAP_S
    for index, voice in enumerate(VOICES):
        for text in REPLIES + CONTROLS:
            pcm = polly.synthesize_speech(
                Text=text, VoiceId=voice, Engine="neural", OutputFormat="pcm", SampleRate=str(RATE)
            )["AudioStream"].read()
            pcm = _degrade(pcm, 10, index)
            duration = len(pcm) / 2 / RATE
            spans.append((t, t + duration, text in REPLIES))
            parts += [pcm, silence]
            t += duration + GAP_S
    return b"".join(parts), spans


def _launcher(lam, arn: str, payload: dict) -> dict:
    out = lam.invoke(FunctionName=arn, Payload=json.dumps(payload).encode())
    body = json.loads(out["Payload"].read() or b"{}")
    assert not out.get("FunctionError") and str(body.get("ok")).lower() == "true", (
        f"the ASR launcher refused {payload['action']}: {body.get('reason') or out.get('FunctionError')}"
    )
    return body


async def _session(lease: dict, pcm: bytes, hotwords: list[str]) -> dict:
    protocols = [
        "lambda-microvms",
        f"lambda-microvms.authentication.{lease['authToken']}",
        "lambda-microvms.port.8080",
    ]
    result: dict = {"finals": [], "ready": None, "termination": None}
    config = {
        "type": "config",
        "sample_rate": RATE,
        "encoding": "pcm_s16le",
        "channels": 1,
        "interim_results": True,
        "word_timestamps": False,
        "diarize": False,
        "max_speakers": 0,
    }
    if hotwords:
        config["hotwords"] = hotwords
    async with websockets.connect(
        f"wss://{lease['endpoint']}", subprotocols=protocols, max_size=None, open_timeout=60
    ) as ws:
        await ws.send(json.dumps(config))

        async def read() -> None:
            async for message in ws:
                if isinstance(message, bytes):
                    continue
                data = json.loads(message)
                kind = data.get("type")
                if kind == "ready":
                    result["ready"] = data
                elif kind == "final" and data.get("text", "").strip():
                    result["finals"].append(data)
                elif kind == "error":
                    result["error"] = data
                elif kind == "termination":
                    result["termination"] = data
                    return

        reader = asyncio.create_task(read())
        started = time.monotonic()
        for offset in range(0, len(pcm), CHUNK):
            await ws.send(pcm[offset : offset + CHUNK])
            delay = started + (offset + CHUNK) / 2 / RATE - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        await ws.send(json.dumps({"type": "eos"}))
        await asyncio.wait_for(reader, timeout=120)
    return result


def _found(result: dict, spans: list[tuple[float, float, bool]], addressed: bool) -> int:
    count = 0
    for start, end, has_lma in spans:
        if has_lma != addressed:
            continue
        text = " ".join(f["text"] for f in result["finals"] if f["start"] < end and f["end"] > start)
        count += bool(LMA.search(text))
    return count


def test_a_session_with_the_lma_hotword_recognises_it_more_often_than_one_without(
    stack_name: str, region: str | None
) -> None:
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    nested = _nested_asr_stack(cfn, stack_name)
    if nested is None:
        pytest.skip("this stack has no ASR MicroVM stack (EnableMicrovmAsr=false, or no Lambda MicroVMs here)")
    launcher = cfn.describe_stack_resource(StackName=nested, LogicalResourceId="AsrLauncherFunction")[
        "StackResourceDetail"
    ]["PhysicalResourceId"]
    lam = session.client("lambda")
    pcm, spans = _speech(session)

    lease = _launcher(lam, launcher, {"action": "acquire", "callId": f"integ-asr-hotwords-{uuid.uuid4()}"})
    passed = False
    try:
        biased = asyncio.run(_session(lease, pcm, ["LMA"]))
        lease.update(_launcher(lam, launcher, {"action": "token", "microvmId": lease["microvmId"]}))
        plain = asyncio.run(_session(lease, pcm, []))
        for label, result in (("biased", biased), ("unbiased", plain)):
            assert "error" not in result, f"{label}: the engine sent an error: {result.get('error')}"
            assert result["termination"] is not None, f"{label}: no termination"
            assert result["ready"] is not None, f"{label}: the session never got its ready message"
        assert biased["ready"]["effective_config"].get("hotwords") == ["LMA"], (
            "the deployed bundle did not accept the hotword: "
            f"{biased['ready']['effective_config'].get('hotwords')}"
        )
        assert plain["ready"]["effective_config"].get("hotwords") == []

        replies = sum(1 for _s, _e, has_lma in spans if has_lma)
        controls = len(spans) - replies
        found = {label: _found(r, spans, True) for label, r in (("with", biased), ("without", plain))}
        false = {label: _found(r, spans, False) for label, r in (("with", biased), ("without", plain))}
        print(
            f"\n10 dB SNR, {replies} replies, {controls} sentences without LMA: "
            f"without the hotword {found['without']}/{replies} found, {false['without']} false; "
            f"with it {found['with']}/{replies} found, {false['with']} false"
        )
        assert found["with"] >= found["without"]
        assert found["with"] >= MIN_BIASED_FOUND
        assert false["with"] == 0
        passed = True
    finally:
        try:
            _launcher(lam, launcher, {"action": "release", "microvmId": lease["microvmId"]})
        except AssertionError as error:
            if passed:
                raise
            print(f"also: the MicroVM {lease['microvmId']} could not be released: {error}")
