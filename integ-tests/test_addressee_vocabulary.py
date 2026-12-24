# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The "LMA" custom vocabulary for spoken consent replies, on a deployed stack.

See docs/meeting-consent.md ("Spoken replies") and issue #1096.

``test_the_stack_vocabulary_is_ready_and_is_used_by_amazon_transcribe``
    Asks the Virtual Participant stack's ``AddresseeVocabularyFunction`` for the
    en-US vocabulary, as a Virtual Participant does, and waits for it to be
    ``READY`` (the stack creates it when it is deployed, so it usually is). Then
    streams Amazon Polly speech saying "LMA, I consent." and similar replies,
    plus sentences without "LMA", to Amazon Transcribe in real time, once
    without the vocabulary and once with it, clean and with noise added, and
    prints the count of clips in which "LMA" was recognised in each case. It
    asserts that the vocabulary is applied (a recognised "LMA" is written
    "L.M.A.", which the consent flow reads as "LMA"), that it recognises "LMA"
    in no fewer clips than without it, and that it writes no "LMA" for a
    sentence without one.

    It asserts no improvement, because none was measured: on 2026-12-24, with
    eight Polly voices and five replies each, the vocabulary changed how "LMA"
    was written but not how often it was recognised (38 of 40 clean, 30 of 40
    at 10 dB SNR, with and without it).

``test_a_language_whose_rules_refuse_the_acronym_is_reported_and_not_waited_for``
    ja-JP's character set has no ".", so its vocabulary FAILS; the function
    reports that, and the Virtual Participant listens without one.

Opt-in, with ``LMA_TEST_ADDRESSEE_VOCABULARY=1``: about two minutes of Amazon
Transcribe streaming (about $0.05) and a few seconds of Polly. The vocabularies
belong to the stack and are deleted with it, so nothing is cleaned up here.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import time

import boto3
import pytest

from transcribe_streaming_ws import signed_url, transcribe_pcm

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(
        os.environ.get("LMA_TEST_ADDRESSEE_VOCABULARY") != "1",
        reason="opt-in: set LMA_TEST_ADDRESSEE_VOCABULARY=1 (about two minutes of Amazon Transcribe streaming)",
    ),
]

pytest.importorskip("websockets")

RATE = 16000
READY_TIMEOUT_S = 900
VOICES = ("Joanna", "Matthew", "Amy", "Brian")
REPLIES = ("LMA, I consent.", "LMA, I object.", "LMA, please stop recording now.")
CONTROLS = ("Alma said she would join the call later.",)
LMA = re.compile(r"(^|[^a-z])l\.? ?m\.? ?a($|[^a-z])", re.IGNORECASE)


def _function(session: boto3.Session, stack_name: str) -> str:
    cfn = session.client("cloudformation")
    vp = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId="VIRTUALPARTICIPANTSTACK")[
        "StackResourceDetail"
    ]["PhysicalResourceId"]
    try:
        detail = cfn.describe_stack_resource(StackName=vp, LogicalResourceId="AddresseeVocabularyFunction")
    except cfn.exceptions.ClientError:
        pytest.fail("this stack has no AddresseeVocabularyFunction; deploy a release with the feature")
    return detail["StackResourceDetail"]["PhysicalResourceId"]


def _ask(session: boto3.Session, function: str, languages: list[str]) -> dict:
    out = session.client("lambda").invoke(
        FunctionName=function, Payload=json.dumps({"languages": languages}).encode()
    )
    assert not out.get("FunctionError"), out["Payload"].read()
    return json.loads(out["Payload"].read())["vocabularies"]


def _degrade(pcm: bytes, snr_db: float, seed: int) -> bytes:
    """A narrow band (each pair of samples averaged) with white noise at ``snr_db``."""
    samples = [int.from_bytes(pcm[i : i + 2], "little", signed=True) for i in range(0, len(pcm) - 1, 2)]
    narrow = []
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


