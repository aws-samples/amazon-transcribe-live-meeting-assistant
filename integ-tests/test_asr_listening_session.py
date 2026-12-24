# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An ASR MicroVM finalises each utterance promptly in a spoken-reply listening session.

See docs/meeting-consent.md ("Spoken replies") and docs/microvm-asr.md, and
issues #1095 and #1099.

While consent is awaited with Read spoken replies on, a Virtual Participant on
the ASR MicroVM engine opens a listening session of its own: no speaker labels
(``diarize`` false), mono 16 kHz meeting audio, and only final results are read
as replies. When consent is granted, transcription opens a session with speaker
labels on the same MicroVM. This test drives a MicroVM the way the VP does,
through the stack's launcher (``AsrLauncherFunction``) and the MicroVM's
WebSocket, without a meeting, so it can run on any stack with the ASR MicroVM
stack:

``test_listening_then_transcription_on_one_microvm_finalise_every_utterance``
    Polly speech (a speaker saying "LMA, I consent." between another speaker's
    sentences, with silence between turns) is streamed in real time to a
    listening session, then to a session with speaker labels on the same
    MicroVM. In each session every turn must come back as a final result whose
    span overlaps the turn, within ``FINAL_WITHIN_S`` of the end of the turn's
    audio being sent, and the session must end with no audio dropped. In the
    second session, on a bundle with speaker labels, the two speakers' turns
    must be labelled with two different speakers.

Measured on 2026-12-23 with the default bundle
(``parakeet-tdt-v3-live-nemotron35-sortformer``): each final arrived about 1.3 s
after its turn ended, in both sessions, and at 30 dB below the Polly level too.

Opt-in, with ``LMA_TEST_ASR_SESSIONS=1``: about three minutes of MicroVM time
(about $0.03) and a few seconds of Polly. Skips without the ASR MicroVM stack.
The MicroVM is released in a ``finally``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

import boto3
import pytest

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(
        os.environ.get("LMA_TEST_ASR_SESSIONS") != "1",
        reason="opt-in: set LMA_TEST_ASR_SESSIONS=1 (about three minutes of ASR MicroVM time)",
    ),
]

websockets = pytest.importorskip("websockets")

RATE = 16000
CHUNK = 3200  # 100 ms, the VP's ASR_SEND_CHUNK_BYTES
GAP_S = 8.0
# Measured about 1.3 s; the bound leaves room for a slower MicroVM and network.
# Well under GAP_S, and a final must also arrive before eos is sent, so a final
# that only the end of the stream flushes out can never pass.
FINAL_WITHIN_S = 5.0

TURNS = [
    ("Joanna", "Hello everyone, thanks for joining. Let's get started with the weekly update."),
    ("Matthew", "LMA, I consent."),
    ("Joanna", "The first item is the release schedule for next month."),
    ("Matthew", "LMA, I consent to recording."),
]


def _nested_asr_stack(cfn, stack_name: str) -> str | None:
    try:
        detail = cfn.describe_stack_resource(
            StackName=stack_name, LogicalResourceId="ASRMICROVMSTACK"
        )["StackResourceDetail"]
    except cfn.exceptions.ClientError:
        return None
    status = detail.get("ResourceStatus", "")
    physical = detail.get("PhysicalResourceId")
    return physical if physical and "COMPLETE" in status and "DELETE" not in status else None


def _speech(session: boto3.Session) -> tuple[bytes, list[tuple[float, float, str, str]]]:
    """Mono 16 kHz PCM16 of the turns with silence between them, and each turn's span."""
    polly = session.client("polly")
    silence = bytes(int(GAP_S * RATE) * 2)
    parts, turns, t = [bytes(3 * RATE * 2)], [], 3.0
    for voice, text in TURNS:
        pcm = polly.synthesize_speech(
            Text=text, VoiceId=voice, Engine="neural", OutputFormat="pcm", SampleRate=str(RATE)
        )["AudioStream"].read()
        duration = len(pcm) / 2 / RATE
        turns.append((t, t + duration, voice, text))
        parts += [pcm, silence]
        t += duration + GAP_S
    return b"".join(parts), turns


def _launcher(lam, arn: str, payload: dict) -> dict:
    out = lam.invoke(FunctionName=arn, Payload=json.dumps(payload).encode())
    body = json.loads(out["Payload"].read() or b"{}")
    assert not out.get("FunctionError") and str(body.get("ok")).lower() == "true", (
        f"the ASR launcher refused {payload['action']}: {body.get('reason') or out.get('FunctionError')}"
    )
    return body


