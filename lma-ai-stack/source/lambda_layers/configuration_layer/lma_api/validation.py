# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A field's arguments checked and coerced against the schema, as AppSync did.

AppSync validated every request's arguments against ``schema.graphql`` before
the resolver ran. ``specs/api_validation_spec.json`` carries each root field's
arguments and every enum and input type, and this module applies GraphQL's
input coercion rules to the JSON arguments of a REST request:

* an argument or input field the schema does not declare is refused;
* a non-null one that is absent or null is refused;
* a value for a list type that is not a list becomes a one-item list (GraphQL's
  list coercion); each item is checked against the item type;
* an input object must be an object, and is checked field by field, with
  declared defaults filled in for absent fields;
* ``ID`` accepts a string or an integer (sent on as a string) of at most
  ``MAX_ID_BYTES`` (``MAX_KEY_BYTES`` for a key field, ``PK``, ``SK``,
  ``ListPK`` or ``ListSK``); ``Int`` an
  integer in the 32-bit range; ``Float`` a number; ``Boolean`` a boolean;
  ``String`` a string; the AWS date, time, e-mail, URL, phone and IP scalars a
  string in their format (``FORMATS``: ``AWSDateTime`` and ``AWSTime`` with
  their ISO 8601 forms and the time zone offset AppSync requires of a date-time,
  ``AWSDate`` a real calendar date, ``AWSEmail`` one ``@``, ``AWSURL`` a
  scheme, ``AWSPhone`` digits and the separators a phone number is written
  with, ``AWSIPAddress`` an IPv4 or IPv6 address or network), as AppSync refused
  any other before the resolver ran; ``AWSTimestamp`` an integer; ``AWSJSON`` a
  JSON text or an already-parsed value; an enum one of its values. The format
  checks are as loose as AppSync's documented rules where those are loose, so
  that nothing AppSync accepted is refused here. The one deliberate exception
  is the bound on an ``ID``'s length (see ``MAX_ID_BYTES``).

A violation raises ``ApiError`` with ``errorType: "ValidationError"`` (400). The
validated, coerced arguments are returned, and are what the resolver receives.

Unlike the group floor this module fails open on its own faults: an argument
the spec cannot describe (which the drift test in lma-ai-stack/test rules out)
is passed through rather than refusing the API.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from . import errors, specs

LOGGER = logging.getLogger(__name__)

INT_MIN, INT_MAX = -(2**31), 2**31 - 1

_OFFSET = r"(?:Z|[+-]\d{2}:\d{2}(?::\d{2})?)"
_TIME = r"\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?"
_DATE_RE = re.compile(rf"^(\d{{4}})-(\d{{2}})-(\d{{2}}){_OFFSET}?$")
_TIME_RE = re.compile(rf"^({_TIME}){_OFFSET}?$")
_DATETIME_RE = re.compile(rf"^(\d{{4}})-(\d{{2}})-(\d{{2}})T({_TIME}){_OFFSET}$")


def _real_date(year: str, month: str, day: str) -> bool:
    import datetime  # noqa: PLC0415

    try:
        datetime.date(int(year), int(month), int(day))
        return True
    except ValueError:
        return False


def _real_time(text: str) -> bool:
    parts = text.split(":")
    hours, minutes = int(parts[0]), int(parts[1])
    seconds = float(parts[2]) if len(parts) > 2 else 0.0
    return hours < 24 and minutes < 60 and seconds < 61


def _is_date(value: str) -> bool:
    match = _DATE_RE.match(value)
    return bool(match) and _real_date(*match.groups())


def _is_time(value: str) -> bool:
    match = _TIME_RE.match(value)
    return bool(match) and _real_time(match.group(1))


def _is_datetime(value: str) -> bool:
    match = _DATETIME_RE.match(value)
    return bool(match) and _real_date(*match.groups()[:3]) and _real_time(match.group(4))


def _is_ip(value: str) -> bool:
    import ipaddress  # noqa: PLC0415

    try:
        ipaddress.ip_network(value, strict=False)
        return True
    except ValueError:
        return False


#: The AWS string scalars' formats, by scalar name.
FORMATS = {
    "AWSDate": _is_date,
    "AWSTime": _is_time,
    "AWSDateTime": _is_datetime,
    "AWSEmail": lambda v: re.fullmatch(r"[^@\s]+@[^@\s]+", v) is not None,
    "AWSURL": lambda v: re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:\S+", v) is not None,
    "AWSPhone": lambda v: re.fullmatch(r"[+\d\s().-]*\d[+\d\s().-]*", v) is not None,
    "AWSIPAddress": _is_ip,
}


class _Invalid(Exception):
    pass


