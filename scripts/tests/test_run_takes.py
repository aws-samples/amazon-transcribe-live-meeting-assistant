# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for scripts/meeting_guest/run_takes.py (no AWS, MCP or Meet: all faked)."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUEST_DIR = ROOT / "scripts" / "meeting_guest"
_spec = importlib.util.spec_from_file_location("run_takes", GUEST_DIR / "run_takes.py")
assert _spec and _spec.loader
rt = importlib.util.module_from_spec(_spec)
sys.modules["run_takes"] = rt
_spec.loader.exec_module(rt)

FIXTURE = GUEST_DIR / "fixtures" / "storyboard.yaml"
MEET = "https://meet.google.com/abc-defg-hij"
STAMP = re.compile(r"^\d\d:\d\d:\d\d (.*)$")


def _wav(path: Path, seconds: float = 2.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x01\x00" * int(16000 * seconds))
    return path


def _storyboard(tmp_path: Path, **take) -> dict:
    _wav(tmp_path / "a.wav")
    _wav(tmp_path / "b.wav", 3.0)
    base = {
        "name": "one",
        "labels": {"demo-session": "one"},
        "speakers": [
            {"name": "Dana Ruiz", "slug": "dana-ruiz", "track": "a.wav"},
            {"name": "Sam Okafor", "slug": "sam-okafor", "track": "b.wav"},
        ],
    }
    return {
        "defaults": {"stack": "LMA", "region": "us-east-1", "meet_url": MEET},
        "takes": [{**base, **take}],
    }


# --- the storyboard -------------------------------------------------------------


def test_the_shipped_storyboard_parses_with_its_defaults():
    takes = rt.load_storyboard(FIXTURE)
    assert [t.name for t in takes] == ["kickoff", "rehearsal"]
    kickoff, rehearsal = takes
    assert kickoff.stack == rehearsal.stack == "LMA"
    assert kickoff.meet_url.startswith(rt.MEET_PREFIX)
    assert kickoff.labels == {"demo-session": "kickoff"}
    assert [s.slug for s in kickoff.speakers] == ["dana-ruiz", "sam-okafor", "lee-park"]
    assert kickoff.speakers[0].track.is_absolute()
    assert kickoff.advance_consent == {"lee-park": "Hi all, Lee here"}
    assert [s.command for s in kickoff.steps] == ["chat", "present", "unpresent"]
    assert kickoff.playback_check and not kickoff.delete_meeting
    assert rehearsal.delete_meeting
    assert len(kickoff.keepalives) == 1


def test_the_shipped_fixtures_use_example_links_only():
    for path in (FIXTURE, GUEST_DIR / "fixtures" / "conversation.txt"):
        text = path.read_text(encoding="utf-8")
        hosts = set(re.findall(r"https?://([^/\s\"]+)", text))
        assert hosts <= {"example.com", "meet.google.com"}, hosts


def test_steps_run_in_time_order_and_a_tie_keeps_file_order(tmp_path):
    steps = [
        {"at": 30, "guest": "dana-ruiz", "command": "unpresent"},
        {"at": 10, "guest": "sam-okafor", "command": "chat", "text": "first"},
        {"at": 10, "guest": "dana-ruiz", "command": "present"},
    ]
    (take,) = rt.parse_storyboard(_storyboard(tmp_path, steps=steps), tmp_path)
    assert [(s.at, s.guest, s.command) for s in take.steps] == [
        (10.0, "sam-okafor", "chat"),
        (10.0, "dana-ruiz", "present"),
        (30.0, "dana-ruiz", "unpresent"),
    ]
    assert [s.line for s in take.steps] == ["chat first", "present", "unpresent"]


@pytest.mark.parametrize(
    "change, message",
    [
        ({"meet_url": "https://example.com/meet"}, "meet_url must start with"),
        ({"labels": {}}, "labels must be a mapping"),
        ({"speakers": []}, "speakers must be a non-empty list"),
        ({"steps": [{"at": 1, "guest": "dana-ruiz", "command": "dance"}]}, "must be one of"),
        ({"steps": [{"at": 1, "guest": "lee-park", "command": "unpresent"}]}, "not a speaker slug"),
        ({"steps": [{"at": 1, "guest": "dana-ruiz", "command": "chat"}]}, "needs text"),
        ({"steps": [{"at": -1, "guest": "dana-ruiz", "command": "unpresent"}]}, "at least 0"),
        (
            {"steps": [{"at": 1, "guest": "dana-ruiz", "command": "unpresent", "text": "x"}]},
            "no text",
        ),
        ({"advance_consent": {"lee-park": "Hi"}}, "not a speaker slug"),
        ({"extra_consenters": -1}, "whole number"),
        ({"colour": "blue"}, "unknown fields"),
        ({"name": "has space"}, "letters, digits"),
    ],
)
def test_invalid_storyboards_say_what_is_wrong(tmp_path, change, message):
    with pytest.raises(rt.StoryboardError, match=message):
        rt.parse_storyboard(_storyboard(tmp_path, **change), tmp_path)


def test_take_names_and_speaker_slugs_must_be_unique(tmp_path):
    data = _storyboard(tmp_path)
    data["takes"].append(dict(data["takes"][0]))
    with pytest.raises(rt.StoryboardError, match="take names must be unique"):
        rt.parse_storyboard(data, tmp_path)
    speakers = [
        {"name": "A", "slug": "a", "track": "a.wav"},
        {"name": "B", "slug": "a", "track": "b.wav"},
    ]
    with pytest.raises(rt.StoryboardError, match="slugs must be unique"):
        rt.parse_storyboard(_storyboard(tmp_path, speakers=speakers), tmp_path)


def test_check_files_reports_missing_tracks_and_keepalives(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path, keepalives=["keep.json"]), tmp_path)
    assert rt.check_files(take) == [f"{tmp_path / 'keep.json'}: no such guest state file"]
    (tmp_path / "a.wav").write_bytes(b"not a wav")
    assert any("a.wav" in p for p in rt.check_files(take))


