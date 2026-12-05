#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Run simulated Google Meet meetings ("takes") from a storyboard, end to end.

Each take is one meeting: several scripted guests (``meeting_guest.py``), each
playing its own speaker track (``scripts/synthetic_meetings/speaker_tracks.py``),
in a Google Meet that a Virtual Participant (VP) of the stack joins. For each
take, in storyboard order, the runner:

1. writes ``ARMED <take>`` and waits for an in-progress meeting carrying the
   take's labels whose VP has joined (a person, or a schedule, starts the VP); a
   VP started after arming that FAILED is reported and the take re-armed;
2. starts every speaker guest at once (one that Meet turns away is started
   again, up to four tasks), with its track held until ``playat``;
3. waits for the VP to count everyone, then has every guest and keepalive guest
   reply to the consent request (a guest who consented in advance greets the
   chat instead), writes again at 90 s if consent is still pending, and waits
   for the grant;
4. starts every track at one moment, runs the timed chat and screen-share
   steps, waits for the end of the track and live guidance's last pass, ends
   the VP, has the guests leave, and waits for the summary;
5. writes a JSON report of what the meeting produced, optionally deletes the
   meeting, and writes ``DONE <take> <meetingId>``; the next take then arms.

Progress goes to a status file, one line per event prefixed ``HH:MM:SS``, for a
person or another program to follow (see README.md beside this file). A HOLD
file beside it stops the next take from arming.

    run_takes.py storyboard.yaml --key-file ~/.lma/mcp-api-key.json
    run_takes.py storyboard.yaml --check     # validate the storyboard and tracks only

Uses ``AWS_PROFILE`` for the guests (ECS, S3, CloudWatch Logs) and the MCP API
key in ``--key-file`` for everything about the meeting.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Protocol

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import meeting_guest as mg  # noqa: E402  pylint: disable=wrong-import-position
from mcp_client import McpClient, McpError  # noqa: E402  pylint: disable=wrong-import-position

REPO = HERE.parents[1]
DEFAULT_WORK_DIR = REPO / "scratch" / "meeting-takes"
MEET_PREFIX = "https://meet.google.com/"
STEP_COMMANDS = ("chat", "present", "unpresent")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
CONSENT_TEXT = "LMA, I consent"
VP_JOINED = ("JOINED", "ACTIVE")
VP_OVER = ("FAILED", "ENDED", "COMPLETED")
#: Guest tasks started per speaker before the take gives up on Meet admitting it.
GUEST_TASKS = 4


class StoryboardError(ValueError):
    """The storyboard is not valid; the message says where."""


# --- the storyboard -------------------------------------------------------------


@dataclass(frozen=True)
class Speaker:
    name: str
    slug: str
    track: Path


@dataclass(frozen=True)
class Step:
    at: float
    guest: str
    command: str
    text: str = ""

    @property
    def line(self) -> str:
        return mg.command_line(self.command, self.text)


@dataclass
class Take:
    name: str
    meet_url: str
    stack: str
    region: str
    labels: dict[str, str]
    speakers: list[Speaker]
    keepalives: list[Path] = field(default_factory=list)
    extra_consenters: int = 0
    advance_consent: dict[str, str] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=list)
    delete_meeting: bool = False
    playback_check: bool = False
    max_minutes: int = 40
    consent_text: str = CONSENT_TEXT
    tail_s: float = 90.0
    arm_timeout_min: float = 60.0


TAKE_FIELDS = {
    "name",
    "meet_url",
    "stack",
    "region",
    "labels",
    "speakers",
    "keepalives",
    "extra_consenters",
    "advance_consent",
    "steps",
    "delete_meeting",
    "playback_check",
    "max_minutes",
    "consent_text",
    "tail_s",
    "arm_timeout_min",
}


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StoryboardError(f"{where}: must be a non-empty string")
    return value.strip()


