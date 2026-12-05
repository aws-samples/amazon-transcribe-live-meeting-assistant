# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The web addresses in a meeting chat message, found by rule rather than by a model.

A meeting summary lists the links shared in the chat. Those addresses come from
here, out of the stored messages, and never from the model that writes the
summary: a model asked to copy a link can change it, and a chat message can ask
it to. ``extract_links`` finds them, and ``strip_links`` takes every address out
of a model's text so that the only links a summary carries are the ones listed
from this module.

The rules for ``extract_links``, which the UI's twin
(``lma-ai-stack/source/ui/src/components/common/chat-links.js``) applies too,
and which ``test-fixtures/chat-links.json`` at the repository root holds both
to:

* A candidate starts with ``http://``, ``https://`` or ``www.`` (any case), not
  directly after an ASCII letter or digit or one of ``@ . / : -``, and runs to
  the next whitespace, ``<``, ``>`` or ``"``.
* Trailing punctuation is trimmed (``. , ; : ! ? ' " * _ ~``, the curly quotes
  ``‘ ’ “ ”`` that chat and mail clients put in place of straight ones, the
  backtick and the ellipsis), and so is a trailing ``)``, ``]`` or ``}`` that
  has no opening partner in the address, repeatedly, so
  ``(see https://example.com/a_(b)).`` gives ``https://example.com/a_(b)``.
* A ``www.`` address is given ``https://``, and the scheme is written in lower
  case; the rest is kept as typed.
* Only an ``http`` or ``https`` address with a host is kept, and one longer than
  2,048 characters is dropped.
* A backtick left inside the address is written ``%60``, so an address can sit
  in a Markdown code span.
* Each address is listed once, where it first appears.

Pure Python with no dependencies, like the rest of this layer.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional

#: Longest address kept, in characters, after the changes above.
MAX_LINK_CHARS = 2048

# A candidate address. The lookbehind keeps "user@www.example.com" and the
# middle of another word from starting one.
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9@./:\-])(?:https?://|www\.)[^\s<>\"]+", re.IGNORECASE)

_TRAILING_PUNCTUATION = set(".,;:!?'\"*_~…‘’“”`")
_CLOSERS = {")": "(", "]": "[", "}": "{"}

# An http or https address with a host: optional user part, then at least one
# host character, an optional port, and then the end or a path, query or fragment.
_VALID = re.compile(r"^https?://(?:[^/?#@\s]*@)?[^/?#@:\s]+(?::\d*)?(?:[/?#]|$)", re.IGNORECASE)


def _trim(candidate: str) -> str:
    url = candidate
    while url:
        last = url[-1]
        if last in _TRAILING_PUNCTUATION:
            url = url[:-1]
            continue
        opener = _CLOSERS.get(last)
        if opener is not None and url.count(last) > url.count(opener):
            url = url[:-1]
            continue
        break
    return url


def _normalised(candidate: str) -> str:
    url = _trim(candidate)
    if url[:4].lower() == "www.":
        url = "https://" + url
    scheme, sep, rest = url.partition("://")
    url = scheme.lower() + sep + rest
    return url.replace("`", "%60")


def extract_links(text: object) -> List[str]:
    """Every web address in ``text``, in order of first appearance, each once."""
    if not isinstance(text, str) or not text:
        return []
    found: List[str] = []
    seen = set()
    for match in _CANDIDATE.finditer(text):
        url = _normalised(match.group(0))
        if not _VALID.match(url) or len(url) > MAX_LINK_CHARS or url in seen:
            continue
        seen.add(url)
        found.append(url)
    return found


def extract_links_from(texts: Iterable[object]) -> List[str]:
    """``extract_links`` over several texts, each address once across all of them."""
    found: List[str] = []
    seen = set()
    for text in texts:
        for url in extract_links(text):
            if url not in seen:
                seen.add(url)
                found.append(url)
    return found


# ── taking addresses out of a model's text ─────────────────────────────────
#
# Broader than extract_links on purpose: what is removed here is anything a
# Markdown renderer could turn into a link or a picture, or that a reader could
# copy into a browser, whatever its scheme.

_MARKDOWN_TARGET = r"\((?:[^()\n]|\([^()\n]*\))*\)"
_MARKDOWN_IMAGE = re.compile(r"!\[([^\]\n]*)\]" + _MARKDOWN_TARGET)
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]*)\]" + _MARKDOWN_TARGET)
_REFERENCE_LINK = re.compile(r"\[([^\]\n]*)\]\[[^\]\n]*\]")
# An address in one of the schemes written without "//", only when what follows
# the colon has that scheme's shape, so a bold label such as "**Data:** Q3" or
# "**File:** budget.xlsx" is left alone: a data: address has an optional MIME
# type and then "," or ";", a mailto: address an "@", a file: address a path,
# and a script address does not start with the "*" or "_" of Markdown emphasis.
_INLINE_ADDRESS = (
    r"(?:data:(?:[\w.+\-]+/[\w.+\-]+)?[;,]"
    r"|mailto:[^\s<>\"@]*@"
    r"|file:(?:[/\\]|[A-Za-z]:[/\\])"
    r"|(?:javascript|vbscript):(?=[^\s<>\"*_]))"
)
# Only a definition whose target is an address: "[00:30]: Introduction" in a
# section's text is a time, not a link definition.
_REFERENCE_DEFINITION = re.compile(
    r"^[ \t]{0,3}\[[^\]\n]+\]:[ \t]*<?"
    r"(?:[A-Za-z][A-Za-z0-9+.\-]*://|www\.|" + _INLINE_ADDRESS + r")\S*.*$",
    re.MULTILINE | re.IGNORECASE,
)
_HTML_TAG = re.compile(r"</?[A-Za-z!][^<>]*>")
_ANY_SCHEME_ADDRESS = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s<>\"]*")
# A host and a path with no scheme, such as "docs.example.com/path" or
# "example.com/path". A technology name followed by a slash ("Node.js/TypeScript",
# "ASP.NET/C#") has the same shape, so the last label of the host must be in
# lower case and either follow at least two dots or be a common top-level domain.
_COMMON_TLDS = (
    "com|org|net|edu|gov|mil|int|io|co|ai|app|dev|info|biz|me|ly|gl|tv|us|uk|ca|de|fr"
    "|jp|au|eu|in|ch|nl|se|es|it|cloud|xyz|site|tech|page|link"
)
_SCHEMELESS_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9@./\-])(?:www\.[^\s<>\"]+|"
    r"(?:(?:[A-Za-z0-9\-]+\.){2,}(?-i:[a-z]{2,})"
    r"|[A-Za-z0-9\-]+\.(?-i:(?:" + _COMMON_TLDS + r")))/[^\s<>\"]*)",
    re.IGNORECASE,
)
_INLINE_SCHEMES = re.compile(r"\b" + _INLINE_ADDRESS + r"[^\s<>\"]*", re.IGNORECASE)

#: What a removed address is replaced with.
LINK_REMOVED = "(link)"


def _removed(match: "re.Match[str]") -> str:
    # The punctuation after an address, and a closing bracket it does not
    # open, belong to the sentence around it, so they stay.
    address = match.group(0)
    return LINK_REMOVED + address[len(_trim(address)) :]


def strip_links(text: object) -> str:
    """``text`` with every link, picture and web address taken out.

    A Markdown link or picture keeps its text; an address written out, whatever
    its scheme, becomes ``(link)``; an HTML tag and a reference-style link
    definition are removed.
    """
    if not isinstance(text, str):
        return ""
    out = _MARKDOWN_IMAGE.sub(lambda m: m.group(1), text)
    out = _MARKDOWN_LINK.sub(lambda m: m.group(1), out)
    out = _REFERENCE_LINK.sub(lambda m: m.group(1), out)
    out = _REFERENCE_DEFINITION.sub("", out)
    out = _HTML_TAG.sub("", out)
    out = _ANY_SCHEME_ADDRESS.sub(_removed, out)
    out = _SCHEMELESS_ADDRESS.sub(_removed, out)
    out = _INLINE_SCHEMES.sub(_removed, out)
    return out


# ── the links kept when the transcript is deleted ──────────────────────────
#
# A transcript deletion with the raw_content scope (lma_config.transcript_deletion)
# keeps the links shared in the meeting chat as data on the meeting record,
# taken from the chat lines just before they are deleted, so the meeting export
# and get_meeting_record still list them.

#: The meeting record's attribute that holds them: a list of
#: ``{"Url", "StartTime", "SharedBy"}``, each address once, in time order.
KEPT_LINKS_FIELD = "ChatLinks"
#: The most characters the kept list holds, so it always fits on the meeting
#: record: each entry counts its address, its sender and KEPT_LINK_OVERHEAD for
#: its field names and time. Links after the limit are not kept.
MAX_KEPT_LINK_CHARS = 64_000
#: What each kept entry adds to its address and sender, as stored.
KEPT_LINK_OVERHEAD = 48
#: The most characters of a sender's name a kept link holds.
MAX_SHARED_BY_CHARS = 200


def kept_link_size(url: str, shared_by: Optional[str]) -> int:
    """The characters one kept link counts against MAX_KEPT_LINK_CHARS."""
    return len(url) + len(shared_by or "") + KEPT_LINK_OVERHEAD


def _number(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def kept_links(
    rows: Iterable[Mapping[str, Any]], existing: Iterable[Mapping[str, Any]] = ()
) -> List[Dict[str, Any]]:
    """The links of the meeting chat as the meeting record keeps them.

    ``rows`` are the chat lines, each with ``Transcript``, ``StartTime`` and
    ``Speaker`` (the sender as shown), in time order; ``existing`` is a list
    kept before, whose links come first and are not repeated. Each address is
    kept once, where it was first shared, until MAX_KEPT_LINK_CHARS (each entry
    counted by kept_link_size), with at most MAX_SHARED_BY_CHARS of its sender.
    """
    found: List[Dict[str, Any]] = []
    seen = set()
    used = 0

    def add(url: str, start: float, shared_by: Optional[str]) -> bool:
        nonlocal used
        if url in seen:
            return True
        shared_by = shared_by[:MAX_SHARED_BY_CHARS] if shared_by else shared_by
        size = kept_link_size(url, shared_by)
        if used + size > MAX_KEPT_LINK_CHARS:
            return False
        seen.add(url)
        used += size
        found.append({"Url": url, "StartTime": start, "SharedBy": shared_by})
        return True

    for entry in links_kept(existing):
        if not add(entry["url"], entry["startTime"], entry["sharedBy"]):
            return found
    for row in rows:
        speaker = row.get("Speaker")
        shared_by = str(speaker) if isinstance(speaker, str) and speaker.strip() else None
        for url in extract_links(row.get("Transcript")):
            if not add(url, _number(row.get("StartTime")), shared_by):
                return found
    return found


def links_kept(value: object) -> List[Dict[str, Any]]:
    """The kept links (``KEPT_LINKS_FIELD``) as readers give them: url, startTime, sharedBy.

    An entry that is not a link this module would have kept is skipped.
    """
    if not isinstance(value, (list, tuple)):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for entry in value:
        if not isinstance(entry, Mapping):
            continue
        url = entry.get("Url")
        if not isinstance(url, str) or url in seen or extract_links(url) != [url]:
            continue
        seen.add(url)
        shared_by = entry.get("SharedBy")
        out.append(
            {
                "url": url,
                "startTime": _number(entry.get("StartTime")),
                "sharedBy": shared_by if isinstance(shared_by, str) and shared_by else None,
            }
        )
    return out


__all__ = [
    "KEPT_LINKS_FIELD",
    "LINK_REMOVED",
    "MAX_KEPT_LINK_CHARS",
    "MAX_LINK_CHARS",
    "extract_links",
    "extract_links_from",
    "kept_links",
    "links_kept",
    "strip_links",
]
