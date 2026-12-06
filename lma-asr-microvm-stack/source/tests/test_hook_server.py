# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the Lambda MicroVMs lifecycle hook server.

The hooks decide the launch performance of every MicroVM built from the image, so
what matters here is the contract: /ready must NOT report 200 until the model is
loaded and a decode has run (that is when the snapshot is taken), a retried
/ready must not spawn a second server, readiness never goes back once reported,
and /validate must answer 200 within the time Lambda waits for an answer, run
its replay once however often it is asked, and report success even when its
page-sampling exercise fails, because failing it fails the image build.
"""

from __future__ import annotations

import signal
from pathlib import Path

import pytest
from asr_microvm.hook_server import (
    LISTENER_POLL_S,
    HookDeps,
    Hooks,
    hook_name_from_path,
    make_handler,
    sanitize_for_log,
    warm_pcm,
    watch_for_pauses,
)


class FakeProcess:
    """Minimal subprocess.Popen stand-in."""

    def __init__(self, exit_code: int | None = None) -> None:
        self.returncode = exit_code
        self.signals: list[int] = []

    def poll(self) -> int | None:
        return self.returncode

    def send_signal(self, number: int) -> None:
        self.signals.append(number)


class Harness:
    def __init__(
        self,
        *,
        listening_after: int = 0,
        exercise_result: bool = True,
        process: FakeProcess | None = None,
    ) -> None:
        self.spawns = 0
        self.exercises = 0
        self.probes = 0
        self.sleeps: list[float] = []
        self.clock = 0.0
        self.messages: list[str] = []
        self._listening_after = listening_after
        self._exercise_result = exercise_result
        self.process = process if process is not None else FakeProcess()

        self.deps = HookDeps(
            spawn_asr=self._spawn,
            asr_listening=self._listening,
            exercise=self._exercise,
            sleep=self._sleep,
            now=lambda: self.clock,
            log=self.messages.append,
            # The warm-up runs inline here, so one call shows its outcome.
            run_in_background=lambda work: work(),
        )

    def _spawn(self):
        self.spawns += 1
        return self.process

    def _listening(self) -> bool:
        self.probes += 1
        return self.probes > self._listening_after

    def _exercise(self) -> bool:
        self.exercises += 1
        return self._exercise_result

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock += seconds


def test_ready_starts_the_server_and_reports_200_once_warm() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 200
    assert harness.spawns == 1
    assert harness.exercises == 1
    assert hooks.state.warm is True


def test_ready_waits_for_the_listener_before_exercising() -> None:
    harness = Harness(listening_after=3)
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 200
    assert harness.sleeps == [LISTENER_POLL_S] * 3
    assert harness.exercises == 1


def test_ready_reports_503_when_the_server_never_listens() -> None:
    harness = Harness(listening_after=10_000)
    hooks = Hooks(harness.deps, boot_timeout_s=5)

    assert hooks.on_ready() == 503
    assert harness.exercises == 0
    assert hooks.state.warm is False


def test_ready_reports_503_when_the_server_exits() -> None:
    harness = Harness(listening_after=10_000, process=FakeProcess(exit_code=1))
    hooks = Hooks(harness.deps, boot_timeout_s=60)

    assert hooks.on_ready() == 503
    # Gives up on the dead child instead of waiting out the whole timeout.
    assert harness.sleeps == []


def test_ready_reports_503_when_the_warm_decode_fails() -> None:
    harness = Harness(exercise_result=False)
    hooks = Hooks(harness.deps)

    # 503 asks Lambda to retry rather than snapshotting a server that has not
    # decoded anything yet.
    assert hooks.on_ready() == 503
    assert hooks.state.warm is False


def test_a_retried_ready_neither_respawns_nor_rewarms() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 200
    assert hooks.on_ready() == 200
    assert harness.spawns == 1
    assert harness.exercises == 1


def test_validate_exercises_the_workload_again_from_the_snapshot() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)
    hooks.on_ready()

    assert hooks.on_validate() == 200
    assert harness.exercises == 2
    assert hooks.state.validated is True


def test_validate_still_reports_200_when_the_exercise_fails() -> None:
    harness = Harness(exercise_result=False)
    hooks = Hooks(harness.deps)

    # A missed prefetch costs startup latency; failing validate fails the build.
    assert hooks.on_validate() == 200
    assert hooks.state.validated is False


def test_validate_reports_503_when_nothing_is_listening() -> None:
    harness = Harness(listening_after=10_000)
    hooks = Hooks(harness.deps)

    assert hooks.on_validate() == 503
    assert harness.exercises == 0


def test_run_suspend_and_resume_are_no_ops() -> None:
    hooks = Hooks(Harness().deps)

    assert hooks.on_run() == 200
    assert hooks.on_suspend() == 200
    assert hooks.on_resume() == 200


def test_terminate_signals_the_server() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)
    hooks.on_ready()

    assert hooks.on_terminate() == 200
    assert harness.process.signals == [signal.SIGTERM]
    assert hooks.state.terminated is True


def test_terminate_is_safe_before_the_server_starts() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)

    assert hooks.on_terminate() == 200
    assert harness.process.signals == []


def test_dispatch_routes_known_hooks_and_ignores_unknown_ones() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)

    assert hooks.dispatch("ready") == 200
    assert hooks.dispatch("wat") == 200
    assert hooks.state.hooks_seen == ["ready"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/aws/lambda-microvms/runtime/v1/ready", "ready"),
        ("/aws/lambda-microvms/runtime/v1/validate/", "validate"),
        ("/aws/lambda-microvms/runtime/v1/run?x=1", "run"),
        ("/aws/lambda-microvms/runtime/v1", None),
        ("/aws/lambda-microvms/runtime/v1/", None),
        ("/health", None),
        ("", None),
        (None, None),
    ],
)
def test_hook_name_from_path(path: str | None, expected: str | None) -> None:
    assert hook_name_from_path(path) == expected


def test_sanitize_for_log_strips_control_characters_and_truncates() -> None:
    assert sanitize_for_log("ready\nfake 200") == "ready?fake 200"
    assert sanitize_for_log("x" * 100, max_length=8) == "xxxxxxxx…"


def test_warm_pcm_falls_back_to_a_deterministic_tone_without_a_wav() -> None:
    pcm = warm_pcm()

    assert len(pcm) > 0
    assert len(pcm) % 2 == 0
    assert pcm == warm_pcm()


def test_the_warm_exercise_asks_for_speaker_labels_when_a_diarizer_is_baked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asr_microvm.hook_server as hook_server

    monkeypatch.setattr(hook_server, "SPEAKER_MODEL", tmp_path / "speaker_embedding.onnx")
    monkeypatch.setattr(hook_server, "DIARIZER_DIR", tmp_path / "diarizer")
    assert hook_server.speaker_labels_baked() is False
    (tmp_path / "diarizer").mkdir()
    (tmp_path / "diarizer" / "model_quantized.onnx").write_bytes(b"graph")
    assert hook_server.speaker_labels_baked() is True


def test_ready_answers_while_the_warm_decode_runs_and_starts_only_one() -> None:
    """Lambda's retries get 503 at once while the decode runs, then 200."""
    import threading

    harness = Harness()
    release = threading.Event()
    started = threading.Event()

    def slow_exercise() -> bool:
        started.set()
        release.wait(5)
        harness.exercises += 1
        return True

    threads: list[threading.Thread] = []

    def in_thread(work):
        thread = threading.Thread(target=work)
        threads.append(thread)
        thread.start()

    harness.deps.exercise = slow_exercise
    harness.deps.run_in_background = in_thread
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 503
    assert started.wait(5)
    # Retries while the decode runs are answered at once and start nothing.
    assert hooks.on_ready() == 503
    assert hooks.on_ready() == 503
    assert len(threads) == 1
    release.set()
    threads[0].join(5)
    assert hooks.on_ready() == 200
    assert harness.exercises == 1


