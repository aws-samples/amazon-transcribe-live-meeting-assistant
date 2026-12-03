#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Phone numbers an account goes by in meetings, and the phone labels platforms show.

Someone who joins a meeting by phone is often shown by a label made from their
number rather than by a name: Zoom shows a caller from +1 202 555 0123 as
``1202****123`` (with a ``(Guest)`` suffix in its own window), the leading
country and area code and the last three digits, the rest masked. A person can
keep their numbers with their names in meetings (:mod:`lma_consent.account_names`)
so that such a label can still be matched to them for their consent given in
advance.

A number is kept as its digits with the country code, E.164 without the ``+``
(:func:`clean_number`). A display name is a *phone label* when, once spaces,
``+``, ``-``, ``(`` and ``)`` and a trailing parenthesised role such as
``(Guest)`` are removed, it holds only digits and the mask character ``*``,
with at least :data:`MIN_VISIBLE_DIGITS` digits (:func:`label_pattern`). It
matches a number of the same length whose digit is the label's at every
position the label shows a digit (:func:`label_matches`); a label with no mask
is the whole number. Which number matched is recorded by
:func:`masked_number`, never in full. Everything here is free of AWS. See
docs/meeting-consent.md#attendees-who-join-by-phone.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, List, Optional

#: The most phone numbers an account keeps.
MAX_PHONE_NUMBERS = 3
#: A number's fewest and most digits, country code included (E.164 allows 15).
MIN_DIGITS = 7
MAX_DIGITS = 15
#: The fewest digits a phone label must show to be matched to a number.
MIN_VISIBLE_DIGITS = 6
#: The digits of a number a masked form shows: its last ones.
MASKED_VISIBLE_DIGITS = 3
#: The characters a platform masks a phone label's digits with.
MASK_CHARACTERS = "*"
#: Which of a listed person's names matched, when it was one of their numbers.
SOURCE_PHONE_NUMBER = "phone_number"

_DIGITS = frozenset("0123456789")
_TYPED = re.compile(r"^[0-9\s().\-]*$")
_SEPARATORS = re.compile(r"[\s+\-()]")
# A trailing role in parentheses, such as "(Guest)" or "(Host, me)": no digit inside.
_ROLE_SUFFIX = re.compile(r"\s*\([^()0-9]{1,40}\)\s*$")


class InvalidPhoneNumber(ValueError):
    """A phone number is malformed; the message says how."""


def clean_number(value: Any) -> str:
    """A typed phone number as it is kept: its digits with the country code, no ``+``.

    The number is written with its country code, starting with ``+`` (or the
    international prefix ``00``), and may hold spaces, ``-``, ``.``, ``(`` and
    ``)``. Raises :class:`InvalidPhoneNumber` for anything else, or for fewer
    than :data:`MIN_DIGITS` or more than :data:`MAX_DIGITS` digits.
    """
    if not isinstance(value, str):
        raise InvalidPhoneNumber("A phone number must be text")
    text = unicodedata.normalize("NFKC", value).strip()
    if text.startswith("+"):
        rest = text[1:]
    elif text.startswith("00"):
        rest = text[2:]
    else:
        raise InvalidPhoneNumber(
            "Write a phone number with its country code, starting with +, "
            "for example +1 202 555 0123"
        )
    if not _TYPED.match(rest):
        raise InvalidPhoneNumber(
            "A phone number can hold only digits, spaces and the characters + - . ( )"
        )
    digits = "".join(c for c in rest if c in _DIGITS)
    if not MIN_DIGITS <= len(digits) <= MAX_DIGITS:
        raise InvalidPhoneNumber(
            f"A phone number has {MIN_DIGITS} to {MAX_DIGITS} digits, country code included"
        )
    if digits[0] == "0":
        raise InvalidPhoneNumber("A country code does not start with 0")
    return digits


def clean_numbers(values: Any) -> List[str]:
    """Typed phone numbers as they are kept: each cleaned, a repeat kept once.

    Raises :class:`InvalidPhoneNumber` for a malformed one, or for more than
    :data:`MAX_PHONE_NUMBERS` different numbers.
    """
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise InvalidPhoneNumber("Phone numbers must be a list")
    kept: List[str] = []
    for value in values:
        if isinstance(value, str) and not value.strip():
            continue
        digits = clean_number(value)
        if digits not in kept:
            kept.append(digits)
    if len(kept) > MAX_PHONE_NUMBERS:
        raise InvalidPhoneNumber(f"At most {MAX_PHONE_NUMBERS} phone numbers")
    return kept


def label_pattern(display_name: Any) -> Optional[str]:
    """The digits and masks of a phone label, or None when the name is not one.

    Spaces, ``+``, ``-``, ``(`` and ``)`` are removed, after a trailing
    parenthesised role (``(Guest)``); what is left must be digits and
    :data:`MASK_CHARACTERS` only, with at least :data:`MIN_VISIBLE_DIGITS` digits.
    """
    if not isinstance(display_name, str):
        return None
    text = unicodedata.normalize("NFC", display_name).strip()
    for _ in range(2):
        text = _ROLE_SUFFIX.sub("", text)
    compact = _SEPARATORS.sub("", text)
    if not compact or len(compact) > MAX_DIGITS:
        return None
    if any(c not in _DIGITS and c not in MASK_CHARACTERS for c in compact):
        return None
    if sum(1 for c in compact if c in _DIGITS) < MIN_VISIBLE_DIGITS:
        return None
    return "".join("*" if c in MASK_CHARACTERS else c for c in compact)


def label_matches(pattern: Optional[str], digits: Any) -> bool:
    """Whether a phone label (a :func:`label_pattern` answer) is this kept number.

    The lengths are equal and every digit the label shows is the number's at
    that position.
    """
    if not pattern or not isinstance(digits, str) or len(pattern) != len(digits):
        return False
    return all(p == "*" or p == d for p, d in zip(pattern, digits))


def masked_number(digits: Any) -> str:
    """A kept number as records and logs may show it: masked but for its last digits."""
    text = "".join(c for c in str(digits or "") if c in _DIGITS)
    if len(text) <= MASKED_VISIBLE_DIGITS:
        return "*" * len(text)
    return "*" * (len(text) - MASKED_VISIBLE_DIGITS) + text[-MASKED_VISIBLE_DIGITS:]
