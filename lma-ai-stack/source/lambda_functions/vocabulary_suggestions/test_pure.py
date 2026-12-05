# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the suggester keeps of a model's proposals: normalization, deduplication and caps."""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "lambda_layers" / "configuration_layer"))

import pure  # noqa: E402
import vocabulary_file as vf  # noqa: E402

TRANSCRIPT = (
    "We moved the service onto cube and eighties last quarter.\n"
    "The sage maker endpoint is still on the old account.\n"
    "Ask the team about a w s pricing before Friday.\n"
    "We also looked at amazon bed rock for the summaries."
)


def proposal(heard, term, phrase="", reason="because"):
    return {"heard": heard, "term": term, "phrase": phrase, "reason": reason}


def select(proposals, known=(), rejected=(), limit=pure.MAX_SUGGESTIONS, language="en-US"):
    return pure.select(proposals, TRANSCRIPT, language, set(known), set(rejected), limit)


# ── the transcript ──────────────────────────────────────────────────────────


def segment(start, text, channel="AGENT", partial=False):
    return {
        "StartTime": start,
        "Transcript": text,
        "Channel": channel,
        "IsPartial": partial,
    }


def test_the_transcript_is_final_speech_in_start_order_without_names_or_times() -> None:
    text = pure.transcript_text(
        [
            segment(9, "second"),
            segment(1, "first", channel="CALLER"),
            segment(5, "still being spoken", partial=True),
            segment(6, "an assistant answer", channel="AGENT_ASSISTANT"),
            segment(7, "a chat message", channel="MEETING_CHAT"),
            segment(8, "   "),
        ]
    )
    assert text == "first\nsecond"


def test_a_long_transcript_is_cut_to_the_bound() -> None:
    text = pure.transcript_text([segment(i, "word " * 50) for i in range(1000)])
    assert len(text) == pure.MAX_TRANSCRIPT_CHARS


# ── the model's answer ──────────────────────────────────────────────────────


def test_an_answer_in_a_fence_with_prose_around_it_is_read() -> None:
    raw = 'Here you go:\n```json\n{"suggestions": [{"heard": "cube and eighties", "term": "Kubernetes"}]}\n```'
    assert pure.parse_response(raw) == [proposal("cube and eighties", "Kubernetes", reason="")]


def test_malformed_answers_and_entries_are_dropped_rather_than_failing() -> None:
    assert pure.parse_response("no json here") == []
    assert pure.parse_response('{"suggestions": "none"}') == []
    assert pure.parse_response("[1, 2]") == []
    raw = json.dumps(
        {"suggestions": [1, {"heard": "x"}, {"term": "y"}, {"heard": " a  b ", "term": "AB"}]}
    )
    assert pure.parse_response(raw) == [proposal("a b", "AB", reason="")]


def test_the_prompt_carries_the_language_the_cap_and_the_transcript() -> None:
    prompt = pure.build_prompt("the transcript text", "de-DE")
    assert "de-DE" in prompt
    assert f"at most {pure.MAX_SUGGESTIONS}" in prompt
    assert "<transcript>\nthe transcript text\n</transcript>" in prompt


# ── what is kept ────────────────────────────────────────────────────────────


def test_a_proposal_is_kept_with_its_phrase_and_display_form() -> None:
    [kept] = select([proposal("cube and eighties", "Kubernetes", "Kubernetes")])
    assert (kept.heard, kept.term, kept.phrase, kept.display_as) == (
        "cube and eighties",
        "Kubernetes",
        "Kubernetes",
        "",
    )


def test_what_was_heard_must_be_in_the_transcript() -> None:
    assert select([proposal("cooper netties", "Kubernetes")]) == []
    # Normalized: case, punctuation and spacing do not matter, word boundaries do.
    assert len(select([proposal("Sage Maker", "SageMaker")])) == 1
    assert select([proposal("age make", "SageMaker")]) == []


def test_a_term_that_only_repeats_what_was_heard_is_dropped() -> None:
    assert select([proposal("sage maker", "Sage-Maker")]) == []


