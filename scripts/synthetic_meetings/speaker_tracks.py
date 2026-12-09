#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""One mono WAV per speaker from a conversation script, for scripted meeting guests.

Each speaker's WAV holds only that speaker's lines, with silence wherever anyone
else speaks, all on one shared timeline, so guests that start their tracks at
the same moment (``meeting_guest.py playat``, as ``run_takes.py`` does) sound
like one conversation. Speech is Amazon Polly neural voices (16 kHz 16-bit
mono), cached under ``~/.cache/lma-synthetic-meetings/`` by ``delivery.synthesize``.

Script file, one line per spoken turn, fields separated by ``|``::

    # comments and blank lines are ignored
    voice Dana Ruiz = Joanna
    voice Sam Okafor = Matthew
    Dana Ruiz  | Good morning, thanks for joining. | 0
    Sam Okafor | Morning. Shall we start with the pilot scope? | 1.2

A turn is ``speaker | line | pause``; the pause (seconds of silence before the
turn, default 0.7) is optional. Every speaker needs a ``voice NAME = PollyVoice``
line. See ``scripts/meeting_guest/fixtures/conversation.txt``.

    AWS_PROFILE=default python3 scripts/synthetic_meetings/speaker_tracks.py convo.txt \\
        --out-dir scratch/tracks [--lead-in 5] [--repeat 2] [--gap 20] \\
        [--min-pause 1.5] [--shift "Sam Okafor=-0.5"] [--region us-east-1]

--lead-in    seconds of silence before the first turn, in every track
--repeat     play the conversation N times, --gap seconds apart, so the audio
             outlasts the capture window
--min-pause  raise every pause between turns to at least this many seconds, so
             two voices never overlap even if one guest's audio starts a little late
--shift      move one speaker's whole track by SECONDS (negative = earlier); a
             shift that would move speech before the start is refused

Writes ``<out-dir>/<speaker-slug>.wav`` and ``timeline.txt``.
"""

from __future__ import annotations

import argparse
import array
import io
import re
import sys
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import delivery  # noqa: E402  pylint: disable=wrong-import-position
import kit  # noqa: E402  pylint: disable=wrong-import-position

RATE = kit.SAMPLE_RATE
WIDTH = kit.SAMPLE_WIDTH
TAIL_S = 3.0
DEFAULT_CACHE = Path.home() / ".cache" / "lma-synthetic-meetings"
VOICE_LINE = re.compile(r"voice\s+(.+?)\s*=\s*(\S+)")


@dataclass(frozen=True)
class Turn:
    speaker: str
    text: str
    pause: float


@dataclass(frozen=True)
class Placed:
    start: float
    speaker: str
    index: int


def parse_script(text: str, where: str = "script") -> tuple[dict[str, str], list[Turn]]:
    """The voices and turns of a script; ValueError names the line at fault."""
    voices: dict[str, str] = {}
    turns: list[Turn] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = VOICE_LINE.fullmatch(line)
        if match:
            voices[match.group(1).strip()] = match.group(2)
            continue
        fields = [f.strip() for f in line.split("|")]
        if len(fields) not in (2, 3) or not fields[0] or not fields[1]:
            raise ValueError(f"{where}:{number}: expected 'speaker | line | pause'")
        pause = kit.DEFAULT_TURN_PAUSE
        if len(fields) == 3 and fields[2]:
            try:
                pause = float(fields[2])
            except ValueError:
                raise ValueError(f"{where}:{number}: pause must be a number of seconds") from None
            if pause < 0:
                raise ValueError(f"{where}:{number}: pause must not be negative")
        turns.append(Turn(fields[0], fields[1], pause))
    if not turns:
        raise ValueError(f"{where}: no turns")
    missing = sorted({t.speaker for t in turns} - set(voices))
    if missing:
        raise ValueError(f"{where}: no voice line for {missing}")
    return voices, turns


def parse_shifts(items: Iterable[str], speakers: Sequence[str]) -> dict[str, float]:
    """``NAME=SECONDS`` items as a mapping; the name must be a speaker."""
    shifts: dict[str, float] = {}
    for item in items:
        name, sep, value = item.rpartition("=")
        name = name.strip()
        if not sep or name not in speakers:
            raise ValueError(
                f"--shift {item!r}: expected NAME=SECONDS with NAME one of {list(speakers)}"
            )
        try:
            shifts[name] = float(value)
        except ValueError:
            raise ValueError(f"--shift {item!r}: SECONDS must be a number") from None
    return shifts


def layout(
    turns: Sequence[Turn],
    durations: Sequence[float],
    *,
    lead_in: float = 0.0,
    repeat: int = 1,
    gap: float = 20.0,
    min_pause: float = 0.0,
    shifts: Mapping[str, float] | None = None,
) -> list[Placed]:
    """When each turn starts on the shared clock, in seconds.

    The first turn starts after ``lead_in``; every later one after the turn
    before it ends plus its pause (at least ``min_pause``), and each repeat of
    the conversation ``gap`` seconds after the last. A speaker's ``shifts`` then
    moves all of their turns.
    """
    shifts = shifts or {}
    placed: list[Placed] = []
    cursor = lead_in
    first = True
    for rep in range(max(1, repeat)):
        if rep:
            cursor += gap
        for index, turn in enumerate(turns):
            start = cursor + (0.0 if first else max(turn.pause, min_pause))
            first = False
            placed.append(Placed(start + shifts.get(turn.speaker, 0.0), turn.speaker, index))
            cursor = start + durations[index]
    if min(p.start for p in placed) < 0:
        raise ValueError("a --shift moves speech before the start of the track; raise --lead-in")
    return placed


def render_tracks(
    placed: Sequence[Placed], pcm: Mapping[int, bytes], speakers: Sequence[str]
) -> dict[str, bytes]:
    """A mono 16 kHz WAV per speaker holding only their turns, all the same length."""
    end = max(p.start + kit.pcm_seconds(pcm[p.index]) for p in placed) + TAIL_S
    total = int(round(end * RATE))
    tracks = {}
    for speaker in speakers:
        track = array.array("h", bytes(total * WIDTH))
        for p in placed:
            if p.speaker != speaker:
                continue
            samples = array.array("h")
            samples.frombytes(pcm[p.index])
            if sys.byteorder == "big":
                samples.byteswap()
            offset = int(round(p.start * RATE))
            track[offset : offset + len(samples)] = samples
        if sys.byteorder == "big":
            track.byteswap()
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(WIDTH)
            w.setframerate(RATE)
            w.writeframes(track.tobytes())
        tracks[speaker] = out.getvalue()
    return tracks


def slug(name: str) -> str:
    """The file name for a speaker: ``Dana Ruiz`` -> ``dana-ruiz``."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-") or "speaker"