def _number(value: Any, where: str, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        raise StoryboardError(f"{where}: must be a number of at least {minimum:g}")
    return float(value)


def _path(value: Any, where: str, base: Path) -> Path:
    path = Path(_str(value, where)).expanduser()
    return Path(os.path.normpath(path if path.is_absolute() else base / path))


def parse_steps(raw: Any, where: str, slugs: set[str]) -> list[Step]:
    """Timed steps, in the order they run (by ``at``; a tie keeps the file's order)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise StoryboardError(f"{where}: must be a list")
    steps = []
    for i, item in enumerate(raw):
        here = f"{where}[{i}]"
        if not isinstance(item, dict):
            raise StoryboardError(f"{here}: must be a mapping")
        unknown = set(item) - {"at", "guest", "command", "text"}
        if unknown:
            raise StoryboardError(f"{here}: unknown fields {sorted(unknown)}")
        command = _str(item.get("command"), f"{here}.command")
        if command not in STEP_COMMANDS:
            raise StoryboardError(f"{here}.command: must be one of {STEP_COMMANDS}")
        guest = _str(item.get("guest"), f"{here}.guest")
        if guest not in slugs:
            raise StoryboardError(f"{here}.guest: {guest!r} is not a speaker slug")
        text = item.get("text") or ""
        if not isinstance(text, str):
            raise StoryboardError(f"{here}.text: must be a string")
        text = " ".join(text.split())
        if command == "chat" and not text:
            raise StoryboardError(f"{here}.text: a chat step needs text")
        if command == "unpresent" and text:
            raise StoryboardError(f"{here}.text: unpresent takes no text")
        steps.append(Step(_number(item.get("at"), f"{here}.at"), guest, command, text))
    return sorted(steps, key=lambda s: s.at)


def parse_take(raw: Any, index: int, defaults: dict[str, Any], base: Path) -> Take:
    where = f"takes[{index}]"
    if not isinstance(raw, dict):
        raise StoryboardError(f"{where}: must be a mapping")
    unknown = set(raw) - TAKE_FIELDS
    if unknown:
        raise StoryboardError(f"{where}: unknown fields {sorted(unknown)}")
    data = {**defaults, **raw}
    name = _str(data.get("name"), f"{where}.name")
    if not NAME.fullmatch(name):
        raise StoryboardError(f"{where}.name: letters, digits, '.', '_' and '-' only")
    where = f"take {name}"
    meet_url = _str(data.get("meet_url"), f"{where}: meet_url")
    if not meet_url.startswith(MEET_PREFIX):
        raise StoryboardError(f"{where}: meet_url must start with {MEET_PREFIX}")
    labels = data.get("labels")
    if not isinstance(labels, dict) or not labels:
        raise StoryboardError(f"{where}: labels must be a mapping with at least one label")
    labels = {
        _str(k, f"{where}: label key"): _str(v, f"{where}: labels.{k}") for k, v in labels.items()
    }

    raw_speakers = data.get("speakers")
    if not isinstance(raw_speakers, list) or not raw_speakers:
        raise StoryboardError(f"{where}: speakers must be a non-empty list")
    speakers = []
    for i, item in enumerate(raw_speakers):
        here = f"{where}: speakers[{i}]"
        if not isinstance(item, dict):
            raise StoryboardError(f"{here}: must be a mapping")
        slug = _str(item.get("slug"), f"{here}.slug")
        if not SLUG.fullmatch(slug):
            raise StoryboardError(f"{here}.slug: lower-case letters, digits and '-' only")
        speakers.append(
            Speaker(
                _str(item.get("name"), f"{here}.name"),
                slug,
                _path(item.get("track"), f"{here}.track", base),
            )
        )
    slugs = [s.slug for s in speakers]
    if len(set(slugs)) != len(slugs):
        raise StoryboardError(f"{where}: speaker slugs must be unique")

    keepalives = data.get("keepalives") or []
    if not isinstance(keepalives, list):
        raise StoryboardError(f"{where}: keepalives must be a list of guest state files")
    advance = data.get("advance_consent") or {}
    if not isinstance(advance, dict):
        raise StoryboardError(f"{where}: advance_consent must map a speaker slug to a greeting")
    for slug, greeting in advance.items():
        if slug not in slugs:
            raise StoryboardError(f"{where}: advance_consent: {slug!r} is not a speaker slug")
        _str(greeting, f"{where}: advance_consent.{slug}")
    extra = data.get("extra_consenters", 0)
    if isinstance(extra, bool) or not isinstance(extra, int) or extra < 0:
        raise StoryboardError(f"{where}: extra_consenters must be a whole number, 0 or more")
    for flag in ("delete_meeting", "playback_check"):
        if not isinstance(data.get(flag, False), bool):
            raise StoryboardError(f"{where}: {flag} must be true or false")
    return Take(
        name=name,
        meet_url=meet_url,
        stack=_str(data.get("stack"), f"{where}: stack"),
        region=_str(data.get("region"), f"{where}: region"),
        labels=labels,
        speakers=speakers,
        keepalives=[_path(k, f"{where}: keepalives", base) for k in keepalives],
        extra_consenters=extra,
        advance_consent={k: " ".join(v.split()) for k, v in advance.items()},
        steps=parse_steps(data.get("steps"), f"{where}: steps", set(slugs)),
        delete_meeting=data.get("delete_meeting", False),
        playback_check=data.get("playback_check", False),
        max_minutes=int(_number(data.get("max_minutes", 40), f"{where}: max_minutes", 5)),
        consent_text=_str(data.get("consent_text", CONSENT_TEXT), f"{where}: consent_text"),
        tail_s=_number(data.get("tail_s", 90.0), f"{where}: tail_s"),
        arm_timeout_min=_number(data.get("arm_timeout_min", 60.0), f"{where}: arm_timeout_min", 1),
    )


def parse_storyboard(data: Any, base: Path) -> list[Take]:
    """Every take of a storyboard; ``defaults`` apply to each take that does not set a field."""
    if not isinstance(data, dict):
        raise StoryboardError("the storyboard must be a mapping with a 'takes' list")
    unknown = set(data) - {"defaults", "takes"}
    if unknown:
        raise StoryboardError(f"unknown top-level fields {sorted(unknown)}")
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise StoryboardError("defaults: must be a mapping")
    bad = set(defaults) - (TAKE_FIELDS - {"name"})
    if bad:
        raise StoryboardError(f"defaults: unknown fields {sorted(bad)}")
    raw = data.get("takes")
    if not isinstance(raw, list) or not raw:
        raise StoryboardError("takes: must be a non-empty list")
    takes = [parse_take(item, i, defaults, base) for i, item in enumerate(raw)]
    names = [t.name for t in takes]
    if len(set(names)) != len(names):
        raise StoryboardError("take names must be unique")
    return takes


def load_storyboard(path: Path) -> list[Take]:
    """A storyboard from a .yaml, .yml or .json file; relative paths are from its folder."""
    text = path.read_text(encoding="utf-8")
    if path.suffix in (".yaml", ".yml"):
        import yaml  # pylint: disable=import-outside-toplevel

        data = yaml.safe_load(text)
    else:
        data = json.loads(text)
    return parse_storyboard(data, path.resolve().parent)


def track_seconds(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def check_files(take: Take) -> list[str]:
    """What is missing or unreadable among a take's tracks and keepalive state files."""
    problems = []
    for speaker in take.speakers:
        if not speaker.track.is_file():
            problems.append(f"{speaker.track}: no such track")
            continue
        try:
            with wave.open(str(speaker.track)) as w:
                if w.getnchannels() != 1 or w.getnframes() == 0:
                    problems.append(f"{speaker.track}: not a mono WAV with audio")
        except (OSError, wave.Error, EOFError) as err:
            problems.append(f"{speaker.track}: {err}")
    for path in take.keepalives:
        if not path.is_file():
            problems.append(f"{path}: no such guest state file")
    return problems


# --- the status file ------------------------------------------------------------


def hhmmss(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s).strftime("%H:%M:%S")


class StatusFile:
    """Appends ``HH:MM:SS <line>`` to the status file and echoes it."""

    def __init__(self, path: Path, now: Callable[[], float] = time.time, echo: bool = True):
        self.path = path
        self.now = now
        self.echo = echo

    def write(self, line: str) -> str:
        text = f"{hhmmss(self.now())} {line}"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(text + "\n")
        if self.echo:
            print(text, flush=True)
        return text


def line_vp_seen(take: str, vp: str, meeting: str) -> str:
    return f"VP seen {take} vp={vp} meeting={meeting}"


def line_guests_in(take: str, join_times: Iterable[float]) -> str:
    times = list(join_times)
    spread = max(times) - min(times) if times else 0.0
    return (
        f"guests in {take} (join spread {spread:.0f} s; "
        "the tracks start together, so it does not matter)"
    )


def line_consent_granted(take: str, at: str, advance: list[str]) -> str:
    return f"consent granted {take} at {at}" + (
        f" (in advance: {', '.join(advance)})" if advance else ""
    )


def line_capture_start(take: str, start_ms: int, seconds: float) -> str:
    return f"capture start {take}: tracks play at {hhmmss(start_ms / 1000)} for {seconds:.0f} s"


def line_step(take: str, step: Step, error: Optional[str] = None) -> str:
    outcome = "ok" if error is None else f"FAILED {error}"
    return f"step {take} +{step.at:g}s {step.guest} {step.command} {outcome}"


# --- consent --------------------------------------------------------------------


@dataclass(frozen=True)
class ConsentPolicy:
    """When the runner replies, writes again, falls back and gives up (seconds).

    The VP counts the people present every 20 s, and someone new joining makes
    everyone present have to be seen again: ``settle_s`` after the last guest is
    in, before anyone replies, covers one count. Times from the first reply.
    """

    settle_s: float = 30.0
    resend_s: float = 90.0
    fallback_s: float = 150.0
    timeout_s: float = 240.0
    poll_s: float = 8.0


def consent_decision(
    elapsed: float, status: Optional[str], *, resent: bool, greeters: bool, policy: ConsentPolicy
) -> str:
    """``granted``, ``timeout``, ``fallback`` (greeters type the consent),
    ``resend`` (everyone present writes again) or ``wait``."""
    if status == "granted":
        return "granted"
    if elapsed >= policy.timeout_s:
        return "timeout"
    if greeters and elapsed >= policy.fallback_s:
        return "fallback"
    if not resent and elapsed >= policy.resend_s:
        return "resend"
    return "wait"


def consent_reply(take: Take, slug: str, greeters: dict[str, str], again: bool) -> str:
    """What one speaker writes: the consent, or (consented in advance) its greeting."""
    greeting = greeters.get(slug)
    if greeting is None:
        return take.consent_text
    return f"{greeting} (again)" if again else greeting


# --- the report -----------------------------------------------------------------


def _count(value: Any) -> int:
    return len(value) if isinstance(value, (list, dict)) else 0


def build_report(
    take: Take, meeting_id: str, export: dict, consent: dict, record: dict
) -> dict[str, Any]:
    """The structure of what the take produced: counts and keys, never summary text."""
    meeting = export.get("meeting") or {}
    transcript = export.get("transcript") or []
    verdicts: dict[str, int] = {}
    evidence = []
    # get_meeting_consent says only whether evidence exists; each image and its
    # check come from get_meeting_record's consent section (getMeetingConsent).
    # Only the kind and the verdict are copied: never a signed link or a note.
    record_consent = ((record.get("consent") or {}).get("Consent")) or {}
    for item in record_consent.get("Evidence") or []:
        verdict = (item.get("Verification") or {}).get("Verdict") or "unchecked"
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
        evidence.append(
            {"evidenceId": item.get("EvidenceId"), "kind": item.get("Kind"), "verdict": verdict}
        )
    recordings = record.get("recordings") or {}
    expected = len(take.speakers) + len(take.keepalives) + take.extra_consenters
    return {
        "take": take.name,
        "meetingId": meeting_id,
        "export": {
            "keys": sorted(export),
            "format": export.get("format"),
            "schemaVersion": export.get("schemaVersion"),
            "transcriptRetained": meeting.get("transcriptRetained"),
        },
        "transcript": {
            "segments": len(transcript),
            "kinds": sorted({str(t.get("kind")) for t in transcript if isinstance(t, dict)}),
            "chatLines": sum(
                1 for t in transcript if isinstance(t, dict) and t.get("kind") == "chat"
            ),
        },
        "consent": {
            "status": (export.get("consent") or {}).get("status") or consent.get("status"),
            "expectedRepliers": expected,
            "events": _count(consent.get("events")),
            "verdicts": verdicts,
            "evidence": evidence,
        },
        "recordings": {
            "audio": bool(recordings.get("audioUrl")),
            "video": bool(recordings.get("videoUrl")),
        },
        "whiteboards": [
            {
                "title": w.get("title"),
                "template": w.get("template"),
                "version": w.get("version"),
                "panels": _count(w.get("panels")),
            }
            for w in export.get("whiteboards") or []
        ],
        "counts": {
            # decisions and risks are parts of exports from stacks that list
            # them; an export without the part counts as null, not as none found.
            key: _count(export.get(key)) if key in export else None
            for key in (
                "decisions",
                "risks",
                "actionItems",
                "links",
                "keyframes",
                "guidance",
                "checklist",
            )
        },
        "participants": _count(export.get("participants")),
        "summary": {
            "profile": meeting.get("summaryProfile"),
            "sections": [s.get("key") for s in (export.get("summary") or {}).get("sections", [])],
        },
    }


# --- talking to the guests and the stack ----------------------------------------


class Guests(Protocol):
    """What the runner needs from the guest tool (``GuestTool``; fakes in the tests)."""

    def start(self, state: Path, take: Take, speaker: Speaker) -> str: ...

    def command(self, state: Path, line: str) -> None: ...

    def leave(self, state: Path) -> None: ...

    def log(self, state: Path) -> list[str]: ...


class GuestTool:
    """``meeting_guest.py``'s functions, with each guest's state kept in a file."""

    def __init__(self, sleep: Callable[[float], None] = time.sleep):
        self.sleep = sleep

    @staticmethod
    def _session(region: str):
        import boto3  # pylint: disable=import-outside-toplevel

        return boto3.session.Session(region_name=region)

    def start(self, state: Path, take: Take, speaker: Speaker) -> str:
        """Start the guest and wait until it is in the call: ``in_call`` or why not.

        Meet often turns a guest away; one that gives up after its own retries
        is started again as a new task, up to ``GUEST_TASKS`` in all.
        """
        session = self._session(take.region)
        audio = speaker.track.read_bytes()
        outcome = "not started"
        for task in range(GUEST_TASKS):
            if task:
                self.sleep(30)
            try:
                guest = mg.start_guest(
                    session,
                    take.stack,
                    take.meet_url,
                    speaker.name,
                    audio,
                    take.max_minutes,
                    start_audio="on-command",
                )
            except Exception as err:  # pylint: disable=broad-except
                outcome = f"start failed: {type(err).__name__}"
                continue
            mg.save_state(state, guest)
            outcome = mg.wait_until_joined(session, guest, timeout_s=900)
            if outcome == "in_call":
                return outcome
            mg.stop_guest(session, guest, leave_first=False)
            state.unlink(missing_ok=True)
        return outcome

    def command(self, state: Path, line: str) -> None:
        guest = mg.load_state(state)
        mg.save_state(state, mg.send_command(self._session(guest.region), guest, line))

    def leave(self, state: Path) -> None:
        if state.exists():
            guest = mg.load_state(state)
            mg.stop_guest(self._session(guest.region), guest)
            state.unlink(missing_ok=True)

    def log(self, state: Path) -> list[str]:
        guest = mg.load_state(state)
        return mg.guest_log(self._session(guest.region), guest)


def labels_match(labels: Optional[dict], wanted: dict[str, str]) -> bool:
    labels = labels or {}
    return all(labels.get(k) == v for k, v in wanted.items())


class TakeFailed(RuntimeError):
    """A take cannot go on; the message is the reason in its FAILED line."""


def _read_json_url(url: str) -> Any:
    """The JSON at a presigned https link (the large meeting export)."""
    import urllib.request  # pylint: disable=import-outside-toplevel

    # https only, checked by the caller (fetch_export).
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310  # nosec B310
        return json.load(response)


class TakeRunner:
    """Runs one take at a time; every wait and call can be replaced in tests."""

    def __init__(
        self,
        mcp: Any,
        guests: Guests,
        status: StatusFile,
        work_dir: Path,
        hold_file: Path,
        policy: ConsentPolicy = ConsentPolicy(),
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        read_url: Optional[Callable[[str], Any]] = None,
    ):
        self.mcp = mcp
        self.read_url = read_url or _read_json_url
        self.guests = guests
        self.status = status
        self.work_dir = work_dir
        self.hold_file = hold_file
        self.policy = policy
        self.now = now
        self.sleep = sleep

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = self.mcp.call(tool, arguments)
        return answer if isinstance(answer, dict) else {}

    # 1. the Virtual Participant
    def find_meeting(self, take: Take) -> Optional[dict]:
        answer = self.call(
            "list_meetings", {"labels": take.labels, "status": "IN_PROGRESS", "limit": 20}
        )
        for meeting in answer.get("meetings") or []:
            if labels_match(meeting.get("labels"), take.labels) and meeting.get(
                "virtualParticipantId"
            ):
                return meeting
        return None

    def refused_vps(self, armed_at: str, reported: set[str]) -> list[dict]:
        """VPs created since arming that FAILED, not yet reported."""
        found = []
        for vp in (
            self.call("list_virtual_participants", {"limit": 10}).get("virtualParticipants") or []
        ):
            vp_id = vp.get("virtualParticipantId")
            if (
                vp.get("status") == "FAILED"
                and (vp.get("createdAt") or "") > armed_at
                and vp_id not in reported
            ):
                reported.add(vp_id)
                found.append(vp)
        return found

    def wait_for_vp(self, take: Take) -> tuple[str, str]:
        self.status.write(f"ARMED {take.name}")
        armed_at = datetime.fromtimestamp(self.now(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        reported: set[str] = set()
        deadline = self.now() + take.arm_timeout_min * 60
        while True:
            meeting = self.find_meeting(take)
            if meeting:
                break
            for vp in self.refused_vps(armed_at, reported):
                self.status.write(
                    f"FAILED {take.name} VP {vp.get('virtualParticipantId')} did not join "
                    "(Meet refuses many joins); start another Virtual Participant"
                )
                self.status.write(f"ARMED {take.name}")
            if self.now() > deadline:
                raise TakeFailed(f"no Virtual Participant within {take.arm_timeout_min:g} min")
            self.sleep(12)
        vp, meeting_id = meeting["virtualParticipantId"], meeting["meetingId"]
        self.status.write(line_vp_seen(take.name, vp, meeting_id))
        deadline = self.now() + 600
        while True:
            state = self.call("get_virtual_participant_status", {"virtualParticipantId": vp}).get(
                "status"
            )
            if state in VP_JOINED:
                break
            if state in VP_OVER or self.now() > deadline:
                if state not in VP_OVER:
                    # Still trying to join: ended, so it is not left for someone to end.
                    self._end_vp_quietly(vp)
                raise TakeFailed(f"VP status {state} before joining")
            self.sleep(10)
        self.status.write(f"VP joined {take.name} ({state})")
        return vp, meeting_id

    # 2. the guests
    def start_guests(self, take: Take, states: dict[str, Path]) -> None:
        def start(speaker: Speaker) -> tuple[str, str, float]:
            return speaker.slug, self.guests.start(states[speaker.slug], take, speaker), self.now()

        with cf.ThreadPoolExecutor(len(take.speakers)) as pool:
            results = list(pool.map(start, take.speakers))
        missing = [(slug, outcome) for slug, outcome, _ in results if outcome != "in_call"]
        if missing:
            raise TakeFailed(f"guests not all in the call: {missing}")
        self.status.write(line_guests_in(take.name, [t for _, _, t in results]))

    # 3. consent
    def reply_all(
        self, take: Take, states: dict[str, Path], greeters: dict[str, str], again: bool
    ) -> None:
        for speaker in take.speakers:
            text = consent_reply(take, speaker.slug, greeters, again)
            self.guests.command(states[speaker.slug], f"chat {text}")
        for keepalive in take.keepalives:
            self.guests.command(keepalive, f"chat {take.consent_text}")

    def wait_for_consent(self, take: Take, meeting_id: str, states: dict[str, Path]) -> None:
        self.sleep(self.policy.settle_s)
        greeters = dict(take.advance_consent)
        self.reply_all(take, states, greeters, again=False)
        if greeters:
            self.status.write(
                f"advance consent {take.name}: {', '.join(greeters)} greeted instead of replying"
            )
        started, resent = self.now(), False
        while True:
            consent = self.call("get_meeting_consent", {"meetingId": meeting_id})
            decision = consent_decision(
                self.now() - started,
                consent.get("status"),
                resent=resent,
                greeters=bool(greeters),
                policy=self.policy,
            )
            if decision == "granted":
                advance = [
                    str(e.get("participantName"))
                    for e in consent.get("events") or []
                    if e.get("source") == "pre_meeting"
                ]
                self.status.write(
                    line_consent_granted(take.name, str(consent.get("updatedAt")), advance)
                )
                return
            if decision == "timeout":
                raise TakeFailed(
                    f"consent still {consent.get('status')} after {self.policy.timeout_s:g} s"
                )
            if decision == "resend":
                self.status.write(
                    f"consent {take.name}: still {consent.get('status')} after "
                    f"{self.policy.resend_s:g} s; everyone present writes again"
                )
                self.reply_all(take, states, greeters, again=True)
                resent = True
            elif decision == "fallback":
                self.status.write(
                    f"advance consent {take.name}: not applied after {self.policy.fallback_s:g} s; "
                    "falling back to typed consent"
                )
                for slug in greeters:
                    self.guests.command(states[slug], f"chat {take.consent_text}")
                greeters = {}
            self.sleep(self.policy.poll_s)

    # 4. capture
    def check_playback(self, take: Take, states: dict[str, Path]) -> None:
        deadline = self.now() + 45
        pending = {s.slug for s in take.speakers}
        while pending and self.now() < deadline:
            for slug in sorted(pending):
                reports = mg.playback_reports(self.guests.log(states[slug]))
                if (
                    reports
                    and reports[-1].get("seconds", 0) > 0
                    and reports[-1].get("ctxState") == "running"
                ):
                    pending.discard(slug)
            if pending:
                self.sleep(5)
        if pending:
            raise TakeFailed(f"playback not scheduled by {sorted(pending)}")
        self.status.write(f"playback {take.name}: every guest scheduled its track")

    def capture(self, take: Take, states: dict[str, Path]) -> None:
        start_ms = int((self.now() + 20) * 1000)
        for speaker in take.speakers:
            self.guests.command(states[speaker.slug], f"playat {start_ms}")
        length = max(track_seconds(s.track) for s in take.speakers)
        self.status.write(line_capture_start(take.name, start_ms, length))
        if take.playback_check:
            self.check_playback(take, states)
        for step in take.steps:
            self.sleep(max(0.0, start_ms / 1000 + step.at - self.now()))
            try:
                self.guests.command(states[step.guest], step.line)
                self.status.write(line_step(take.name, step))
            except Exception as err:  # pylint: disable=broad-except
                self.status.write(
                    line_step(take.name, step, f"{type(err).__name__}: {str(err)[:120]}")
                )
        self.sleep(max(0.0, start_ms / 1000 + length - self.now()))
        self.status.write(f"track end {take.name}")

    # 5. after the meeting
    def wait_for_summary(self, take: Take, meeting_id: str) -> None:
        deadline = self.now() + 600
        while self.now() < deadline:
            meetings = (
                self.call("list_meetings", {"labels": take.labels, "limit": 20}).get("meetings")
                or []
            )
            if any(m.get("meetingId") == meeting_id and m.get("summaryReady") for m in meetings):
                self.status.write(f"summary written {take.name}")
                return
            self.sleep(15)
        raise TakeFailed(f"no summary 10 min after the VP ended (meeting {meeting_id})")

    def write_report(self, take: Take, meeting_id: str) -> Path:
        export = self.call("get_meeting_export", {"meetingId": meeting_id})
        if export.get("exportUrl"):
            # A large export comes as a link to the file rather than inline.
            export = self.fetch_export(str(export["exportUrl"]))
        report = build_report(
            take,
            meeting_id,
            export,
            self.call("get_meeting_consent", {"meetingId": meeting_id}),
            self.call(
                "get_meeting_record",
                {"meetingId": meeting_id, "include": ["recordings", "consent"]},
            ),
        )
        path = self.work_dir / f"report-{take.name}-{int(self.now())}.json"
        path.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
        self.status.write(f"report {take.name} {path}")
        return path

    def fetch_export(self, url: str) -> dict:
        """The export file a large get_meeting_export answer links to."""
        if not url.startswith("https://"):
            raise TakeFailed("the meeting export link is not an https link")
        try:
            answer = self.read_url(url)
        except Exception as err:  # pylint: disable=broad-except
            raise TakeFailed(f"the meeting export could not be read from its link: {err}") from err
        if not isinstance(answer, dict):
            raise TakeFailed("the meeting export link did not hold an export")
        return answer

    def run(self, take: Take) -> str:
        """``done``, ``held`` or ``failed``; the status file says why."""
        if self.hold_file.exists():
            reason = self.hold_file.read_text(encoding="utf-8").strip() or "on hold"
            self.status.write(f"HOLD {take.name}: not armed ({reason})")
            return "held"
        problems = check_files(take)
        if problems:
            self.status.write(f"FAILED {take.name} {'; '.join(problems)}")
            return "failed"
        guests_dir = self.work_dir / "guests"
        guests_dir.mkdir(parents=True, exist_ok=True)
        tag = f"{take.name}-{int(self.now())}"
        states = {s.slug: guests_dir / f"{tag}-{s.slug}.json" for s in take.speakers}
        vp = ""
        vp_ended = False
        try:
            vp, meeting_id = self.wait_for_vp(take)
            self.start_guests(take, states)
            self.wait_for_consent(take, meeting_id, states)
            self.capture(take, states)
            self.sleep(take.tail_s)
            self.call("end_virtual_participant", {"virtualParticipantId": vp})
            vp_ended = True
            self.status.write(f"VP ended {take.name}")
            self.leave_all(states)
            self.wait_for_summary(take, meeting_id)
            self.write_report(take, meeting_id)
            if take.delete_meeting:
                self.call("delete_meeting", {"meetingId": meeting_id, "confirm": True})
                self.status.write(f"deleted {take.name} {meeting_id}")
        except (TakeFailed, McpError) as err:
            self.status.write(f"FAILED {take.name} {err}")
            return "failed"
        except Exception as err:  # pylint: disable=broad-except
            self.status.write(f"FAILED {take.name} {type(err).__name__}: {str(err)[:200]}")
            return "failed"
        finally:
            self.leave_all(states)
            if vp and not vp_ended:
                self._end_vp_quietly(vp)
        self.status.write(f"DONE {take.name} {meeting_id}")
        return "done"

    def leave_all(self, states: dict[str, Path]) -> None:
        present = [p for p in states.values() if p.exists()]
        if present:
            with cf.ThreadPoolExecutor(len(present)) as pool:
                list(pool.map(self._leave_quietly, present))

    def _end_vp_quietly(self, vp: str) -> None:
        """A take that failed after the VP joined ends it, so it does not stay in the meeting."""
        try:
            self.call("end_virtual_participant", {"virtualParticipantId": vp})
        except Exception as err:  # pylint: disable=broad-except
            print(f"could not end the Virtual Participant {vp}: {err}", file=sys.stderr)

    def _leave_quietly(self, state: Path) -> None:
        try:
            self.guests.leave(state)
        except Exception as err:  # pylint: disable=broad-except
            print(f"could not stop the guest in {state}: {err}", file=sys.stderr)


def run_chain(runner: TakeRunner, takes: list[Take]) -> int:
    """Each take arms only once the one before it is DONE."""
    for take in takes:
        if runner.run(take) != "done":
            return 1
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("storyboard", type=Path)
    parser.add_argument("--key-file", type=Path, help="JSON with the MCP endpoint and keyValue")
    parser.add_argument(
        "--take", action="append", default=[], help="run only this take (repeatable)"
    )
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--status-file", type=Path, help="default: <work-dir>/status.txt")
    parser.add_argument("--hold-file", type=Path, help="default: <work-dir>/HOLD")
    parser.add_argument(
        "--check", action="store_true", help="validate the storyboard and its files, then stop"
    )
    args = parser.parse_args(argv)

    try:
        takes = load_storyboard(args.storyboard)
    except StoryboardError as err:
        print(f"{args.storyboard}: {err}", file=sys.stderr)
        return 2
    unknown = set(args.take) - {t.name for t in takes}
    if unknown:
        print(f"no take named {sorted(unknown)}", file=sys.stderr)
        return 2
    if args.take:
        takes = [t for t in takes if t.name in args.take]
    if args.check:
        problems = list(dict.fromkeys(p for t in takes for p in check_files(t)))
        for take in takes:
            print(f"{take.name}: {len(take.speakers)} speakers, {len(take.steps)} steps")
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    if not args.key_file:
        parser.error("--key-file is required to run takes")
    runner = TakeRunner(
        McpClient.from_key_file(args.key_file),
        GuestTool(),
        StatusFile(args.status_file or args.work_dir / "status.txt"),
        args.work_dir,
        args.hold_file or args.work_dir / "HOLD",
    )
    return run_chain(runner, takes)


if __name__ == "__main__":
    sys.exit(main())