def _error(path: str, reason: str) -> _Invalid:
    return _Invalid(f"argument '{path}' {reason}")


#: The longest ID argument (UTF-8 bytes). The tightest key a resolver builds from
#: one is the realtime subscription's back-reference sort key,
#: ``s#<field>#<subscription id>#m#<CallId>`` (lma_realtime.keys), which DynamoDB
#: holds to 1,024 bytes; 900 leaves room for the longest field name and a
#: 64-character subscription id. Meeting ids are made from meeting titles, so
#: the bound is kept well above any title a client would send.
MAX_ID_BYTES = 900
#: The longest key field (PK, SK, ListPK, ListSK), which embeds an id and a
#: prefix: DynamoDB's sort key limit.
MAX_KEY_BYTES = 1024
KEY_FIELDS = ("PK", "SK", "ListPK", "ListSK")


def _coerce_named(value: Any, name: str, path: str, spec: dict) -> Any:
    scalars = spec["scalars"]
    if name in spec["enums"]:
        if not isinstance(value, str) or value not in spec["enums"][name]:
            raise _error(path, f"must be one of {', '.join(spec['enums'][name])}")
        return value
    if name in spec["inputs"]:
        if not isinstance(value, dict):
            raise _error(path, f"must be an object of type {name}")
        return _coerce_fields(value, spec["inputs"][name], path, spec)
    kind = scalars.get(name)
    if kind == "id":
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise _error(path, "must be a string or an integer")
        value = str(value) if isinstance(value, int) else value
        limit = (
            MAX_KEY_BYTES if path.rsplit(".", 1)[-1].split("[")[0] in KEY_FIELDS else MAX_ID_BYTES
        )
        if len(value.encode("utf-8")) > limit:
            raise _error(path, f"must be at most {limit} bytes")
        return value
    if kind == "string":
        if not isinstance(value, str):
            raise _error(path, "must be a string")
        check = FORMATS.get(name)
        if check is not None and not check(value):
            raise _error(path, f"is not a valid {name}")
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            else:
                raise _error(path, "must be an integer")
        if name == "Int" and not INT_MIN <= value <= INT_MAX:
            raise _error(path, "is outside the 32-bit integer range")
        return value
    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(path, "must be a number")
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise _error(path, "must be a boolean")
        return value
    if kind == "json":
        if isinstance(value, str):
            try:
                json.loads(value)
            except ValueError as error:
                raise _error(path, "must be a JSON text") from error
        return value
    # Not a type the spec describes: fail open (see the module docstring).
    LOGGER.warning("validation: no description of type %s (%s); passed through", name, path)
    return value


def _coerce(value: Any, ref: tuple, path: str, spec: dict) -> Any:
    kind = ref[0]
    if kind == "non_null":
        if value is None:
            raise _error(path, "must not be null")
        return _coerce(value, ref[1], path, spec)
    if value is None:
        return None
    if kind == "list":
        items = value if isinstance(value, list) else [value]
        return [_coerce(item, ref[1], f"{path}[{i}]", spec) for i, item in enumerate(items)]
    return _coerce_named(value, ref[1], path, spec)


def _default(text: str) -> Any:
    """A GraphQL literal default (as printed into the spec) as a JSON value."""
    try:
        return json.loads(text)
    except ValueError:
        return text  # an enum value


def _coerce_fields(values: dict, declared: list, path: str, spec: dict) -> dict:
    by_name = {entry["name"]: entry for entry in declared}
    for name in values:
        if name not in by_name:
            where = f"{path}.{name}" if path else name
            raise _Invalid(f"argument '{where}' is not declared by the schema")
    coerced: dict = {}
    for name, entry in by_name.items():
        where = f"{path}.{name}" if path else name
        ref = specs.parse_type_ref(entry["type"])
        if name not in values:
            if "default" in entry:
                coerced[name] = _default(entry["default"])
                continue
            if ref[0] == "non_null":
                raise _Invalid(f"argument '{where}' is required")
            continue
        coerced[name] = _coerce(values[name], ref, where, spec)
    return coerced


def validate_arguments(field: str, arguments: Any) -> dict:
    """``arguments`` checked and coerced for ``field``; raises ``ApiError`` (400)."""
    spec = specs.validation_spec()
    entry = spec["fields"].get(field)
    if entry is None:
        raise errors.ApiError(f"Field '{field}' is not declared", "FieldUndefined", status=404)
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise errors.ApiError("arguments must be an object", "ValidationError", status=400)
    try:
        return _coerce_fields(arguments, entry["args"], "", spec)
    except _Invalid as error:
        raise errors.ApiError(
            f"Validation error on field '{field}': {error}", "ValidationError", status=400
        ) from None
