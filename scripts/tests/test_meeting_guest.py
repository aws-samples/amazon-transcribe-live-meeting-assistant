# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for scripts/meeting_guest (no AWS)."""

from __future__ import annotations

import base64
import importlib.util
import io
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "meeting_guest", ROOT / "scripts" / "meeting_guest" / "meeting_guest.py"
)
assert _spec and _spec.loader
mg = importlib.util.module_from_spec(_spec)
sys.modules["meeting_guest"] = mg  # dataclasses look their module up here
_spec.loader.exec_module(mg)

VP_TD = {
    "taskDefinitionArn": "arn:aws:ecs:us-west-2:111122223333:task-definition/vp:7",
    "taskRoleArn": "arn:aws:iam::111122223333:role/vp-task",
    "executionRoleArn": "arn:aws:iam::111122223333:role/vp-exec",
    "cpu": "2048",
    "memory": "4096",
    "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
    "containerDefinitions": [
        {
            "name": "scribe",
            "image": "111122223333.dkr.ecr.us-west-2.amazonaws.com/vp:latest",
            "environment": [{"name": "RECORDINGS_BUCKET_NAME", "value": "recordings"}],
            "logConfiguration": {
                "logDriver": "awslogs",
                "options": {
                    "awslogs-group": "/vp/fargate",
                    "awslogs-stream-prefix": "lmavirtualparticipant",
                },
                "secretOptions": [],
            },
        }
    ],
}


def _guest_td() -> dict:
    return mg.guest_task_definition(VP_TD, "LMA-meeting-guest", "console.log('hi');\n")


def test_guest_task_definition_has_no_task_role_and_no_vp_environment():
    td = _guest_td()
    assert "taskRoleArn" not in td
    container = td["containerDefinitions"][0]
    assert "environment" not in container
    assert container["name"] == mg.CONTAINER_NAME


def test_guest_task_definition_keeps_the_vp_image_execution_role_size_and_platform():
    td = _guest_td()
    container = td["containerDefinitions"][0]
    assert container["image"] == VP_TD["containerDefinitions"][0]["image"]
    assert td["executionRoleArn"] == VP_TD["executionRoleArn"]
    assert (td["cpu"], td["memory"]) == ("2048", "4096")
    assert td["runtimePlatform"] == VP_TD["runtimePlatform"]


def test_guest_logs_go_to_the_vp_log_group_under_their_own_prefix():
    options = _guest_td()["containerDefinitions"][0]["logConfiguration"]["options"]
    assert options["awslogs-group"] == "/vp/fargate"
    assert options["awslogs-stream-prefix"] == mg.LOG_STREAM_PREFIX
    # The VP's own definition is left as it was.
    assert VP_TD["containerDefinitions"][0]["logConfiguration"]["options"][
        "awslogs-stream-prefix"
    ] == ("lmavirtualparticipant")


def test_container_command_carries_the_script_intact():
    script = 'const q = "it\'s"; console.log(`$HOME ${q}`);\n'
    command = mg.container_command(script)
    encoded = command.split("echo ", 1)[1].split(" | base64", 1)[0]
    assert base64.b64decode(encoded).decode("utf-8") == script
    assert "exec node /srv/meeting-guest.mjs" in command


def test_the_shipped_guest_script_fits_in_a_task_definition():
    command = mg.container_command(mg.GUEST_SCRIPT.read_text(encoding="utf-8"))
    assert len(command) < 32 * 1024


def test_a_registered_revision_is_reused_only_when_it_matches():
    wanted = _guest_td()
    registered = {**wanted, "taskDefinitionArn": "arn:...:LMA-meeting-guest:3"}
    assert mg.same_definition(registered, wanted)
    changed = mg.guest_task_definition(VP_TD, "LMA-meeting-guest", "console.log('changed');\n")
    assert not mg.same_definition(registered, changed)
    with_role = {**registered, "taskRoleArn": "arn:aws:iam::111122223333:role/any"}
    assert not mg.same_definition(with_role, wanted)