def test_ready_stays_503_until_the_warm_up_decode_completes() -> None:
    """The snapshot must not be taken before the offline model has decoded."""
    import threading

    harness = Harness()
    release = threading.Event()
    started = threading.Event()
    order: list[str] = []

    def slow_decode() -> bool:
        started.set()
        release.wait(5)
        order.append("decode")
        return True

    def exercise() -> bool:
        order.append("exercise")
        return True

    threads: list[threading.Thread] = []

    def in_thread(work):
        thread = threading.Thread(target=work)
        threads.append(thread)
        thread.start()

    harness.deps.warm_decode = slow_decode
    harness.deps.exercise = exercise
    harness.deps.run_in_background = in_thread
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 503
    assert started.wait(5)
    assert hooks.on_ready() == 503
    assert hooks.state.warm is False
    release.set()
    threads[0].join(5)
    assert hooks.on_ready() == 200
    # The decode runs before the exercise, so the exercise streams to a warm model.
    assert order == ["decode", "exercise"]
    assert hooks.state.warm_decoded is True


def test_ready_reports_503_and_skips_the_exercise_when_the_warm_up_decode_fails() -> None:
    harness = Harness()
    results = [False, True]
    harness.deps.warm_decode = lambda: results.pop(0)
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 503
    assert harness.exercises == 0
    # The next /ready retries the decode rather than snapshotting without it.
    assert hooks.on_ready() == 200
    assert harness.exercises == 1