def test_check_mode_validates_without_aws(tmp_path, capsys):
    path = tmp_path / "board.json"

    path.write_text(json.dumps(_storyboard(tmp_path)), encoding="utf-8")
    assert rt.main([str(path), "--check"]) == 0
    assert "one: 2 speakers, 0 steps" in capsys.readouterr().out
    assert rt.main([str(path), "--check", "--take", "nope"]) == 2


# --- status lines ---------------------------------------------------------------


def test_status_file_lines_are_prefixed_with_the_local_time(tmp_path):
    status = rt.StatusFile(tmp_path / "status.txt", now=lambda: 0.0, echo=False)
    status.write("ARMED one")
    status.write("DONE one m-1")
    lines = (tmp_path / "status.txt").read_text(encoding="utf-8").splitlines()
    assert [STAMP.match(line).group(1) for line in lines] == ["ARMED one", "DONE one m-1"]


def test_status_line_formats():
    assert rt.line_vp_seen("one", "vp-1", "m-1") == "VP seen one vp=vp-1 meeting=m-1"
    assert rt.line_guests_in("one", [10.0, 14.4]).startswith("guests in one (join spread 4 s")
    assert rt.line_consent_granted("one", "T", []) == "consent granted one at T"
    assert (
        rt.line_consent_granted("one", "T", ["Lee Park"])
        == "consent granted one at T (in advance: Lee Park)"
    )
    assert re.fullmatch(
        r"capture start one: tracks play at \d\d:\d\d:\d\d for 125 s",
        rt.line_capture_start("one", 1_767_225_600_000, 125.2),
    )
    step = rt.Step(40, "dana-ruiz", "chat", "hello")
    assert rt.line_step("one", step) == "step one +40s dana-ruiz chat ok"
    assert rt.line_step("one", step, "boom") == "step one +40s dana-ruiz chat FAILED boom"


# --- consent decisions ------------------------------------------------------------

POLICY = rt.ConsentPolicy()


@pytest.mark.parametrize(
    "elapsed, status, resent, greeters, decision",
    [
        (0, "granted", False, False, "granted"),
        (500, "granted", True, True, "granted"),
        (10, "pending", False, False, "wait"),
        (90, "pending", False, False, "resend"),
        (100, "pending", True, False, "wait"),
        (150, "pending", True, True, "fallback"),
        (149, "pending", True, True, "wait"),
        (150, "pending", True, False, "wait"),
        (240, "pending", True, False, "timeout"),
        (240, None, False, True, "timeout"),
    ],
)
def test_consent_decisions(elapsed, status, resent, greeters, decision):
    assert (
        rt.consent_decision(elapsed, status, resent=resent, greeters=greeters, policy=POLICY)
        == decision
    )


def test_a_guest_who_consented_in_advance_greets_instead(tmp_path):
    (take,) = rt.parse_storyboard(
        _storyboard(tmp_path, advance_consent={"sam-okafor": "Hi all"}), tmp_path
    )
    greeters = take.advance_consent
    assert rt.consent_reply(take, "dana-ruiz", greeters, again=False) == "LMA, I consent"
    assert rt.consent_reply(take, "sam-okafor", greeters, again=False) == "Hi all"
    assert rt.consent_reply(take, "sam-okafor", greeters, again=True) == "Hi all (again)"
    assert rt.consent_reply(take, "dana-ruiz", greeters, again=True) == "LMA, I consent"


