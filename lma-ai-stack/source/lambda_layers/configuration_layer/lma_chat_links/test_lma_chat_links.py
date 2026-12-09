# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The web addresses found in meeting chat, and their removal from a model's text."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import lma_chat_links as links  # noqa: E402

FIXTURE = HERE.parents[4] / "test-fixtures" / "chat-links.json"


def _expand(text: str) -> str:
    return re.sub(r"LONG(\d+)", lambda m: "a" * int(m.group(1)), text)


CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_the_addresses_found_match_the_shared_table(case) -> None:
    assert links.extract_links(_expand(case["input"])) == [_expand(u) for u in case["urls"]]


def test_the_length_cases_sit_either_side_of_the_limit() -> None:
    assert len(_expand("https://example.com/LONG2028")) == links.MAX_LINK_CHARS
    assert len(_expand("https://example.com/LONG2040")) > links.MAX_LINK_CHARS


def test_anything_but_text_has_no_addresses() -> None:
    assert links.extract_links(None) == []
    assert links.extract_links(42) == []


def test_addresses_across_several_messages_are_listed_once() -> None:
    assert links.extract_links_from(
        ["https://a.example/1", None, "www.b.example and https://a.example/1"]
    ) == ["https://a.example/1", "https://www.b.example"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("see [the deck](https://evil.example/x) now", "see the deck now"),
        ("![pixel](https://evil.example/p.png)", "pixel"),
        ("[a](https://x.example/a_(b)) done", "a done"),
        ("go to https://evil.example/x.", "go to (link)."),
        ("(https://evil.example/x)", "((link))"),
        ("www.evil.example/a, then", "(link), then"),
        ("docs.example.com/path here", "(link) here"),
        ("<https://evil.example/auto>", ""),
        ('<a href="https://evil.example">click</a>', "click"),
        ("[click][1]\n[1]: https://evil.example", "click\n"),
        ("[2]: <www.evil.example>", ""),
        ("[00:30]: Introductions", None),
        ("- [04:30] Budget review", None),
        ("ftp://files.example/f and javascript:alert(1)", "(link) and (link)"),
        ("- **Budget**: Alice asked about Node.js and e.g. costs", None),
        ("- **Stack**: Node.js/TypeScript, Vue.js/React and ASP.NET/C#", None),
        ("- **Data:** Q3 numbers\n- **File:** budget.xlsx", None),
        ("__Mailto:__ the team, **JavaScript:** the client", None),
        ("[Data]: file: budget.xlsx", None),
        ("example.com/a and github.com/org/repo", "(link) and (link)"),
        ("“https://evil.example/q” or `https://evil.example/c`", "“(link)” or `(link)`"),
        ("data:text/html;base64,PHA+ and data:,hi", "(link) and (link)"),
        ("mailto:bob@example.com, file:///etc/hosts", "(link), (link)"),
        ("[1]: mailto:bob@example.com", ""),
        # The boundary of the scheme-less rule: one dot needs a listed,
        # lower-case top-level domain; two or more dots need only lower case.
        ("example.ru/page and Example.COM/page", None),
        ("example.community/x", None),
        ("docs.example.ru/page", "(link)"),
        ("www.example.shop/x", "(link)"),
    ],
)
def test_links_and_pictures_are_taken_out_of_a_models_text(text, expected) -> None:
    assert links.strip_links(text) == (text if expected is None else expected)


def test_stripping_anything_but_text_gives_empty_text() -> None:
    assert links.strip_links(None) == ""


def _line(text, start, speaker="Ana (chat)"):
    return {"Transcript": text, "StartTime": start, "Speaker": speaker}


def test_the_kept_links_are_each_address_once_where_it_was_first_shared() -> None:
    kept = links.kept_links(
        [
            _line("see https://example.com/a and www.example.org", 12.5),
            _line("again https://example.com/a", 20, "Ben (chat)"),
            _line("no link here", 25),
            _line("https://example.net", "31.0", ""),
        ]
    )
    assert kept == [
        {"Url": "https://example.com/a", "StartTime": 12.5, "SharedBy": "Ana (chat)"},
        {"Url": "https://www.example.org", "StartTime": 12.5, "SharedBy": "Ana (chat)"},
        {"Url": "https://example.net", "StartTime": 31.0, "SharedBy": None},
    ]


def test_links_kept_before_come_first_and_are_not_repeated() -> None:
    before = [{"Url": "https://example.com/a", "StartTime": 3, "SharedBy": "Ana (chat)"}]
    kept = links.kept_links(
        [_line("https://example.com/a https://example.com/b", 40, "Ben (chat)")], before
    )
    assert [(k["Url"], k["StartTime"], k["SharedBy"]) for k in kept] == [
        ("https://example.com/a", 3.0, "Ana (chat)"),
        ("https://example.com/b", 40.0, "Ben (chat)"),
    ]


def test_the_kept_links_stop_at_their_limit() -> None:
    url = "https://example.com/" + "a" * 1000
    rows = [_line(f"{url}{n}", n) for n in range(100)]
    kept = links.kept_links(rows)
    assert (
        sum(links.kept_link_size(k["Url"], k["SharedBy"]) for k in kept)
        <= links.MAX_KEPT_LINK_CHARS
    )
    assert 0 < len(kept) < 100
    assert [k["StartTime"] for k in kept] == [float(n) for n in range(len(kept))]


def test_the_kept_links_limit_counts_each_entry_s_sender_and_fields() -> None:
    """Many short links from a long name stay within the limit as stored."""
    name = "N" * 500
    rows = [_line(f"https://e.co/{n}", n, name) for n in range(5000)]
    kept = links.kept_links(rows)
    assert all(len(k["SharedBy"]) == links.MAX_SHARED_BY_CHARS for k in kept)
    stored = sum(len(k["Url"]) + len(k["SharedBy"]) + links.KEPT_LINK_OVERHEAD for k in kept)
    assert stored <= links.MAX_KEPT_LINK_CHARS
    assert 0 < len(kept) < 5000


def test_the_kept_links_are_read_back_as_readers_give_them() -> None:
    stored = [
        {"Url": "https://example.com/a", "StartTime": "12.5", "SharedBy": "Ana (chat)"},
        {"Url": "https://example.com/a", "StartTime": 20},
        {"Url": "javascript:alert(1)", "StartTime": 1},
        {"Url": "not a link"},
        "https://example.com/c",
        {"Url": "https://example.com/b", "SharedBy": ""},
    ]
    assert links.links_kept(stored) == [
        {"url": "https://example.com/a", "startTime": 12.5, "sharedBy": "Ana (chat)"},
        {"url": "https://example.com/b", "startTime": 0.0, "sharedBy": None},
    ]
    assert links.links_kept(None) == []
    assert links.links_kept("https://example.com") == []