def test_validate_replays_the_warm_up_decode_and_reports_200_even_if_it_fails() -> None:
    harness = Harness()
    decodes: list[int] = []

    def decode() -> bool:
        decodes.append(1)
        return len(decodes) == 1

    harness.deps.warm_decode = decode
    hooks = Hooks(harness.deps)
    assert hooks.on_ready() == 200

    assert hooks.on_validate() == 200
    assert len(decodes) == 2
    assert harness.exercises == 2
    assert hooks.state.validated is False


def test_a_ready_request_waits_only_briefly_for_the_listener() -> None:
    """A model that takes minutes to load does not hold a request open."""
    harness = Harness(listening_after=10_000)
    hooks = Hooks(harness.deps)

    assert hooks.on_ready() == 503
    # Lambda stops waiting for an answer after about 10 s; answer well inside it.
    assert sum(harness.sleeps) <= 2


def test_ready_answers_200_at_once_after_the_first_200_without_probing_again() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)
    assert hooks.on_ready() == 200
    probes, spawns = harness.probes, harness.spawns

    for _ in range(3):
        assert hooks.on_ready() == 200
    # Readiness only moves forward, and nothing touches the server after the
    # snapshot answer: no listener probe, no second server, no second warm-up.
    assert harness.probes == probes
    assert harness.spawns == spawns
    assert harness.exercises == 1
    assert harness.sleeps == []


class DeferredWork:
    """run_in_background that holds the work until the test runs it."""

    def __init__(self) -> None:
        self.pending: list = []

    def __call__(self, work) -> None:
        self.pending.append(work)

    def run_all(self) -> None:
        while self.pending:
            self.pending.pop(0)()


def test_validate_answers_200_within_its_wait_while_the_replay_runs() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps, validate_wait_s=7)
    assert hooks.on_ready() == 200
    deferred = DeferredWork()
    harness.deps.run_in_background = deferred
    harness.sleeps.clear()

    assert hooks.on_validate() == 200
    # Answered by the end of its own wait, before Lambda stops waiting (~10 s).
    assert 6.9 <= sum(harness.sleeps) <= 7.2
    assert len(deferred.pending) == 1
    assert hooks.state.validation_finished is False
    assert any("still running" in message for message in harness.messages)


def test_a_repeated_validate_waits_for_the_same_replay_and_starts_no_other() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps, validate_wait_s=7)
    assert hooks.on_ready() == 200
    deferred = DeferredWork()
    harness.deps.run_in_background = deferred

    assert hooks.on_validate() == 200
    assert hooks.on_validate() == 200
    assert len(deferred.pending) == 1
    deferred.run_all()
    harness.sleeps.clear()

    assert hooks.on_validate() == 200
    # Once the replay has finished, later requests are answered at once.
    assert harness.sleeps == []
    assert deferred.pending == []
    # One exercise at /ready, one replay for all three /validate requests.
    assert harness.exercises == 2
    assert hooks.state.validated is True
    assert hooks.state.validate_requests == 3