# --- a whole take, faked ----------------------------------------------------------


class Clock:
    def __init__(self):
        self.t = 1_767_225_600.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


class FakeGuests:
    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.commands: list[tuple[str, str]] = []
        self.left: list[str] = []

    def start(self, state, take, speaker):
        state.write_text("{}", encoding="utf-8")
        return self.outcomes.get(speaker.slug, "in_call")

    def command(self, state, line):
        self.commands.append((Path(state).name, line))

    def leave(self, state):
        self.left.append(Path(state).name)
        Path(state).unlink(missing_ok=True)

    def log(self, state):
        return ['[guest] PLAY scheduled {"delay":19,"seconds":3,"ctxState":"running"}']


class FakeMcp:
    """Answers the runner's tools from a small script of the meeting's life."""

    def __init__(self, clock, consent_after=None, failed_vp_first=True, large_export=False):
        self.clock = clock
        self.large_export = large_export
        self.calls: list[str] = []
        self.list_calls = 0
        self.failed_vp_first = failed_vp_first
        self.consent_after = consent_after  # a callable on the call count, or None (never)
        self.consent_polls = 0

    def call(self, tool, args):
        self.calls.append(tool)
        if tool == "list_meetings" and args.get("status") == "IN_PROGRESS":
            self.list_calls += 1
            if self.list_calls < 3:
                return {"meetings": [{"meetingId": "other", "labels": {"demo-session": "x"}}]}
            return {
                "meetings": [
                    {
                        "meetingId": "m-1",
                        "labels": {"demo-session": "one"},
                        "virtualParticipantId": "vp-1",
                    }
                ]
            }
        if tool == "list_meetings":
            return {"meetings": [{"meetingId": "m-1", "summaryReady": True}]}
        if tool == "list_virtual_participants":
            if self.failed_vp_first:
                return {
                    "virtualParticipants": [
                        {
                            "virtualParticipantId": "vp-0",
                            "status": "FAILED",
                            "createdAt": "2999-01-01T00:00:00Z",
                        },
                        {
                            "virtualParticipantId": "vp-old",
                            "status": "FAILED",
                            "createdAt": "2000-01-01T00:00:00Z",
                        },
                    ]
                }
            return {"virtualParticipants": []}
        if tool == "get_virtual_participant_status":
            return {"status": "JOINED"}
        if tool == "get_meeting_consent":
            self.consent_polls += 1
            granted = self.consent_after is not None and self.consent_after(self)
            return {
                "status": "granted" if granted else "pending",
                "updatedAt": "2026-01-01T00:10:00Z",
                "events": [{"participantName": "Sam Okafor", "source": "pre_meeting"}],
                # As the real tool: whether evidence exists, never the list.
                "hasEvidence": True,
            }
        if tool == "get_meeting_export" and self.large_export:
            return {
                "exportUrl": "https://bucket.example.com/export.json",
                "expiresAt": "x",
                "sizeBytes": 9,
            }
        if tool == "get_meeting_export":
            return {
                "format": "lma-meeting-export",
                "schemaVersion": 1,
                "meeting": {"transcriptRetained": True},
                "transcript": [{"kind": "speech"}, {"kind": "chat"}],
                "summary": {"sections": [{"key": "overview", "text": "SECRET SUMMARY TEXT"}]},
                "whiteboards": [
                    {
                        "title": "Plan",
                        "template": "gaps",
                        "version": 2,
                        "panels": [{"content": "c"}],
                    }
                ],
            }
        if tool == "get_meeting_record":
            assert "consent" in args.get("include", [])
            return {
                "recordings": {"audioUrl": "https://example.com/a"},
                # getMeetingConsent, as get_meeting_record's consent section returns it.
                "consent": {
                    "Consent": {
                        "Evidence": [
                            {
                                "EvidenceId": "e1",
                                "Kind": "screenshot",
                                "Note": "Meeting chat when Sam Okafor consented",
                                "SignedUrl": "https://example.com/SIGNED",
                                "Verification": {"Verdict": "confirmed"},
                            }
                        ]
                    }
                },
            }
        return {}


def _runner(tmp_path, mcp, guests, clock):
    status = rt.StatusFile(tmp_path / "work" / "status.txt", now=clock.now, echo=False)
    return rt.TakeRunner(
        mcp,
        guests,
        status,
        tmp_path / "work",
        tmp_path / "work" / "HOLD",
        now=clock.now,
        sleep=clock.sleep,
    )


