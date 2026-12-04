# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Amazon Transcribe's custom vocabulary rules, as LMA applies them before an update."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vocabulary_file as vf  # noqa: E402


@pytest.mark.parametrize(
    "phrase",
    [
        "Kubernetes",
        "Amazon-Bedrock",
        "A.W.S.",
        "A.P.I.'s",
        "E.C.-two",
        "O'Reilly",
        "Zürich",
        "Ångström",
        "東京",
        "नमस्ते",
        "a" * vf.MAX_PHRASE_CHARS,
    ],
)
def test_phrases_in_the_table_format_are_accepted(phrase: str) -> None:
    assert vf.phrase_problem(phrase) is None


@pytest.mark.parametrize(
    "phrase, problem",
    [
        ("", "empty"),
        ("Amazon Bedrock", "spaces"),
        ("Amazon\tBedrock", "spaces"),
        ("EC2", "digits"),
        ("-Bedrock", "empty word"),
        ("Bedrock-", "empty word"),
        ("Amazon--Bedrock", "empty word"),
        ("Node.js", "periods"),
        ("AWS.", "periods"),
        ("C++", "'+'"),
        ("R&D", "'&'"),
        ("a" * (vf.MAX_PHRASE_CHARS + 1), "longer"),
        ("'", "needs a letter"),
    ],
)
def test_phrases_transcribe_refuses_are_refused_with_a_reason(phrase: str, problem: str) -> None:
    found = vf.phrase_problem(phrase)
    assert found is not None and problem in found


@pytest.mark.parametrize(
    "display", ["Kubernetes", "EC2", "Node.js", "C++", "R&D", "Amazon Bedrock"]
)
def test_display_forms_may_hold_any_printable_text(display: str) -> None:
    assert vf.display_problem(display) is None


@pytest.mark.parametrize(
    "display",
    ["tab\there", "line\nbreak", " leading", "trailing ", "x" * (vf.MAX_DISPLAY_CHARS + 1)],
)
def test_display_forms_that_would_break_the_table_are_refused(display: str) -> None:
    assert vf.display_problem(display) is not None


@pytest.mark.parametrize(
    "a, b",
    [
        ("A.W.S.", "aws"),
        ("Amazon-Bedrock", "amazon bedrock"),
        ("SageMaker", "sagemaker"),
        ("O'Reilly", "oreilly"),
        ("  Node.js  ", "nodejs"),
        ("Zürich", "ZÜRICH"),
    ],
)
def test_normalize_treats_spellings_of_one_term_alike(a: str, b: str) -> None:
    assert vf.normalize(a) == vf.normalize(b)


def test_normalize_keeps_different_terms_apart() -> None:
    assert vf.normalize("Sage Maker") != vf.normalize("SageMaker")
    assert vf.normalize("Bedrock") != vf.normalize("Bedrocks")


@pytest.mark.parametrize(
    "term, letters, phrase",
    [
        ("Kubernetes", False, "Kubernetes"),
        ("Amazon Bedrock", False, "Amazon-Bedrock"),
        ("AWS", True, "A.W.S."),
        ("EC2", False, "EC-two"),
        ("Office 365", False, "Office-three-six-five"),
        ("C++", False, None),
        ("", False, None),
    ],
)
def test_a_phrase_is_derived_from_a_written_term(term: str, letters: bool, phrase) -> None:
    assert vf.derive_phrase(term, letters) == phrase


def test_display_as_is_set_only_when_the_phrase_does_not_write_the_term() -> None:
    assert vf.display_for("Amazon Bedrock", "Amazon-Bedrock") == ""
    assert vf.display_for("Kubernetes", "Kubernetes") == ""
    assert vf.display_for("AWS", "A.W.S.") == "AWS"
    assert vf.display_for("EC2", "E.C.-two") == "EC2"


TABLE = "Phrase\tIPA\tSoundsLike\tDisplayAs\nLos-Angeles\t\t\tLos Angeles\nA.W.S.\t\t\tAWS\nkubectl\t\tkube-control\t\n"


def test_a_table_file_is_read_by_its_header_in_any_column_order() -> None:
    entries = vf.parse(TABLE)
    assert [e.phrase for e in entries] == ["Los-Angeles", "A.W.S.", "kubectl"]
    assert entries[0].display_as == "Los Angeles"
    assert entries[2].sounds_like == "kube-control"
    assert entries[2].ipa == ""


def test_a_list_file_is_read_one_phrase_per_line() -> None:
    entries = vf.parse("Los-Angeles\n\nA.W.S.\r\n")
    assert [e.phrase for e in entries] == ["Los-Angeles", "A.W.S."]
    assert all(e.display_as == "" for e in entries)


def test_a_byte_order_mark_and_blank_rows_are_ignored() -> None:
    assert [e.phrase for e in vf.parse("﻿Phrase\tDisplayAs\n\n\tOrphan\nX-Ray\tX-Ray\n")] == [
        "X-Ray"
    ]


def test_writing_keeps_every_column_an_existing_row_uses() -> None:
    entries = vf.parse(TABLE) + [vf.Entry(phrase="Amazon-Bedrock")]
    text = vf.serialize(entries)
    lines = text.split("\n")
    assert lines[0] == "Phrase\tSoundsLike\tDisplayAs"
    assert "kubectl\tkube-control\t" in lines
    assert lines[-2] == "Amazon-Bedrock\t\t"
    assert text.endswith("\n") and "\r" not in text
    assert [e.phrase for e in vf.parse(text)] == [e.phrase for e in entries]


def test_a_vocabulary_over_fifty_kilobytes_is_refused() -> None:
    small = vf.serialize([vf.Entry(phrase="Kubernetes")])
    assert vf.size_problem(small) is None
    big = vf.serialize([vf.Entry(phrase="a" * 200) for _ in range(300)])
    assert "over Amazon Transcribe's limit" in (vf.size_problem(big) or "")


def test_known_terms_hold_each_phrase_as_spoken_and_each_display_form() -> None:
    known = vf.known_terms(vf.parse(TABLE))
    assert {"los angeles", "aws", "kubectl"} <= known