def test_a_term_already_in_the_vocabulary_is_dropped_by_phrase_or_display_form() -> None:
    known = vf.known_terms(vf.parse("Phrase\tDisplayAs\nKubernetes\t\nSage-Maker\tSageMaker\n"))
    kept = select(
        [
            proposal("cube and eighties", "Kubernetes"),
            proposal("sage maker", "SageMaker"),
            proposal("amazon bed rock", "Amazon Bedrock"),
        ],
        known=known,
    )
    assert [k.term for k in kept] == ["Amazon Bedrock"]


def test_a_rejected_pair_is_not_suggested_again_but_another_hearing_of_the_term_is() -> None:
    rejected = {pure.pair_key("en-US", "cube and eighties", "Kubernetes")}
    assert select([proposal("Cube and Eighties", "kubernetes")], rejected=rejected) == []
    other = "Ask the team about cube and eighties pricing, and kubernetes too."
    kept = pure.select([proposal("about cube", "Kubernetes")], other, "en-US", set(), rejected)
    assert [k.term for k in kept] == ["Kubernetes"]


def test_a_rejection_is_remembered_per_language() -> None:
    assert pure.pair_key("en-US", "a", "b") != pure.pair_key("en-GB", "a", "b")
    assert pure.pair_key("en-US", "Cube-and eighties", "KUBERNETES") == pure.pair_key(
        "en-US", "cube and eighties", "Kubernetes"
    )


def test_the_same_term_is_kept_once_per_meeting() -> None:
    kept = select(
        [proposal("cube and eighties", "Kubernetes"), proposal("onto cube", "kubernetes")]
    )
    assert [k.heard for k in kept] == ["cube and eighties"]


def test_at_most_the_cap_is_kept_in_the_models_order() -> None:
    words = TRANSCRIPT.split()
    proposals = [proposal(" ".join(words[i : i + 2]), f"Term{chr(65 + i)}x") for i in range(12)]
    kept = select(proposals)
    assert len(kept) == pure.MAX_SUGGESTIONS
    assert [k.term for k in kept] == [p["term"] for p in proposals[: pure.MAX_SUGGESTIONS]]
    assert len(select(proposals, limit=3)) == 3


def test_a_phrase_that_breaks_transcribes_rules_is_replaced_by_one_derived_from_the_term() -> None:
    [kept] = select([proposal("amazon bed rock", "Amazon Bedrock", "Amazon Bedrock")])
    assert (kept.phrase, kept.display_as) == ("Amazon-Bedrock", "")


def test_a_phrase_that_spells_another_word_is_replaced() -> None:
    [kept] = select([proposal("cube and eighties", "Kubernetes", "Cube-and-eighties")])
    assert kept.phrase == "Kubernetes"


def test_letters_spoken_one_at_a_time_get_periods_and_a_display_form() -> None:
    [kept] = select([proposal("a w s", "AWS", "AWS")])
    assert (kept.phrase, kept.display_as) == ("A.W.S.", "AWS")
    [kept] = select([proposal("a w s", "AWS", "A.W.S.")])
    assert (kept.phrase, kept.display_as) == ("A.W.S.", "AWS")


def test_a_term_with_a_number_keeps_the_models_spelled_out_phrase() -> None:
    text = "We run it on e c two today."
    [kept] = pure.select([proposal("e c two", "EC2", "E.C.-two")], text, "en-US", set(), set())
    assert (kept.phrase, kept.display_as) == ("E.C.-two", "EC2")


def test_a_term_no_phrase_can_be_made_for_is_dropped() -> None:
    text = "We wrote it in see plus plus."
    assert pure.select([proposal("see plus plus", "C++", "C++")], text, "en-US", set(), set()) == []


def test_a_heard_text_too_short_to_point_at_anything_is_dropped() -> None:
    assert select([proposal("a", "Alpha")]) == []


def test_overlong_fields_are_cut() -> None:
    long_reason = "r" * 500
    [kept] = select([proposal("cube and eighties", "Kubernetes", reason=long_reason)])
    assert len(kept.reason) == pure.MAX_REASON_CHARS


def test_term_keys_are_shared_by_spellings_of_one_term() -> None:
    assert pure.term_key("Amazon Bedrock") == pure.term_key("amazon-bedrock")
    assert pure.term_key("Kubernetes") != pure.term_key("Kubernete")