def timeline(placed: Sequence[Placed], turns: Sequence[Turn]) -> str:
    return "".join(
        f"{p.start:8.1f}s  {p.speaker}: {turns[p.index].text[:70]}\n"
        for p in sorted(placed, key=lambda p: p.start)
    )


def build(
    polly: Any,
    script: str,
    out_dir: Path,
    *,
    cache_dir: Path | None = DEFAULT_CACHE,
    where: str = "script",
    shift_items: Iterable[str] = (),
    **layout_options: Any,
) -> dict[str, Path]:
    """Synthesize a script and write every speaker's track and the timeline."""
    voices, turns = parse_script(script, where)
    speakers = list(dict.fromkeys(t.speaker for t in turns))
    shifts = parse_shifts(shift_items, speakers)
    pcm = {
        i: delivery.synthesize(polly, voices[t.speaker], t.text, cache_dir)
        for i, t in enumerate(turns)
    }
    durations = [kit.pcm_seconds(pcm[i]) for i in range(len(turns))]
    placed = layout(turns, durations, shifts=shifts, **layout_options)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {}
    for speaker, data in render_tracks(placed, pcm, speakers).items():
        path = out_dir / f"{slug(speaker)}.wav"
        path.write_bytes(data)
        written[speaker] = path
    (out_dir / "timeline.txt").write_text(timeline(placed, turns), encoding="utf-8")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("script", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--lead-in", type=float, default=5.0)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--gap", type=float, default=20.0)
    parser.add_argument("--min-pause", type=float, default=0.0)
    parser.add_argument("--shift", action="append", default=[], metavar="NAME=SECONDS")
    parser.add_argument("--region")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    args = parser.parse_args(argv)

    import boto3  # pylint: disable=import-outside-toplevel

    polly = boto3.session.Session(region_name=args.region).client("polly")
    try:
        written = build(
            polly,
            args.script.read_text(encoding="utf-8"),
            args.out_dir,
            cache_dir=args.cache_dir,
            where=str(args.script),
            shift_items=args.shift,
            lead_in=args.lead_in,
            repeat=args.repeat,
            gap=args.gap,
            min_pause=args.min_pause,
        )
    except ValueError as err:
        print(err, file=sys.stderr)
        return 2
    for path in written.values():
        print(f"wrote {path}")
    print(f"timeline in {args.out_dir / 'timeline.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
