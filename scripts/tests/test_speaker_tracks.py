# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for scripts/synthetic_meetings/speaker_tracks.py (Polly is faked)."""

from __future__ import annotations

import array
import io
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "synthetic_meetings"))

import speaker_tracks as st  # noqa: E402

FIXTURE = ROOT / "scripts" / "meeting_guest" / "fixtures" / "conversation.txt"
SCRIPT = """
# a comment
voice Dana Ruiz = Joanna
voice Sam Okafor = Matthew
Dana Ruiz | Hello. | 0
Sam Okafor | Hi Dana. | 1.5
Dana Ruiz | Shall we start?
"""


class FakePolly:
    """One second of a constant sample per call, so each turn is easy to find."""

    def __init__(self):
        self.calls = []

    def synthesize_speech(self, **kwargs):
        self.calls.append(kwargs)
        value = len(self.calls)
        return {"AudioStream": io.BytesIO(array.array("h", [value] * st.RATE).tobytes())}


def test_parse_reads_voices_turns_and_pauses():
    voices, turns = st.parse_script(SCRIPT)
    assert voices == {"Dana Ruiz": "Joanna", "Sam Okafor": "Matthew"}
    assert [(t.speaker, t.text, t.pause) for t in turns] == [
        ("Dana Ruiz", "Hello.", 0.0),
        ("Sam Okafor", "Hi Dana.", 1.5),
        ("Dana Ruiz", "Shall we start?", st.kit.DEFAULT_TURN_PAUSE),
    ]


@pytest.mark.parametrize(
    "text, message",
    [
        ("voice A = Joanna\nA only one field", "expected 'speaker | line | pause'"),
        ("voice A = Joanna\nA | hi | soon", "pause must be a number"),
        ("voice A = Joanna\nA | hi | -1", "must not be negative"),
        ("voice A = Joanna\n# nothing", "no turns"),
        ("A | hi", "no voice line for ['A']"),
    ],
)
def test_parse_names_the_line_at_fault(text, message):
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        st.parse_script(text, "convo.txt")


def test_the_shipped_fixture_parses():
    voices, turns = st.parse_script(FIXTURE.read_text(encoding="utf-8"))
    assert set(voices) == {"Dana Ruiz", "Sam Okafor", "Lee Park"}
    assert len(turns) >= 10


def test_shifts_need_a_known_speaker_and_a_number():
    assert st.parse_shifts(["Sam Okafor=-0.5"], ["Dana Ruiz", "Sam Okafor"]) == {"Sam Okafor": -0.5}
    with pytest.raises(ValueError):
        st.parse_shifts(["Lee Park=1"], ["Dana Ruiz"])
    with pytest.raises(ValueError):
        st.parse_shifts(["Dana Ruiz=soon"], ["Dana Ruiz"])
    with pytest.raises(ValueError):
        st.parse_shifts(["Dana Ruiz"], ["Dana Ruiz"])


def test_layout_places_turns_after_the_lead_in_with_their_pauses():
    _, turns = st.parse_script(SCRIPT)
    placed = st.layout(turns, [1.0, 2.0, 1.0], lead_in=5.0)
    assert [(p.start, p.speaker) for p in placed] == [
        (5.0, "Dana Ruiz"),
        (7.5, "Sam Okafor"),
        (7.5 + 2.0 + st.kit.DEFAULT_TURN_PAUSE, "Dana Ruiz"),
    ]


def test_min_pause_raises_short_pauses_only():
    _, turns = st.parse_script(SCRIPT)
    placed = st.layout(turns, [1.0, 1.0, 1.0], min_pause=1.0)
    assert [p.start for p in placed] == [0.0, 2.5, 4.5]


def test_repeat_adds_the_gap_and_never_pauses_before_the_first_turn():
    _, turns = st.parse_script(SCRIPT)
    placed = st.layout(turns, [1.0, 1.0, 1.0], repeat=2, gap=10.0)
    assert len(placed) == 6
    first_end = placed[2].start + 1.0
    assert placed[3].start == pytest.approx(first_end + 10.0 + 0.0)


def test_shift_moves_one_speaker_and_refuses_to_cut_speech():
    _, turns = st.parse_script(SCRIPT)
    placed = st.layout(turns, [1.0, 1.0, 1.0], lead_in=2.0, shifts={"Sam Okafor": -0.5})
    assert placed[1].start == pytest.approx(2.0 + 1.0 + 1.5 - 0.5)
    assert placed[0].start == 2.0
    with pytest.raises(ValueError, match="raise --lead-in"):
        st.layout(turns, [1.0, 1.0, 1.0], lead_in=0.0, shifts={"Dana Ruiz": -1.0})


def _samples(data: bytes) -> array.array:
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, st.RATE)
        samples = array.array("h")
        samples.frombytes(w.readframes(w.getnframes()))
    return samples


def test_build_writes_one_track_per_speaker_on_one_clock(tmp_path):
    polly = FakePolly()
    written = st.build(polly, SCRIPT, tmp_path / "out", cache_dir=None, lead_in=1.0)
    assert [c["VoiceId"] for c in polly.calls] == ["Joanna", "Matthew", "Joanna"]
    assert {p.name for p in written.values()} == {"dana-ruiz.wav", "sam-okafor.wav"}
    dana = _samples(written["Dana Ruiz"].read_bytes())
    sam = _samples(written["Sam Okafor"].read_bytes())
    assert len(dana) == len(sam)
    # Dana's first turn (sample value 1) at 1 s; Sam's turn (value 2) at 1 + 1 + 1.5 s.
    assert dana[st.RATE * 1 + 10] == 1 and sam[st.RATE * 1 + 10] == 0
    assert sam[int(st.RATE * 3.5) + 10] == 2 and dana[int(st.RATE * 3.5) + 10] == 0
    assert (tmp_path / "out" / "timeline.txt").read_text(encoding="utf-8").count("\n") == 3


def test_slug_is_ascii_and_lower_case():
    assert st.slug("Renée Doña") == "renee-dona"
    assert st.slug("Sam Okafor") == "sam-okafor"
    assert st.slug("!!!") == "speaker"