def _events(tmp_path) -> list[str]:
    path = tmp_path / "work" / "status.txt"
    return [STAMP.match(line).group(1) for line in path.read_text(encoding="utf-8").splitlines()]


def test_a_take_runs_end_to_end_and_writes_the_status_protocol(tmp_path):
    (tmp_path / "keep.json").write_text("{}", encoding="utf-8")
    steps = [
        {"at": 1, "guest": "sam-okafor", "command": "present", "text": "Plan: a, b"},
        {"at": 2, "guest": "sam-okafor", "command": "unpresent"},
    ]
    data = _storyboard(
        tmp_path,
        steps=steps,
        keepalives=["keep.json"],
        advance_consent={"sam-okafor": "Hi all, Sam here"},
        playback_check=True,
        delete_meeting=True,
    )
    (take,) = rt.parse_storyboard(data, tmp_path)
    clock = Clock()
    # Granted only once everyone has written a second time.
    mcp = FakeMcp(
        clock, consent_after=lambda m: any("(again)" in line for _, line in guests.commands)
    )
    guests = FakeGuests()
    assert _runner(tmp_path, mcp, guests, clock).run(take) == "done"

    events = _events(tmp_path)
    kinds = [e.split(" ")[0] for e in events]
    assert kinds[:6] == ["ARMED", "FAILED", "ARMED", "VP", "VP", "guests"]
    assert "FAILED one VP vp-0 did not join" in events[1]
    assert not any("vp-old" in e for e in events)
    assert events[3] == "VP seen one vp=vp-1 meeting=m-1"
    assert events[4] == "VP joined one (JOINED)"
    assert "advance consent one: sam-okafor greeted instead of replying" in events
    assert "consent one: still pending after 90 s; everyone present writes again" in events
    assert "consent granted one at 2026-01-01T00:10:00Z (in advance: Sam Okafor)" in events
    capture = next(
        i for i, e in enumerate(events) if e.startswith("capture start one: tracks play at")
    )
    assert events[capture].endswith("for 3 s")
    assert events[capture + 1] == "playback one: every guest scheduled its track"
    assert events[capture + 2 : capture + 4] == [
        "step one +1s sam-okafor present ok",
        "step one +2s sam-okafor unpresent ok",
    ]
    tail = events[capture + 4 :]
    assert [e.split(" ")[0] for e in tail] == [
        "track",
        "VP",
        "summary",
        "report",
        "deleted",
        "DONE",
    ]
    assert tail[-1] == "DONE one m-1"

    # Everyone present wrote, twice: the speakers, the greeter and the keepalive.
    first = [c for c in guests.commands if c[1].startswith("chat")][:3]
    assert [line for _, line in first] == [
        "chat LMA, I consent",
        "chat Hi all, Sam here",
        "chat LMA, I consent",
    ]
    assert first[2][0] == "keep.json"
    # The tracks start together.
    plays = {line for _, line in guests.commands if line.startswith("playat")}
    assert len(plays) == 1
    assert "end_virtual_participant" in mcp.calls and "delete_meeting" in mcp.calls
    # Both speakers left once; the keepalive stays.
    assert sorted(n.rsplit("-", 2)[-2] + "-" + n.rsplit("-", 2)[-1] for n in guests.left) == [
        "dana-ruiz.json",
        "sam-okafor.json",
    ]

    report_path = Path(tail[3].split(" ", 2)[2])
    report = report_path.read_text(encoding="utf-8")
    assert "SECRET SUMMARY TEXT" not in report
    assert '"overview"' in report and '"confirmed": 1' in report
    # The evidence entries carry the kind and the verdict, never the link or the note.
    assert "SIGNED" not in report and "Sam Okafor consented" not in report


def test_an_advance_consent_not_applied_falls_back_to_typed_consent(tmp_path):
    (take,) = rt.parse_storyboard(
        _storyboard(tmp_path, advance_consent={"sam-okafor": "Hi all"}), tmp_path
    )
    clock = Clock()
    guests = FakeGuests()
    mcp = FakeMcp(
        clock,
        consent_after=lambda m: (
            ("sam-okafor", "chat LMA, I consent")
            in [(n.split("-", 2)[-1].removesuffix(".json"), line) for n, line in guests.commands]
        ),
        failed_vp_first=False,
    )
    assert _runner(tmp_path, mcp, guests, clock).run(take) == "done"
    events = _events(tmp_path)
    assert any(e.startswith("advance consent one: not applied after 150 s") for e in events)