async def _session(lease: dict, pcm: bytes, diarize: bool) -> dict:
    """One session as the VP runs it: config, real-time 100 ms frames, eos."""
    protocols = [
        "lambda-microvms",
        f"lambda-microvms.authentication.{lease['authToken']}",
        "lambda-microvms.port.8080",
    ]
    finals: list[dict] = []
    result: dict = {"finals": finals, "ready": None, "termination": None}
    sent = [0.0]
    eos_sent = [False]
    async with websockets.connect(
        f"wss://{lease['endpoint']}", subprotocols=protocols, max_size=None, open_timeout=60
    ) as ws:
        await ws.send(
            json.dumps(
                {
                    "type": "config",
                    "sample_rate": RATE,
                    "encoding": "pcm_s16le",
                    "channels": 1,
                    "interim_results": True,
                    "word_timestamps": False,
                    "diarize": diarize,
                    "partial_speakers": diarize,
                    "max_speakers": 0,
                }
            )
        )

        async def read() -> None:
            async for message in ws:
                if isinstance(message, bytes):
                    continue
                data = json.loads(message)
                kind = data.get("type")
                if kind == "ready":
                    result["ready"] = data
                elif kind == "final" and data.get("text", "").strip():
                    # Seconds of audio sent when it arrived, on the session's clock.
                    data["sent_at"] = sent[0]
                    data["before_eos"] = not eos_sent[0]
                    finals.append(data)
                elif kind == "error":
                    result["error"] = data
                elif kind == "termination":
                    result["termination"] = data
                    return

        reader = asyncio.create_task(read())
        started = time.monotonic()
        for offset in range(0, len(pcm), CHUNK):
            await ws.send(pcm[offset : offset + CHUNK])
            sent[0] = (offset + CHUNK) / 2 / RATE
            delay = started + sent[0] - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        eos_sent[0] = True
        await ws.send(json.dumps({"type": "eos"}))
        # Awaiting the reader itself, so a socket that fails raises its own error.
        await asyncio.wait_for(reader, timeout=120)
    return result


def _check(label: str, result: dict, turns: list[tuple[float, float, str, str]]) -> list[dict]:
    assert "error" not in result, f"{label}: the engine sent an error: {result.get('error')}"
    assert result["termination"] is not None, f"{label}: the session never sent its termination"
    assert result["termination"].get("dropped_seconds", 0) == 0, (
        f"{label}: the engine dropped {result['termination']['dropped_seconds']}s of audio"
    )
    matched = []
    for start, end, _voice, text in turns:
        overlapping = [f for f in result["finals"] if f["start"] < end and f["end"] > start]
        assert overlapping, (
            f"{label}: no final result for the turn {text!r} ({start:.1f}-{end:.1f}s); "
            f"finals at {[(round(f['start'], 1), round(f['end'], 1)) for f in result['finals']]}"
        )
        # Timed on the final that completes the turn, and no part of it may wait for eos.
        last = max(overlapping, key=lambda f: f["end"])
        assert all(f["before_eos"] for f in overlapping), (
            f"{label}: part of the turn {text!r} was finalised only when the stream ended"
        )
        late = max(f["sent_at"] for f in overlapping) - end
        assert late <= FINAL_WITHIN_S, (
            f"{label}: the turn {text!r} was finalised {late:.1f}s after it ended "
            f"(more than {FINAL_WITHIN_S}s)"
        )
        matched.append(last)
    return matched


def test_listening_then_transcription_on_one_microvm_finalise_every_utterance(
    stack_name: str, region: str | None
) -> None:
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    nested = _nested_asr_stack(cfn, stack_name)
    if nested is None:
        pytest.skip(
            "this stack has no ASR MicroVM stack (EnableMicrovmAsr=false, or no Lambda MicroVMs here)"
        )
    launcher = cfn.describe_stack_resource(
        StackName=nested, LogicalResourceId="AsrLauncherFunction"
    )["StackResourceDetail"]["PhysicalResourceId"]
    lam = session.client("lambda")
    pcm, turns = _speech(session)

    lease = _launcher(
        lam, launcher, {"action": "acquire", "callId": f"integ-asr-sessions-{uuid.uuid4()}"}
    )
    passed = False
    try:
        listening = asyncio.run(_session(lease, pcm, diarize=False))
        assert listening["ready"], "the listening session never got its ready message"
        assert listening["ready"].get("effective_config", {}).get("diarize") is False, (
            "the listening session asked for no speaker labels but the engine turned them on"
        )
        _check("listening session (no speaker labels)", listening, turns)

        lease.update(_launcher(lam, launcher, {"action": "token", "microvmId": lease["microvmId"]}))
        transcription = asyncio.run(_session(lease, pcm, diarize=True))
        assert transcription["ready"], "the transcription session never got its ready message"
        matched = _check("transcription session on the same MicroVM", transcription, turns)
        if transcription["ready"].get("effective_config", {}).get("diarize"):
            by_voice: dict[str, set] = {}
            for (_s, _e, voice, _t), final in zip(turns, matched):
                by_voice.setdefault(voice, set()).add(final.get("speaker"))
            labels = [next(iter(v)) for v in by_voice.values() if len(v) == 1]
            assert len(labels) == 2 and None not in labels and labels[0] != labels[1], (
                f"the two voices were not labelled as two speakers: {by_voice}"
            )
        passed = True
    finally:
        try:
            _launcher(lam, launcher, {"action": "release", "microvmId": lease["microvmId"]})
        except AssertionError as error:
            # A failed release must not hide the test's own failure; it is still reported.
            if passed:
                raise
            print(f"also: the MicroVM {lease['microvmId']} could not be released: {error}")
