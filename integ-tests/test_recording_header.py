# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A meeting streamed over the WebSocket is stored as a WAV file players open.

Streams eight seconds of the bundled two-speaker call (8 kHz stereo) through
``ws_stream_probe`` with a START that asks for a recording
(``shouldRecordCall``) and an END that carries only ``callEvent`` and
``callId``, as the synthetic meeting kit and ``ws_stream_probe`` send it. Then
reads the stored recording's 44-byte header from the recordings bucket and
checks it describes the audio that was streamed: 8000 Hz, 32000 bytes a second,
two channels, 16 bits, and a data chunk the size of the rest of the file. The
transcriber writes the header at the rate the START declared, whatever the END
says (``recordingSampleRate`` in the transcriber's ``utils/wav.ts``).

With ``LMA_TEST_RECORDING_PLAYBACK=1`` it also loads the file into an
``<audio>`` element in headless Chromium through a presigned link and waits for
``canplay``, which needs Playwright with Chromium (``requirements-video.txt``,
then ``python -m playwright install chromium``).

Needs a Cognito test user (see ``cognito_test_user.py``), pycognito and
websockets (``requirements.txt``), and credentials with CloudFormation read,
DynamoDB read and delete on the EventSourcing table, and S3 read and delete on
the recordings bucket. Changes no setting. The meeting, its transcript items
and the recording are deleted afterwards.
"""

from __future__ import annotations

import importlib
import os
import struct
import time
from urllib.parse import unquote, urlparse

import pytest
from botocore.config import Config

import cognito_test_user

STREAM_SECONDS = 8.0
PLAYBACK = os.environ.get("LMA_TEST_RECORDING_PLAYBACK", "") not in ("", "0", "false")
#: The bundled fixture (ws_stream_probe's default) is 8 kHz, 16-bit stereo.
EXPECTED_RATE = 8000
EXPECTED_CHANNELS = 2
EXPECTED_BITS = 16


def _require_streaming(client) -> None:
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    for module in ("pycognito", "websockets"):
        try:
            importlib.import_module(module)
        except ImportError:
            pytest.skip(f"{module} not installed (pip install -r integ-tests/requirements.txt)")


def _recording_location(url: str) -> tuple[str, str]:
    """The bucket and key of a RecordingUrl (``https://<bucket>.s3.<region>.<suffix>/<key>``)."""
    parsed = urlparse(url)
    return parsed.netloc.split(".s3.", 1)[0], unquote(parsed.path.lstrip("/"))


@pytest.fixture(scope="module")
def recording(client):
    """One streamed meeting's recording: its header bytes, size and location."""
    _require_streaming(client)
    from meeting_consent_probe import Stack, read_meeting, wait_for
    from ws_stream_probe import cleanup, run_probe

    stack = Stack.find(client.stack_name, client.region)
    result = run_probe(
        client.stack_name,
        region=client.region,
        verify_transcription=False,
        stream_seconds=STREAM_SECONDS,
        start_fields={"shouldRecordCall": True},
        call_id_prefix="wav-header-probe",
    )
    call_id = result["call_id"]
    # Signature Version 4: the recordings bucket is encrypted with a KMS key, and
    # S3 refuses a presigned link to such an object that is signed otherwise.
    s3 = stack.session.client("s3", config=Config(signature_version="s3v4"))
    location = None
    try:
        meeting = wait_for(
            lambda: (m := read_meeting(stack, call_id)) and m.get("RecordingUrl") and m,
            timeout=120,
        ) or read_meeting(stack, call_id) or {}
        assert result["connected"], f"the stream for {call_id} did not stay open ({result['final_state']})"
        assert meeting, (
            f"no meeting row for {call_id}: the START may have been refused (a Meeting Consent mode "
            "other than off refuses a START without a consent step)"
        )
        assert meeting.get("RecordingUrl"), f"{call_id} ended without a RecordingUrl"
        location = _recording_location(meeting["RecordingUrl"])
        bucket, key = location
        size = s3.head_object(Bucket=bucket, Key=key)["ContentLength"]
        header = s3.get_object(Bucket=bucket, Key=key, Range="bytes=0-43")["Body"].read()
        yield {"call_id": call_id, "bucket": bucket, "key": key, "size": size, "header": header, "s3": s3}
    finally:
        if location:
            try:
                s3.delete_object(Bucket=location[0], Key=location[1])
            except Exception as error:  # noqa: BLE001
                print(f"could not delete s3://{location[0]}/{location[1]}: {error}")
        # Removed after the recording's link is written, so the link write does
        # not re-create the meeting row.
        time.sleep(2)
        cleanup(client.stack_name, call_id, region=client.region)


def test_recording_header_declares_the_streamed_format(recording) -> None:
    header = recording["header"]
    assert len(header) == 44, f"the recording is {len(header)} bytes, shorter than a WAV header"
    assert header[0:4] == b"RIFF" and header[8:12] == b"WAVE", header[:16]
    (channels, rate, byte_rate, block_align, bits) = struct.unpack("<HIIHH", header[22:36])
    assert rate == EXPECTED_RATE, f"sample rate {rate} Hz, expected {EXPECTED_RATE}"
    assert byte_rate == EXPECTED_RATE * EXPECTED_CHANNELS * EXPECTED_BITS // 8, f"byte rate {byte_rate}"
    assert channels == EXPECTED_CHANNELS, f"{channels} channels"
    assert block_align == EXPECTED_CHANNELS * EXPECTED_BITS // 8, f"block align {block_align}"
    assert bits == EXPECTED_BITS, f"{bits} bits per sample"


def test_recording_header_sizes_match_the_file(recording) -> None:
    header, size = recording["header"], recording["size"]
    (riff_size,) = struct.unpack("<I", header[4:8])
    (data_size,) = struct.unpack("<I", header[40:44])
    assert data_size == size - 44, f"data chunk {data_size} bytes in a {size}-byte file"
    assert riff_size == size - 8, f"RIFF chunk {riff_size} bytes in a {size}-byte file"
    # About STREAM_SECONDS of audio at 32000 bytes a second (the probe stops
    # within a chunk of the limit; the clip is longer than the limit).
    seconds = data_size / (EXPECTED_RATE * EXPECTED_CHANNELS * EXPECTED_BITS // 8)
    assert STREAM_SECONDS * 0.5 <= seconds <= STREAM_SECONDS * 2.5, f"{seconds:.1f} s of audio stored"


@pytest.mark.optional_feature
@pytest.mark.skipif(not PLAYBACK, reason="opt-in: set LMA_TEST_RECORDING_PLAYBACK=1 (needs Playwright Chromium)")
def test_recording_plays_in_chromium(recording) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.fail("LMA_TEST_RECORDING_PLAYBACK is set but playwright is missing "
                    "(pip install -r integ-tests/requirements-video.txt)")
    link = recording["s3"].generate_presigned_url(
        "get_object", Params={"Bucket": recording["bucket"], "Key": recording["key"]}, ExpiresIn=300
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content("<audio id='a' preload='auto'></audio>")
            outcome = page.evaluate(
                """(src) => new Promise((resolve) => {
                    const audio = document.getElementById('a');
                    const timer = setTimeout(() => resolve({ event: 'timeout' }), 30000);
                    audio.addEventListener('canplay', () => {
                        clearTimeout(timer);
                        resolve({ event: 'canplay', duration: audio.duration });
                    });
                    audio.addEventListener('error', () => {
                        clearTimeout(timer);
                        resolve({ event: 'error', code: audio.error && audio.error.code });
                    });
                    audio.src = src;
                })""",
                link,
            )
        finally:
            browser.close()
    assert outcome.get("event") == "canplay", f"Chromium did not play the recording: {outcome}"
    seconds = (recording["size"] - 44) / (EXPECTED_RATE * EXPECTED_CHANNELS * EXPECTED_BITS // 8)
    assert abs(outcome["duration"] - seconds) < 0.5, f"Chromium reads {outcome['duration']} s, the file holds {seconds:.2f} s"