def test_consent_that_never_comes_fails_the_take_and_stops_the_guests(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path), tmp_path)
    clock = Clock()
    guests = FakeGuests()
    mcp = FakeMcp(clock, consent_after=None, failed_vp_first=False)
    assert _runner(tmp_path, mcp, guests, clock).run(take) == "failed"
    assert _events(tmp_path)[-1] == "FAILED one consent still pending after 240 s"
    assert len(guests.left) == 2
    # The VP had joined, so it is ended rather than left in the meeting.
    assert mcp.calls.count("end_virtual_participant") == 1


def test_a_guest_meet_never_admits_fails_the_take(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path), tmp_path)
    clock = Clock()
    guests = FakeGuests({"sam-okafor": "gave_up"})
    assert (
        _runner(tmp_path, FakeMcp(clock, failed_vp_first=False), guests, clock).run(take)
        == "failed"
    )
    assert _events(tmp_path)[-1].startswith(
        "FAILED one guests not all in the call: [('sam-okafor', 'gave_up')]"
    )


def test_a_hold_file_stops_the_chain_before_it_arms(tmp_path):
    data = _storyboard(tmp_path)
    data["takes"].append({**data["takes"][0], "name": "two"})
    takes = rt.parse_storyboard(data, tmp_path)
    clock = Clock()
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "HOLD").write_text("lunch\n", encoding="utf-8")
    runner = _runner(tmp_path, FakeMcp(clock), FakeGuests(), clock)
    assert rt.run_chain(runner, takes) == 1
    assert _events(tmp_path) == ["HOLD one: not armed (lunch)"]


def test_the_next_take_arms_only_after_the_previous_is_done(tmp_path):
    data = _storyboard(tmp_path)
    data["takes"].append({**data["takes"][0], "name": "two"})
    takes = rt.parse_storyboard(data, tmp_path)
    clock = Clock()
    mcp = FakeMcp(clock, consent_after=None, failed_vp_first=False)
    assert rt.run_chain(_runner(tmp_path, mcp, FakeGuests(), clock), takes) == 1
    events = _events(tmp_path)
    assert "ARMED one" in events and not any("two" in e for e in events)


def test_a_vp_that_never_appears_times_out(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path, arm_timeout_min=1), tmp_path)
    clock = Clock()

    class NoMeeting(FakeMcp):
        def call(self, tool, args):
            if tool == "list_meetings":
                return {"meetings": []}
            return super().call(tool, args)

    assert (
        _runner(tmp_path, NoMeeting(clock, failed_vp_first=False), FakeGuests(), clock).run(take)
        == "failed"
    )
    assert _events(tmp_path)[-1] == "FAILED one no Virtual Participant within 1 min"


def test_labels_must_all_match():
    assert rt.labels_match({"a": "1", "b": "2"}, {"a": "1"})
    assert not rt.labels_match({"a": "1"}, {"a": "1", "b": "2"})
    assert not rt.labels_match(None, {"a": "1"})


def test_a_large_export_is_read_from_its_link_for_the_report(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path), tmp_path)
    clock = Clock()
    runner = _runner(tmp_path, FakeMcp(clock, large_export=True), FakeGuests(), clock)
    (tmp_path / "work").mkdir(exist_ok=True)
    read = []
    runner.read_url = lambda url: (read.append(url), {"transcript": [{"kind": "speech"}] * 4})[1]
    report = json.loads(runner.write_report(take, "m-1").read_text(encoding="utf-8"))
    assert read == ["https://bucket.example.com/export.json"]
    assert report["transcript"]["segments"] == 4


def test_an_export_link_that_cannot_be_read_fails_the_report(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path), tmp_path)
    clock = Clock()
    runner = _runner(tmp_path, FakeMcp(clock, large_export=True), FakeGuests(), clock)

    def broken(url):
        raise OSError("expired")

    runner.read_url = broken
    with pytest.raises(rt.TakeFailed, match="could not be read from its link"):
        runner.write_report(take, "m-1")


def test_parts_an_export_does_not_carry_are_null_in_the_report(tmp_path):
    (take,) = rt.parse_storyboard(_storyboard(tmp_path), tmp_path)
    report = rt.build_report(take, "m-1", {"actionItems": [{"text": "a"}]}, {}, {})
    assert report["counts"]["actionItems"] == 1
    # A stack whose export lists no decisions or risks: unknown, not zero.
    assert report["counts"]["decisions"] is None and report["counts"]["risks"] is None
    listed = rt.build_report(take, "m-1", {"decisions": [{"text": "d"}], "risks": []}, {}, {})
    assert listed["counts"]["decisions"] == 1 and listed["counts"]["risks"] == 0
