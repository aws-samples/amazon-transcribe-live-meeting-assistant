# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""An Amazon Transcribe custom vocabulary as a file: reading it, checking an entry, writing it.

A custom vocabulary is kept in Amazon Transcribe's table format, a tab-separated
text file whose first row names the columns:

* ``Phrase`` (required): the term as it is spoken. Words are joined by hyphens,
  never spaces (``Amazon-Bedrock``); letters spoken one at a time are each
  followed by a period (``A.W.S.``); numbers are spelled out. Only the letters of
  the vocabulary's language, apostrophes, hyphens and those periods may appear.
* ``SoundsLike`` and ``IPA`` (optional): pronunciation hints. LMA never writes
  them; it keeps whatever an existing vocabulary holds in them.
* ``DisplayAs`` (optional): how the term is written in the transcript, with any
  characters, spaces and digits included.

A vocabulary may hold at most 50 KB, and each phrase at most 256 characters.
These are the rules :func:`phrase_problem`, :func:`display_problem` and
:func:`size_problem` apply before an update is sent. Amazon Transcribe applies
its own per-language character sets, which are stricter for some languages than
the letter check here; a vocabulary it refuses goes to the FAILED state with a
FailureReason, which the Configuration page shows.

A vocabulary created from a plain list of phrases rather than a table is read
here as a table with only the Phrase column, and written back as a table.

No AWS here; index.py is the plumbing.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence

#: The columns of the table format, in the order LMA writes them.
COLUMNS = ("Phrase", "SoundsLike", "IPA", "DisplayAs")

#: Amazon Transcribe's limit on a custom vocabulary's size.
MAX_VOCABULARY_BYTES = 50 * 1024

#: Amazon Transcribe's limit on one phrase.
MAX_PHRASE_CHARS = 256

#: The longest DisplayAs LMA writes; the same as a phrase.
MAX_DISPLAY_CHARS = 256

#: A token of letters spoken one at a time: each letter followed by a period, with
#: an optional plural "'s" (``A.W.S.``, ``A.P.I.'s``).
_ACRONYM = re.compile(r"^(?:[^\W\d_]\.)+(?:'s)?$")

_APOSTROPHES = "'’"

#: English names of the digits, for spelling a number out letter by letter when
#: the model gave no phrase of its own.
DIGIT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")


@dataclass
class Entry:
    """One row of a vocabulary table."""

    phrase: str
    sounds_like: str = ""
    ipa: str = ""
    display_as: str = ""

    def cells(self) -> Dict[str, str]:
        return {
            "Phrase": self.phrase,
            "SoundsLike": self.sounds_like,
            "IPA": self.ipa,
            "DisplayAs": self.display_as,
        }


def _is_letter(char: str) -> bool:
    """A letter or a combining mark of any script (Devanagari and Thai vowel signs
    are marks, not letters)."""
    return unicodedata.category(char)[0] in ("L", "M")


def normalize(text: object) -> str:
    """The form two spellings of one term are compared in.

    Case-folded; hyphens and underscores read as spaces; periods and apostrophes
    dropped, so ``A.W.S.`` and ``AWS`` compare equal; anything else that is not a
    letter or a digit read as a space; runs of spaces collapsed.
    """
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = value.replace("-", " ").replace("_", " ")
    for char in "." + _APOSTROPHES:
        value = value.replace(char, "")
    value = "".join(char if (_is_letter(char) or char.isdigit()) else " " for char in value)
    return " ".join(value.split())


def phrase_problem(phrase: str) -> Optional[str]:
    """Why ``phrase`` cannot be a Phrase cell, or None when it can."""
    if not phrase:
        return "the phrase is empty"
    if len(phrase) > MAX_PHRASE_CHARS:
        return f"the phrase is longer than {MAX_PHRASE_CHARS} characters"
    if any(char.isspace() for char in phrase):
        return "the phrase may not contain spaces; join its words with hyphens"
    if phrase.startswith("-") or phrase.endswith("-") or "--" in phrase:
        return "the phrase has an empty word between hyphens"
    for token in phrase.split("-"):
        if _ACRONYM.match(token):
            continue
        if any(char.isdigit() for char in token):
            return "the phrase may not contain digits; spell numbers out"
        if "." in token:
            return "periods may only follow single letters spoken one at a time, as in A.W.S."
        for char in token:
            if not (_is_letter(char) or char in _APOSTROPHES):
                return f"the phrase may not contain the character {char!r}"
        if not any(_is_letter(char) for char in token):
            return "each word of the phrase needs a letter"
    return None