def test_every_validate_request_is_logged_when_it_arrives() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps)
    hooks.on_ready()

    hooks.on_validate()
    hooks.on_validate()

    assert "validate requested (request 1)" in harness.messages
    assert "validate requested (request 2)" in harness.messages


def test_validate_starts_the_replay_once_the_server_listens_after_a_503() -> None:
    harness = Harness(listening_after=1)
    hooks = Hooks(harness.deps)

    assert hooks.on_validate() == 503
    assert hooks.state.validation_started is False
    assert hooks.on_validate() == 200
    assert hooks.state.validated is True
    assert harness.exercises == 1


def test_validate_answers_200_and_records_failure_when_the_replay_raises() -> None:
    harness = Harness()
    hooks = Hooks(harness.deps, validate_wait_s=1)
    hooks.on_ready()
    deferred = DeferredWork()
    harness.deps.run_in_background = deferred

    def broken() -> bool:
        raise RuntimeError("decode pipe closed")

    harness.deps.warm_decode = broken
    # In production the replay runs on its own thread, so the request is answered.
    assert hooks.on_validate() == 200
    with pytest.raises(RuntimeError):
        deferred.run_all()
    # The replay is marked finished, so a retried /validate is answered at once.
    assert hooks.state.validation_finished is True
    assert hooks.state.validated is False
    harness.sleeps.clear()
    assert hooks.on_validate() == 200
    assert harness.sleeps == []


class FakeClocks:
    def __init__(self, steps: list[tuple[float, float]]) -> None:
        self.wall = 1000.0
        self.mono = 50.0
        self._steps = list(steps)

    def sleep(self, _seconds: float) -> None:
        wall_step, mono_step = self._steps.pop(0)
        self.wall += wall_step
        self.mono += mono_step


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        # Steady one-second ticks: nothing to report.
        ([(1.0, 1.0)] * 4, []),
        # Restored from a snapshot taken 40 s earlier: the wall clock jumps.
        ([(1.0, 1.0), (41.0, 1.0), (1.0, 1.0)], ["resumed after about 40s paused"]),
        # Both clocks agree the MicroVM stopped for 30 s.
        ([(31.0, 31.0)], ["resumed after about 30s paused"]),
        # A slow tick under the threshold is not a pause.
        ([(4.0, 4.0)], []),
    ],
)
def test_watch_for_pauses_logs_only_a_real_pause(steps, expected) -> None:
    clocks = FakeClocks(steps)
    messages: list[str] = []

    watch_for_pauses(
        wall=lambda: clocks.wall,
        monotonic=lambda: clocks.mono,
        sleep=clocks.sleep,
        log=messages.append,
        ticks=len(steps),
    )

    assert [message.split(" (")[0] for message in messages] == expected


def test_hook_responses_close_the_connection() -> None:
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    harness = Harness()
    hooks = Hooks(harness.deps)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hooks))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        connection.request("POST", "/aws/lambda-microvms/runtime/v1/ready", body=b"")
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Connection") == "close"
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()


def test_the_image_allows_ready_well_beyond_the_longest_measured_snapshot_boot() -> None:
    """The snapshot boot has answered /ready 200 about 13 minutes after start.

    The model load before it varies from seconds to more than 11 minutes on the
    same code, so a 15-minute limit leaves too little margin. Read as text: this
    suite has no YAML parser, and CloudFormation's short-form tags need one.
    """
    import re

    template = (Path(__file__).resolve().parents[2] / "template.yaml").read_text()
    ready = re.search(r"^\s+ReadyTimeoutInSeconds:\s*(\d+)\s*$", template, re.MULTILINE)
    validate = re.search(r"^\s+ValidateTimeoutInSeconds:\s*(\d+)\s*$", template, re.MULTILINE)

    assert ready is not None and validate is not None
    assert 1800 <= int(ready.group(1)) <= 3600
    # The schema's ceiling for both; the validation replay needs far less.
    assert int(validate.group(1)) <= 3600