def _clips(session: boto3.Session) -> dict[str, tuple[bool, bytes]]:
    polly = session.client("polly")
    clips: dict[str, tuple[bool, bytes]] = {}
    for index, voice in enumerate(VOICES):
        for text in REPLIES + CONTROLS:
            pcm = polly.synthesize_speech(
                Text=text, VoiceId=voice, Engine="neural", OutputFormat="pcm", SampleRate=str(RATE)
            )["AudioStream"].read()
            clips[f"{voice}|{text}|clean"] = (text in REPLIES, pcm)
            clips[f"{voice}|{text}|10dB"] = (text in REPLIES, _degrade(pcm, 10, index))
    return clips


async def _run_all(region: str, clips: dict, params: dict[str, str]) -> dict[str, str]:
    limit = asyncio.Semaphore(8)

    async def one(name: str, pcm: bytes) -> tuple[str, str]:
        async with limit:
            for attempt in range(3):
                try:
                    return name, " ".join(await transcribe_pcm(signed_url(region, params), pcm))
                except Exception:  # pylint: disable=broad-exception-caught
                    if attempt == 2:
                        raise
                    await asyncio.sleep(2)
        return name, ""

    return dict(await asyncio.gather(*(one(name, pcm) for name, (_, pcm) in clips.items())))


def test_the_stack_vocabulary_is_ready_and_is_used_by_amazon_transcribe(stack_name, region) -> None:
    session = boto3.Session(region_name=region)
    region_name = session.region_name
    function = _function(session, stack_name)
    deadline = time.time() + READY_TIMEOUT_S
    while True:
        state = _ask(session, function, ["en-US"])["en-US"]
        assert state["name"].endswith("-addressee-en-US")
        assert state["state"] in ("READY", "PENDING"), state
        if state["state"] == "READY":
            break
        assert time.time() < deadline, f"{state['name']} still PENDING after {READY_TIMEOUT_S}s"
        time.sleep(15)
    vocabulary = state["name"]

    clips = _clips(session)
    without = asyncio.run(_run_all(region_name, clips, {"language-code": "en-US"}))
    with_vocabulary = asyncio.run(
        _run_all(region_name, clips, {"language-code": "en-US", "vocabulary-name": vocabulary})
    )

    def count(results: dict[str, str], condition: str, addressed: bool) -> int:
        return sum(
            1
            for name, (has_lma, _) in clips.items()
            if name.endswith(condition) and has_lma == addressed and LMA.search(results[name])
        )

    replies = len(VOICES) * len(REPLIES)
    controls = len(VOICES) * len(CONTROLS)
    print(f"\n{'condition':<10} {'vocabulary':<11} LMA found   LMA in controls")
    for condition in ("clean", "10dB"):
        for label, results in (("without", without), ("with", with_vocabulary)):
            print(
                f"{condition:<10} {label:<11} {count(results, condition, True):>2}/{replies:<8} "
                f"{count(results, condition, False)}/{controls}"
            )
    for name in sorted(clips):
        if without[name] != with_vocabulary[name]:
            print(f"  {name}: {without[name]!r} -> {with_vocabulary[name]!r}")

    assert any("L.M.A." in text for text in with_vocabulary.values()), "the vocabulary was not applied"
    for condition in ("clean", "10dB"):
        assert count(with_vocabulary, condition, True) >= count(without, condition, True), condition
        assert count(with_vocabulary, condition, False) == 0, condition


def test_a_language_whose_rules_refuse_the_acronym_is_reported_and_not_waited_for(stack_name, region) -> None:
    session = boto3.Session(region_name=region)
    function = _function(session, stack_name)
    deadline = time.time() + READY_TIMEOUT_S
    while True:
        state = _ask(session, function, ["ja-JP"])["ja-JP"]
        if state["state"] != "PENDING":
            break
        assert time.time() < deadline, "ja-JP still PENDING"
        time.sleep(15)
    assert state["state"] in ("FAILED", "UNSUPPORTED"), state
