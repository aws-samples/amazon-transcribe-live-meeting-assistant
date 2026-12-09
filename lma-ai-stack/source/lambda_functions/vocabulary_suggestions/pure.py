# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The judgement behind suggesting custom vocabulary terms from a meeting's transcript.

One model pass over a finished meeting proposes terms Amazon Transcribe probably
heard wrongly -- a product, company, technology or project name, or a piece of
jargon, written in the transcript as ordinary words that sound like it ("cube
and eighties" for Kubernetes). Each proposal is a pair, *heard as* -> *term*. A
proposal is kept only if:

* what it says was heard is actually in the transcript, so a term the model
  made up has nothing to point at;
* the term differs from what was heard, and is not already in the vocabulary,
  as a phrase or as a DisplayAs;
* the pair has not been rejected by an Admin before;
* it has a phrase Amazon Transcribe accepts: the model's own, else one derived
  from the term (vocabulary_file.derive_phrase).

At most :data:`MAX_SUGGESTIONS` are kept per meeting, in the order the model
gave them, and none are asked for when the meeting said too little to judge.

No AWS here; index.py is the plumbing.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, List, Mapping, Optional, Sequence

import vocabulary_file

# Channels that carry what people said (configuration layer). The assistant's
# own answers and the typed meeting chat are left out: neither went through
# Amazon Transcribe.
from lma_channels import is_speech_channel  # pylint: disable=import-error

#: The most suggestions one meeting adds.
MAX_SUGGESTIONS = 8

#: Fewer words of final speech than this and the meeting is not read at all: too
#: little to tell a recurring mis-hearing from an ordinary word.
MIN_WORDS = 150

#: Upper bound on the transcript text handed to the model, about 15,000 tokens
#: (an hour and a quarter of conversation). A longer meeting is read from its
#: start; a term that is misheard tends to be misheard throughout.
MAX_TRANSCRIPT_CHARS = 60000

#: Bounds on what is stored from one answer.
MAX_HEARD_CHARS = 100
MAX_TERM_CHARS = 100
MAX_REASON_CHARS = 200

#: The fewest characters a "heard" text may have. One or two letters match almost
#: anything once normalized.
MIN_HEARD_CHARS = 3


@dataclass
class Suggestion:
    """One kept proposal."""

    heard: str
    term: str
    phrase: str
    display_as: str
    reason: str = ""
    extra: dict = field(default_factory=dict)


def transcript_text(segments: Iterable[Mapping[str, Any]]) -> str:
    """Final speech segments in start order, one line each, cut to MAX_TRANSCRIPT_CHARS.

    No speaker names and no times: neither helps tell a misheard term, and
    leaving the names out keeps people's names out of the prompt.
    """
    rows = []
    for segment in segments:
        if segment.get("IsPartial") or not is_speech_channel(segment.get("Channel")):
            continue
        text = str(segment.get("Transcript") or "").strip()
        if not text:
            continue
        try:
            start = float(segment.get("StartTime") or 0)
        except (TypeError, ValueError):
            start = 0.0
        rows.append((start, text))
    rows.sort(key=lambda row: row[0])
    return "\n".join(text for _start, text in rows)[:MAX_TRANSCRIPT_CHARS]


def word_count(text: str) -> int:
    return len(text.split())


def build_prompt(transcript: str, language_code: str) -> str:
    """The prompt. The transcript is the only meeting content in it."""
    return f"""You review a meeting transcript produced by automatic speech recognition, in the
language {language_code}. Find domain-specific terms that the recognizer most likely got
wrong: product, company, service, technology or project names, acronyms and technical
jargon that were written as other words that sound like them. For example "cube and
eighties" for Kubernetes, or "sage maker" for SageMaker.

Only report a term when the surrounding conversation makes it clear what was really
meant. Do not report ordinary words, spelling or grammar, filler words, or the names of
people. Report at most {MAX_SUGGESTIONS} terms, the clearest first. Reporting nothing is
a correct answer for most meetings.

Return only a JSON object, with no other text:
{{"suggestions": [
  {{"heard": "the words exactly as they appear in the transcript",
    "term": "the term as it should be written",
    "phrase": "the term as it is spoken, for a custom vocabulary",
    "reason": "a few words on why"}}
]}}

Rules for "phrase": join words with hyphens and never use spaces (Amazon-Bedrock);
write letters that are spoken one at a time each followed by a period (A.W.S.); spell
numbers out as they are spoken (E.C.-two); use only letters, apostrophes, hyphens and
those periods.

<transcript>
{transcript}
</transcript>"""


def _json_object(raw: str) -> Optional[Mapping[str, Any]]:
    """The first JSON object in a model answer, fenced or not."""
    text = str(raw or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def parse_response(raw: str) -> List[dict]:
    """The proposals of a model answer: dicts with heard, term, phrase and reason
    strings. Anything malformed is dropped rather than failing the pass."""
    value = _json_object(raw)
    items = value.get("suggestions") if value else None
    if not isinstance(items, list):
        return []
    proposals = []
    for item in items[: MAX_SUGGESTIONS * 3]:
        if not isinstance(item, dict):
            continue
        proposal = {
            key: " ".join(str(item.get(key) or "").split())
            for key in ("heard", "term", "phrase", "reason")
        }
        if proposal["heard"] and proposal["term"]:
            proposals.append(proposal)
    return proposals


def term_key(term: str) -> str:
    """The key one term's pending suggestion is stored under, whatever it was heard as."""
    return hashlib.sha256(vocabulary_file.normalize(term).encode("utf-8")).hexdigest()[:32]


def pair_key(language_code: str, heard: str, term: str) -> str:
    """The key a rejected heard -> term pair is remembered under.

    A digest, so the remembered rejection holds no meeting text.
    """
    text = "\x1f".join(
        (language_code, vocabulary_file.normalize(heard), vocabulary_file.normalize(term))
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _contains_words(haystack: str, needle: str) -> bool:
    """Whether the normalized ``needle`` occurs in ``haystack`` on word boundaries."""
    return f" {needle} " in f" {haystack} "


def _looks_spoken_as_letters(term: str) -> bool:
    return term.isalpha() and term.isupper() and 2 <= len(term) <= 6


def select(  # pylint: disable=too-many-arguments
    proposals: Sequence[Mapping[str, str]],
    transcript: str,
    language_code: str,
    known_terms: Iterable[str],
    rejected_pairs: Iterable[str],
    limit: int = MAX_SUGGESTIONS,
) -> List[Suggestion]:
    """The proposals worth showing an Admin, at most ``limit``, in the model's order."""
    spoken = vocabulary_file.normalize(transcript)
    known = set(known_terms)
    rejected = set(rejected_pairs)
    kept: List[Suggestion] = []
    seen_terms: set = set()
    for proposal in proposals:
        heard = proposal.get("heard", "")[:MAX_HEARD_CHARS]
        term = proposal.get("term", "")[:MAX_TERM_CHARS]
        heard_key = vocabulary_file.normalize(heard)
        key = vocabulary_file.normalize(term)
        if len(heard_key) < MIN_HEARD_CHARS or not key:
            continue
        if heard_key == key or key in known or key in seen_terms:
            continue
        if not _contains_words(spoken, heard_key):
            continue
        if pair_key(language_code, heard, term) in rejected:
            continue
        if vocabulary_file.display_problem(term):
            continue
        phrase = proposal.get("phrase", "")
        heard_words = heard_key.split()
        if _looks_spoken_as_letters(term) and all(len(word) == 1 for word in heard_words):
            # Heard letter by letter ("a w s"), so it is spoken that way: A.W.S.
            phrase = vocabulary_file.derive_phrase(term, True) or ""
        elif not _usable_phrase(phrase, term):
            phrase = vocabulary_file.derive_phrase(term, _looks_spoken_as_letters(term)) or ""
        if not phrase:
            continue
        seen_terms.add(key)
        kept.append(
            Suggestion(
                heard=heard,
                term=term,
                phrase=phrase,
                display_as=vocabulary_file.display_for(term, phrase),
                reason=proposal.get("reason", "")[:MAX_REASON_CHARS],
            )
        )
        if len(kept) >= limit:
            break
    return kept


_DIGIT_WORD_KEYS = {word: str(index) for index, word in enumerate(vocabulary_file.DIGIT_WORDS)}


def _same_letters(phrase: str, term: str) -> bool:
    """Whether a phrase spells the term, reading spelled-out digits back as digits.

    "E.C.-two" spells "EC2"; "Sage-Maker" spells "SageMaker"; "Kuber-netties"
    does not spell "Kubernetes".
    """
    words = vocabulary_file.normalize(phrase).split()
    read = "".join(_DIGIT_WORD_KEYS.get(word, word) for word in words)
    return read == vocabulary_file.normalize(term).replace(" ", "")


def _usable_phrase(phrase: str, term: str) -> bool:
    """Whether the model's phrase can be used for its term as it stands.

    It must pass Amazon Transcribe's rules and spell the term: a phrase that
    says something else would teach the vocabulary a different word, so one is
    derived from the term instead.
    """
    return (
        bool(phrase)
        and vocabulary_file.phrase_problem(phrase) is None
        and _same_letters(phrase, term)
    )
