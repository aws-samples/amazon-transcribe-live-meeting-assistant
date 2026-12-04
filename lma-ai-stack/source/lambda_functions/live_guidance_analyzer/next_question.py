#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The next best question check, with no AWS in it.

``next_best_question`` is a live guidance check that a playbook names (it is not
one of the default checks). At most one card a run: the single question that
would most help the people running the meeting if they asked it now, who it is
for, why now, what asking it may cost, a confidence, and one or two other ways
to put it. See docs/live-guidance.md#the-next-best-question.

What the model is asked for is in DEFINITION, which pure.checks_block gives the
run with the other checks. What is decided here, whatever the model says:

* a card needs a question, and a stock question ("any questions?", "what do
  you think?") is dropped;
* the person it is for is kept only when the meeting names them: a speaker, or
  someone the transcript, the summary so far or the meeting context mentions;
  otherwise the card is addressed to nobody in particular;
* a run publishes at most one, and a question asked in the same run as one of
  its other cards is not published twice;
* a question is never put again once it was asked, superseded or dismissed:
  by its dedup key or by its wording, as fact checks are (checks.similar);
* a newer card withdraws the one before it, and a card whose question the
  meeting has since answered is withdrawn, so the page shows the question to ask
  now and no other.

pure.py imports this module; it imports nothing of the analyzer's.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

#: The guidance type, as a playbook names it and a card carries it.
TYPE = "next_best_question"

MAX_QUESTION_CHARS = 200
MAX_ADDRESSEE_CHARS = 40
MAX_WHY_CHARS = 150
MAX_COST_CHARS = 110
MAX_ALTERNATIVE_CHARS = 200
MAX_ALTERNATIVES = 2
#: Fewer content words than this, and a question says nothing about this meeting.
MIN_CONTENT_WORDS = 3
#: Two questions whose content words overlap this much ask the same thing.
SIMILAR_OVERLAP = 0.6

#: What a run is told the check looks for (pure.CHECK_DEFINITIONS). Its confidence
#: scale is its own rather than the gaps' (pure.CHECKS_GUIDE), and it takes the most
#: useful question from ask_question, because an earlier wording without either was
#: measured (Claude Haiku 5.5, the kit's solution_review, three replays): the model
#: gave the question 0.6, held below the 0.7 threshold, as a topic that "may yet be
#: raised", and reported the budget question as an ask_question with nobody to ask,
#: so one replay in three got a card.
DEFINITION = (
    "the single question that would most help the people running the meeting if they asked "
    "it now: the one whose answer a decision, an owner, a date, a budget, a requirement or a "
    "risk the meeting needs is waiting on, and that nobody has asked. At most one "
    "next_best_question a run, whatever is said below about reporting each instance. Put the "
    "question, worded to be asked aloud now, in question (required); in askWho the person it is for, as "
    "the transcript or the meeting context names them, chosen because they can answer it "
    "(they hold the decision, the budget or the knowledge), and empty when nobody named can; "
    "in whyNow why this is the moment, in one sentence; in cost what asking may cost or risk "
    "(reopening a settled point, putting someone on the spot, signalling doubt), in one "
    "sentence; and in alternatives one or two other ways to put it. Never a stock question "
    "that fits any meeting ('any questions?', 'what do you think?', 'what are the next "
    "steps?'); never one aimed at someone who said they cannot decide or do not know it; never "
    "one the transcript or the summary so far already answers; never one listed in "
    "<guidance_shown> as asked or dismissed, or one like it. When the most useful question "
    "is also an open question ask_question would report, report it as next_best_question, "
    "with the person to ask, and not as an ask_question too; other open questions stay "
    "ask_question. When an earlier next_best_question shown in <guidance_shown> has since "
    "been answered, list its subject in answeredQuestions. "
    "Unlike a gap, this is a judgement about what to ask now, not a wait for the meeting to "
    "say it: look for one on every run, and give your confidence in it being the right "
    "question now. 0.9 when the transcript shows the meeting needs the answer and has not got "
    "it: a point was raised and the conversation moved on without anyone asking, or the "
    "question went to someone who said they cannot answer it; 0.8 when the answer would "
    "plainly settle or move forward an open item, a decision or a commitment; 0.6 or less "
    "when it is merely useful, or someone is in the middle of answering it."
)

#: The fields a guidance item of this type adds to the run's answer.
ITEM_FIELDS: Dict[str, Any] = {
    "askWho": {"type": "string"},
    "whyNow": {"type": "string"},
    "cost": {"type": "string"},
    "alternatives": {"type": "array", "items": {"type": "string"}},
}
#: The answer's list of earlier questions the meeting has since answered, by subject.
ANSWERED_FIELD = "answeredQuestions"
ANSWERED_SCHEMA: Dict[str, Any] = {"type": "array", "items": {"type": "string"}}

_WORD = re.compile(r"[a-z0-9]+")
_STOP_WORDS = frozenset(
    "a an and are as at be by can could did do does for from has have how i if in is it its "
    "of on or our should so that the their them there this to us was we were what when where "
    "which who why will with would you your".split()
)
#: Questions that fit any meeting, as a question starts (lower case, words only).
_STOCK = re.compile(
    r"^(?:so |and |ok |okay |great |)"
    r"(?:"
    r"(?:are there|is there|do you have|does anyone have|does anybody have|any)\s+"
    r"(?:any\s+)?(?:other\s+|more\s+|further\s+|final\s+|last\s+)?"
    r"(?:questions?|concerns?|thoughts?|comments?|feedback|objections?|ideas?)\b"
    r"|(?:is there\s+)?anything else\b"
    r"|what (?:do|does) (?:you|everyone|everybody|anyone|the team|people) think\b"
    r"|what are (?:your|everyone s|people s) thoughts\b"
    r"|(?:how|what) (?:does|do) (?:that|this) sound\b"
    r"|does (?:that|this|everything) make sense\b"
    r"|(?:are we|is everyone|is everybody) (?:all )?(?:aligned|agreed|ok|okay|happy|good)\b"
    r"|what (?:are|should be) (?:the|our) next steps\b"
    r"|where do we go from here\b"
    r"|how (?:do|should) we proceed\b"
    r")"
)


def words(text: Any) -> frozenset:
    """The content words of ``text``, lower case."""
    return frozenset(w for w in _WORD.findall(str(text or "").lower()) if w not in _STOP_WORDS)


def similar(first: Any, second: Any) -> bool:
    """Whether two questions ask the same thing: their content words overlap by SIMILAR_OVERLAP."""
    a, b = words(first), words(second)
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= SIMILAR_OVERLAP


def is_stock(question: Any) -> bool:
    """Whether a question fits any meeting: a stock phrase, or too few content words to be specific."""
    text = " ".join(_WORD.findall(str(question or "").lower()))
    return bool(_STOCK.match(text)) or len(words(question)) < MIN_CONTENT_WORDS


def _cut(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"(?:https?|ftp|javascript|data|mailto):\S*", re.IGNORECASE)
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]<>#|~!])")


