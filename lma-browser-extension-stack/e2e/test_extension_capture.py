# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""One capture at a time in the extension's recorder, in headless Chromium. No AWS, no network.

The recorder page (``content_scripts/recorder/recorder.html``) is opened from the
staged extension with the fake capture source of ``test_extension_video.py`` (a
canvas for the shared tab, Chromium's fake microphone for its audio), and the
extension's service worker stands in for the side panel, as there.

What it asserts, in a real browser with a real AudioContext and audio worklet:
a capture sends its audio at the rate one pipeline makes (8 kHz, 128 frames a
block, so about 62 blocks a second), labelled with its capture id; starting a
second capture ends the first, so the rate stays that of one pipeline; Stop
ends the audio; and a capture whose side panel stops renewing its lease ends on
its own and says so.
"""

from __future__ import annotations

import time

import extension_browser as eb
import pytest
from playwright import sync_api
from test_extension_video import FAKE_CAPTURE

#: Installed in the service worker: count what the recorder sends the panel, by capture.
COLLECT = """
(() => {
  self.__capture = { audio: {}, rates: [], stopped: [] };
  if (self.__collectingCapture) return true;
  self.__collectingCapture = true;
  chrome.runtime.onMessage.addListener((message) => {
    if (!message) return;
    const seen = self.__capture;
    if (message.action === 'AudioData') {
      seen.audio[message.captureId] = (seen.audio[message.captureId] || 0) + 1;
    } else if (message.action === 'SamplingRate') {
      seen.rates.push({ captureId: message.captureId, samplingRate: message.samplingRate });
    } else if (message.action === 'TranscriptionStopped') {
      seen.stopped.push({ captureId: message.captureId, reason: message.reason });
    }
  });
  return true;
})()
"""

#: Blocks a second at 8 kHz, 128 frames a block.
BLOCKS_PER_SECOND = 8000 / 128


@pytest.fixture(scope="module")
def recorder(tmp_path_factory):
    root = tmp_path_factory.mktemp("extension-capture-e2e")
    extension = eb.stage_extension(root / "extension", config=eb.OFFLINE_CONFIG)
    with sync_api.sync_playwright() as playwright:
        context, extension_id = eb.launch(
            playwright,
            extension,
            root / "profile",
            extra_args=("--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"),
        )
        context.route(
            "**/*",
            lambda route: (
                route.abort() if route.request.url.startswith(("http", "ws")) else route.continue_()
            ),
        )
        worker = eb.service_worker(context)
        worker.evaluate(COLLECT)
        page = context.new_page()
        page.add_init_script(FAKE_CAPTURE)
        page.goto(f"chrome-extension://{extension_id}/content_scripts/recorder/recorder.html")
        try:
            yield worker
        finally:
            page.close()
            context.close()


def _send(worker, message: dict) -> None:
    worker.evaluate("(message) => chrome.runtime.sendMessage(message)", message)


def _seen(worker) -> dict:
    return worker.evaluate("self.__capture")


def _wait(worker, predicate, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while True:
        seen = _seen(worker)
        if predicate(seen):
            return seen
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out; the recorder sent {seen}")
        time.sleep(0.1)


def _audio_over(worker, seconds: float) -> dict:
    """The audio blocks each capture sent over ``seconds``."""
    worker.evaluate("self.__capture.audio = {}")
    time.sleep(seconds)
    return _seen(worker)["audio"]


def _started(capture_id: str):
    return lambda seen: any(r["captureId"] == capture_id for r in seen["rates"])


def test_a_second_capture_replaces_the_first_so_one_pipeline_sends_audio(recorder) -> None:
    _send(recorder, {"action": "StartTranscription", "video": False, "captureId": "capture-a"})
    _wait(recorder, _started("capture-a"))
    one = _audio_over(recorder, 2.0)
    assert set(one) == {"capture-a"}, one
    assert 0.6 * 2 * BLOCKS_PER_SECOND <= one["capture-a"] <= 1.4 * 2 * BLOCKS_PER_SECOND, one

    _send(recorder, {"action": "StartTranscription", "video": False, "captureId": "capture-b"})
    seen = _wait(recorder, _started("capture-b"))
    assert {"captureId": "capture-a", "reason": "replaced"} in seen["stopped"], seen
    after = _audio_over(recorder, 2.0)
    # One pipeline's worth, from the capture started last; the first sends nothing.
    assert set(after) == {"capture-b"}, after
    assert after["capture-b"] <= 1.4 * 2 * BLOCKS_PER_SECOND, after
    assert [r["samplingRate"] for r in _seen(recorder)["rates"]] == [8000, 8000]

    _send(recorder, {"action": "StopTranscription", "captureId": "capture-b"})
    _wait(recorder, lambda s: {"captureId": "capture-b", "reason": "stopped"} in s["stopped"])
    time.sleep(0.3)
    assert _audio_over(recorder, 1.0) == {}


def test_a_capture_whose_panel_goes_quiet_ends_on_its_own(recorder) -> None:
    _send(
        recorder,
        {"action": "StartTranscription", "video": False, "captureId": "capture-c", "leaseMs": 2000},
    )
    _wait(recorder, _started("capture-c"))
    # Renewed for a while, as an open side panel does.
    for _ in range(3):
        time.sleep(1.0)
        _send(recorder, {"action": "CaptureKeepAlive", "captureId": "capture-c"})
    assert {"captureId": "capture-c", "reason": "lease"} not in _seen(recorder)["stopped"]
    # Then nothing, as when the side panel is closed.
    _wait(
        recorder,
        lambda s: {"captureId": "capture-c", "reason": "lease"} in s["stopped"],
        timeout_s=6.0,
    )
    time.sleep(0.3)
    assert _audio_over(recorder, 1.0) == {}