def test_commands_are_one_line_each():
    commands = mg.append_command([], "chat LMA what was\njust discussed?")
    assert commands == ["chat LMA what was just discussed?"]
    assert mg.append_command(commands, "leave") == [*commands, "leave"]
    with pytest.raises(ValueError):
        mg.append_command(commands, "   \n")


def test_log_outcome_reads_the_guest_markers():
    assert mg.log_outcome(["10:00:01 [guest] join clicked"]) is None
    assert mg.log_outcome(["[guest] join clicked", "[guest] IN CALL"]) == "in_call"
    assert mg.log_outcome(["[guest] not admitted", "[guest] GAVE UP"]) == "gave_up"


class _FakePolly:
    def __init__(self):
        self.calls = []

    def synthesize_speech(self, **kwargs):
        self.calls.append(kwargs)
        return {"AudioStream": io.BytesIO(b"\x01\x00" * 1600)}


def test_synthesized_conversation_is_a_mono_16k_wav_of_every_turn():
    polly = _FakePolly()
    audio = mg.synthesize_conversation(polly, [("Ruth", "Hello."), ("Stephen", "Hi.")])
    assert [c["VoiceId"] for c in polly.calls] == ["Ruth", "Stephen"]
    with wave.open(io.BytesIO(audio)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        assert w.getnframes() > 2 * 1600


def test_guest_state_names_its_log_stream_after_the_task():
    state = mg.GuestState(
        stack="LMA",
        region="us-west-2",
        cluster_arn="arn:cluster",
        task_arn="arn:aws:ecs:us-west-2:111122223333:task/cluster/0123abcd",
        bucket="recordings",
        prefix="meeting-guest/x",
        log_group="/vp/fargate",
    )
    assert state.log_stream == "meeting-guest/guest/0123abcd"


def test_the_start_command_passes_its_options_to_start_guest(monkeypatch, tmp_path):
    seen = {}

    def fake_start(session, stack, meet_url, name, audio, max_minutes, lead_in_s, start_audio):
        seen.update(
            stack=stack,
            meet_url=meet_url,
            name=name,
            max_minutes=max_minutes,
            lead_in_s=lead_in_s,
            start_audio=start_audio,
        )
        return mg.GuestState(
            stack=stack,
            region="us-west-2",
            cluster_arn="arn:cluster",
            task_arn="arn:aws:ecs:us-west-2:111122223333:task/cluster/abc",
            bucket="recordings",
            prefix="meeting-guest/x",
            log_group="/vp/fargate",
        )

    monkeypatch.setattr(mg, "start_guest", fake_start)
    state = tmp_path / "guest.json"
    argv = ["--state", str(state), "--region", "us-west-2", "start", "--stack", "LMA"]
    argv += [
        "--meet-url",
        "https://meet.google.com/abc-defg-hij",
        "--lead-in",
        "5",
        "--max-minutes",
        "8",
    ]
    assert mg.main(argv) == 0
    assert seen == {
        "stack": "LMA",
        "meet_url": "https://meet.google.com/abc-defg-hij",
        "name": "Conference Room 4",
        "max_minutes": 8,
        "lead_in_s": 5.0,
        "start_audio": "on-join",
    }
    assert state.exists()


def test_start_audio_defaults_to_on_join_and_rejects_other_modes():
    assert mg.START_AUDIO_MODES[0] == "on-join"
    with pytest.raises(ValueError):
        mg.start_guest(None, "LMA", "https://meet.google.com/abc-defg-hij", start_audio="later")


def test_the_shipped_guest_plays_on_join_unless_told_to_wait():
    script = mg.GUEST_SCRIPT.read_text(encoding="utf-8")
    assert "process.env.START_AUDIO || 'on-join'" in script
    # In-page media only: Chrome's fake capture device would also replace a screen share.
    assert "--use-fake-device-for-media-stream" not in script
    assert "context.addInitScript" in script and "context.route(" in script


def test_command_lines_for_every_guest_command():
    assert mg.command_line("chat", "hello all") == "chat hello all"
    assert mg.command_line("present") == "present"
    assert mg.command_line("present", "Plan: a, b") == "present Plan: a, b"
    assert mg.command_line("playat", epoch_ms=1767225600000) == "playat 1767225600000"
    for cmd in ("unpresent", "probe", "tiles", "shot", "leave"):
        assert mg.command_line(cmd) == cmd
    with pytest.raises(ValueError):
        mg.command_line("playat")
    with pytest.raises(ValueError):
        mg.command_line("dance")


def test_playback_reports_read_the_guest_log():
    messages = [
        "10:00:01 [guest] MIC unmuted",
        '10:00:02 [guest] PLAY scheduled {"delay":19.5,"seconds":120.2,"ctxState":"running"}',
        "10:00:03 [guest] PLAY scheduled not-json",
    ]
    assert mg.playback_reports(messages) == [
        {"delay": 19.5, "seconds": 120.2, "ctxState": "running"}
    ]


@pytest.mark.parametrize(
    "argv, line",
    [
        (["present"], "present"),
        (["present", "Plan: a, b"], "present Plan: a, b"),
        (["unpresent"], "unpresent"),
        (["tiles"], "tiles"),
        (["playat", "1767225600000"], "playat 1767225600000"),
        (["chat", "hi"], "chat hi"),
    ],
)
def test_cli_commands_write_their_line(monkeypatch, tmp_path, argv, line):
    state = tmp_path / "guest.json"
    mg.save_state(
        state,
        mg.GuestState(
            stack="LMA",
            region="us-west-2",
            cluster_arn="arn:cluster",
            task_arn="arn:aws:ecs:us-west-2:111122223333:task/cluster/abc",
            bucket="recordings",
            prefix="meeting-guest/x",
            log_group="/vp/fargate",
        ),
    )
    sent = []

    def fake_send(session, guest, text):
        sent.append(text)
        guest.commands = [*guest.commands, text]
        return guest

    monkeypatch.setattr(mg, "send_command", fake_send)
    assert mg.main(["--state", str(state), *argv]) == 0
    assert sent == [line]
    assert mg.load_state(state).commands == [line]


class _Guests:
    """Fake guest tasks for join_meeting: each wait returns the next outcome after
    the time given with it; the logs say whether a guest reached Meet's page."""

    def __init__(self, monkeypatch, outcomes, logs=None):
        self.now = 0.0
        self.outcomes = list(outcomes)
        self.logs = logs or {}
        self.started: list = []
        self.stopped: list = []
        self.waits: list = []
        monkeypatch.setattr(
            mg,
            "guest_log",
            lambda _s, state: self.logs.get(state.task_arn, ["[guest] join clicked"]),
        )

    def clock(self) -> float:
        return self.now

    def start(self):
        self.now += 5
        state = mg.GuestState(
            "LMA", "us-west-2", "c", f"arn:task/{len(self.started)}", "b", "p", "g"
        )
        self.started.append(state)
        return state

    def wait(self, _session, _state, timeout_s):
        self.waits.append(timeout_s)
        outcome, took = self.outcomes.pop(0)
        self.now += min(took, timeout_s)
        return outcome

    def stop(self, _session, state, leave_first=True):
        assert leave_first is False
        self.stopped.append(state.task_arn)

    def join(self):
        return mg.join_meeting(
            None,
            self.start,
            attempts=3,
            budget_s=600,
            task_wait_s=300,
            clock=self.clock,
            wait=self.wait,
            stop=self.stop,
        )


def test_join_meeting_returns_the_guest_that_got_in_and_stops_the_ones_turned_away(monkeypatch):
    guests = _Guests(monkeypatch, [("gave_up", 120), ("in_call", 60)])
    result = guests.join()
    assert result.outcome == "in_call"
    assert result.state is guests.started[1]
    assert guests.stopped == ["arn:task/0"]
    assert result.tries == ["turned away", "in the call"]


def test_join_meeting_waits_no_longer_than_the_task_wait_or_the_budget_left(monkeypatch):
    guests = _Guests(monkeypatch, [("timeout", 1e9)] * 3)
    result = guests.join()
    assert result.outcome == "not_admitted"
    assert result.state is None
    # Each task takes 5 s to start: 300 s for the first, then what is left of 600.
    assert guests.waits == [300, 290]
    assert guests.stopped == ["arn:task/0", "arn:task/1"]
    assert guests.now <= 600
    assert "not admitted in 300s" in result.describe()


def test_no_further_guest_is_started_with_too_little_of_the_budget_left(monkeypatch):
    guests = _Guests(monkeypatch, [("gave_up", 250), ("gave_up", 250), ("in_call", 1)])
    result = guests.join()
    # 510 s gone after two guests: 90 s left is less than a task needs.
    assert result.outcome == "not_admitted"
    assert len(guests.started) == 2


def test_join_meeting_gives_up_after_its_attempts_when_meet_turns_every_guest_away(monkeypatch):
    guests = _Guests(monkeypatch, [("gave_up", 30)] * 3)
    result = guests.join()
    assert result.outcome == "not_admitted"
    assert result.tries == ["turned away"] * 3
    assert len(guests.stopped) == 3


def test_a_guest_that_never_reached_meet_fails_rather_than_counting_as_a_refusal(monkeypatch):
    guests = _Guests(
        monkeypatch,
        [("timeout", 1e9)],
        logs={"arn:task/0": ["[guest] warm-up failed (continuing): x"]},
    )
    result = guests.join()
    assert result.outcome == "no_join_attempt"
    assert len(guests.started) == 1 and guests.stopped == ["arn:task/0"]


def test_a_guest_whose_wait_the_budget_cut_short_counts_as_not_admitted(monkeypatch):
    # Two refusals use 470 s; the third task gets 125 s and never reaches Meet.
    guests = _Guests(
        monkeypatch,
        [("gave_up", 230), ("gave_up", 230), ("timeout", 1e9)],
        logs={"arn:task/2": ["[guest] warm-up failed (continuing): x"]},
    )
    result = guests.join()
    assert result.outcome == "not_admitted"
    assert guests.waits[-1] < 300
    assert result.tries[-1].endswith("(the budget's last)")
    assert guests.stopped == ["arn:task/0", "arn:task/1", "arn:task/2"]


def test_a_guest_task_that_ended_on_its_own_is_not_retried(monkeypatch):
    guests = _Guests(monkeypatch, [("stopped", 40)])
    result = guests.join()
    assert result.outcome == "stopped"
    assert result.tries == ["ended without joining (stopped)"]
    assert len(guests.started) == 1 and guests.stopped == ["arn:task/0"]


def test_a_guest_whose_wait_raises_is_stopped_before_the_error_goes_on(monkeypatch):
    guests = _Guests(monkeypatch, [])
    with pytest.raises(IndexError):
        guests.join()
    assert guests.stopped == ["arn:task/0"]


def test_a_guest_whose_log_cannot_be_read_after_a_time_out_is_stopped(monkeypatch):
    guests = _Guests(monkeypatch, [("timeout", 1e9)])

    def unreadable(_session, _state):
        raise RuntimeError("throttled")

    monkeypatch.setattr(mg, "guest_log", unreadable)
    with pytest.raises(RuntimeError):
        guests.join()
    assert guests.stopped == ["arn:task/0"]


def test_every_line_read_as_reaching_meet_is_one_the_guest_script_logs():
    script = (ROOT / "scripts" / "meeting_guest" / "guest.mjs").read_text(encoding="utf-8")
    for mark in mg.REACHED_MEET:
        assert f"'{mark}'" in script, mark