def inert(text: Any) -> str:
    """Model text as inert Markdown, as fact checks treat theirs (checks.plain): a link
    reduced to its words, an address removed, and Markdown's own characters escaped, so
    the card's only formatting is its own labels."""
    text = _MD_LINK.sub(r"\1", " ".join(str(text or "").split()))
    text = _URL.sub("", text)
    return _MD_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def _cut_escaped(text: str, limit: int) -> str:
    """Escaped text cut to ``limit``, never between a backslash and what it escapes."""
    if len(text) <= limit:
        return text
    text = text[: limit - 1].rstrip()
    if (len(text) - len(text.rstrip("\\"))) % 2:
        text = text[:-1]
    return text.rstrip() + "…"


def question_of(entry: Mapping[str, Any]) -> str:
    """The question a card asks: its ``question``, else its title or body when that is
    itself one question (a model sometimes puts the question there)."""
    for field in ("question", "title", "body"):
        text = " ".join(str(entry.get(field) or "").split())
        if field == "question" and text:
            return text
        if text.endswith("?") and text.count("?") == 1:
            return text
    return ""


def addressee(raw: Any, speakers: Iterable[str], mentions: str) -> str:
    """The person a question is for, when the meeting names them; else empty.

    Kept when a word of it (three letters or more) is a word of a speaker's
    name, or when every content word of it is in ``mentions`` (the transcript
    the run was shown, the summary so far and the meeting context), so "Dana",
    "Dana Whitfield" and "the CFO" (when the context names the CFO) are kept
    and a name the model made up is not.
    """
    name = _cut(raw, MAX_ADDRESSEE_CHARS)
    wanted = words(name)
    if not wanted:
        return ""
    for speaker in speakers:
        if any(len(w) >= 3 and w in words(speaker) for w in wanted):
            return name
    mentioned = words(mentions)
    return name if wanted <= mentioned else ""


def alternatives(raw: Any, question: str) -> List[str]:
    """Up to MAX_ALTERNATIVES other wordings, each different from the question and each other."""
    kept: List[str] = []
    for value in raw if isinstance(raw, list) else []:
        text = _cut(value, MAX_ALTERNATIVE_CHARS)
        if (
            not text
            or text.lower() == question.lower()
            or any(t.lower() == text.lower() for t in kept)
        ):
            continue
        kept.append(text)
        if len(kept) >= MAX_ALTERNATIVES:
            break
    return kept