def display_problem(display_as: str) -> Optional[str]:
    """Why ``display_as`` cannot be a DisplayAs cell, or None when it can."""
    if len(display_as) > MAX_DISPLAY_CHARS:
        return f"the display form is longer than {MAX_DISPLAY_CHARS} characters"
    if any(unicodedata.category(char) == "Cc" for char in display_as):
        return "the display form may not contain tabs, line breaks or control characters"
    if display_as != display_as.strip():
        return "the display form may not start or end with a space"
    return None


def spoken_display(phrase: str) -> str:
    """How Amazon Transcribe writes a phrase with no DisplayAs: hyphens as spaces."""
    return phrase.replace("-", " ")


def display_for(term: str, phrase: str) -> str:
    """The DisplayAs a term needs, or "" when the phrase already writes it that way."""
    return "" if spoken_display(phrase) == term else term


def _spell_token(token: str) -> Optional[str]:
    """One whitespace-separated word of a term as a phrase token, or None."""
    parts: List[str] = []
    for run in re.findall(r"\d+|[^\W\d_]+(?:['’][^\W\d_]+)*|.", token):
        if run.isdigit():
            parts.extend(DIGIT_WORDS[int(digit)] for digit in run)
        elif all(_is_letter(char) or char in _APOSTROPHES for char in run):
            parts.append(run)
        elif run in "-_":
            continue
        else:
            return None
    return "-".join(parts) if parts else None


def derive_phrase(term: str, spoken_as_letters: bool = False) -> Optional[str]:
    """A Phrase for a written term when the model gave none that passes.

    Spaces become hyphens; a term marked as spoken letter by letter (``AWS``)
    becomes ``A.W.S.``; digits are spelled out digit by digit in English, which
    suits version-like numbers ("EC2" -> "EC-two") and is why the result is only
    a starting point the Admin can edit. None when nothing usable is left.
    """
    words = str(term or "").split()
    if not words:
        return None
    if spoken_as_letters and len(words) == 1 and words[0].isalpha():
        candidate = "".join(f"{letter}." for letter in words[0])
    else:
        tokens = [_spell_token(word) for word in words]
        if any(token is None for token in tokens):
            return None
        candidate = "-".join(token for token in tokens if token)
    return candidate if phrase_problem(candidate) is None else None


# ── the file ──────────────────────────────────────────────────────────────────


def parse(text: str) -> List[Entry]:
    """The rows of a vocabulary file.

    A first row naming a Phrase column is the header of a table; any other file
    is read as a list, one phrase per line (its first tab-separated cell). Blank
    lines are skipped; cells are trimmed.
    """
    lines = [line for line in str(text or "").lstrip("﻿").splitlines() if line.strip()]
    if not lines:
        return []
    header = [cell.strip().casefold() for cell in lines[0].split("\t")]
    canonical = {name.casefold(): name for name in COLUMNS}
    if "phrase" in header:
        names = [canonical.get(cell, "") for cell in header]
        rows = lines[1:]
    else:
        names = ["Phrase"]
        rows = lines
    entries = []
    for line in rows:
        cells = {}
        for name, value in zip(names, line.split("\t")):
            if name:
                cells[name] = value.strip()
        if not cells.get("Phrase"):
            continue
        entries.append(
            Entry(
                phrase=cells["Phrase"],
                sounds_like=cells.get("SoundsLike", ""),
                ipa=cells.get("IPA", ""),
                display_as=cells.get("DisplayAs", ""),
            )
        )
    return entries


def serialize(entries: Sequence[Entry]) -> str:
    """The entries as a table file: a header of the columns any row uses, LF line ends."""
    used = ["Phrase"] + [
        name
        for name in COLUMNS[1:]
        if any(entry.cells()[name] for entry in entries) or name == "DisplayAs"
    ]
    lines = ["\t".join(used)]
    for entry in entries:
        cells = entry.cells()
        lines.append("\t".join(cells[name] for name in used))
    return "\n".join(lines) + "\n"


def size_problem(text: str) -> Optional[str]:
    """Why a vocabulary file is too large for Amazon Transcribe, or None."""
    size = len(text.encode("utf-8"))
    if size > MAX_VOCABULARY_BYTES:
        return (
            f"the vocabulary would be {size:,} bytes, over Amazon Transcribe's limit of "
            f"{MAX_VOCABULARY_BYTES:,}"
        )
    return None


def known_terms(entries: Iterable[Entry]) -> set:
    """Every normalized spelling the vocabulary already holds: each phrase as it is
    spoken and each DisplayAs."""
    terms = set()
    for entry in entries:
        for value in (spoken_display(entry.phrase), entry.display_as):
            key = normalize(value)
            if key:
                terms.add(key)
    return terms