def body(  # pylint: disable=too-many-arguments
    question: str,
    ask_who: str,
    why_now: str,
    cost: str,
    confidence: float,
    others: Sequence[str],
    limit: int,
) -> str:
    """The card's body as Markdown: the question and whom to ask, why now, the cost and the
    confidence, then each other wording that still fits within ``limit``. Every part the
    model wrote is made inert first.

    The parts before the other wordings are held to lengths that fit a 600-character
    body together (MAX_QUESTION_CHARS and the rest), so it is an other wording that a
    long card leaves out, whole, rather than a part cut in the middle.
    """
    # Cut after escaping, so each part's limit holds for what is published.
    question = _cut_escaped(inert(question), MAX_QUESTION_CHARS)
    ask_who = _cut_escaped(inert(ask_who), MAX_ADDRESSEE_CHARS)
    why_now = _cut_escaped(inert(why_now), MAX_WHY_CHARS)
    cost = _cut_escaped(inert(cost), MAX_COST_CHARS)
    others = [_cut_escaped(inert(other), MAX_ALTERNATIVE_CHARS) for other in others]
    lines = [f"**Ask {ask_who}:** {question}" if ask_who else f"**Ask:** {question}"]
    if why_now:
        lines.append(f"**Why now:** {why_now}")
    if cost:
        lines.append(f"**Cost of asking:** {cost}")
    lines.append(f"**Confidence:** {confidence:.2f}")
    text = "\n\n".join(lines)
    kept: List[str] = []
    for other in others:
        candidate = text + "\n\n**Or:** " + " · ".join(f"“{t}”" for t in [*kept, other])
        if len(candidate) > limit:
            break
        kept.append(other)
    if kept:
        text += "\n\n**Or:** " + " · ".join(f"“{t}”" for t in kept)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def one_a_run(candidates: Sequence[Any]) -> List[Any]:
    """The run's candidates with at most one next best question, the most confident.

    An ask_question of the same run that asks what it asks is left out too, so the
    meeting is not given the same question on two cards.
    """
    questions = [c for c in candidates if c.type == TYPE]
    if not questions:
        return list(candidates)
    best = max(questions, key=lambda c: c.confidence)
    return [
        c
        for c in candidates
        if c is best
        or (
            c.type != TYPE
            and not (c.type == "ask_question" and similar(c.question or c.body, best.question))
        )
    ]


def asked_before(candidate: Any, published: Mapping[str, Mapping[str, Any]]) -> bool:
    """Whether a next best question was put before: by its key, or by its wording.

    The live card of the same key may be reworded (an update in place), unless the
    question is the same, which would only churn the card. A card that was
    withdrawn (superseded or answered) or dismissed is never put again, nor is a
    question like any other asked before, or like a dismissed ask_question.
    """
    entry = published.get(candidate.dedup_key)
    if entry is not None:
        if entry.get("withdrawn") or entry.get("dismissed"):
            return True
        if similar(entry.get("question"), candidate.question):
            return True
    for key, other in published.items():
        if key == candidate.dedup_key:
            continue
        if other.get("type") == TYPE or (
            other.get("type") == "ask_question" and other.get("dismissed")
        ):
            if similar(other.get("question") or other.get("title"), candidate.question):
                return True
    return False


def superseded(published: Mapping[str, Mapping[str, Any]], keep: str) -> List[str]:
    """The live next best question cards other than ``keep``, which a newer one replaces."""
    return [
        key
        for key, entry in published.items()
        if key != keep and entry.get("type") == TYPE and not entry.get("withdrawn")
    ]


def answered(published: Mapping[str, Mapping[str, Any]], subjects: Any, slug) -> List[str]:
    """The live next best question cards whose subject the run says is now answered."""
    named = (
        {slug(s) for s in subjects if isinstance(s, str) and slug(s)}
        if isinstance(subjects, list)
        else set()
    )
    return [
        key
        for key, entry in published.items()
        if entry.get("type") == TYPE
        and not entry.get("withdrawn")
        and entry.get("subject") in named
    ]


def mark_dismissed(published: Dict[str, Dict[str, Any]], dismissed_ids: Iterable[str]) -> int:
    """Mark the published cards someone dismissed (by NotificationId); how many changed."""
    ids = set(dismissed_ids)
    changed = 0
    for entry in published.values():
        if entry.get("notificationId") in ids and not entry.get("dismissed"):
            entry["dismissed"] = True
            changed += 1
    return changed


def shown_line(entry: Mapping[str, Any]) -> Optional[str]:
    """How an earlier card of this type is named to a run in <guidance_shown>, or None."""
    if entry.get("type") != TYPE:
        return None
    if entry.get("dismissed"):
        state = "dismissed by a user: suggest nothing like it"
    elif entry.get("withdrawn"):
        state = "asked earlier: do not suggest it again"
    else:
        state = "shown now"
    return (
        f"- subject={entry.get('subject')} type={TYPE} ({state}): "
        f"{_cut(entry.get('question') or entry.get('title'), MAX_QUESTION_CHARS)}"
    )
