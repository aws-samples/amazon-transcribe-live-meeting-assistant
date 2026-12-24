# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The one root field of a GraphQL operation, read without a GraphQL library.

The REST API serves one root field per request (``POST <api>/iam/op/<field>``
with ``{"arguments": {...}}``), and answers with the field's value reduced to
its return type's fields. A backend that keeps its ``graphql(query,
variables)`` call shape needs three things from the document to call it that
way, and this module gives them:

* the operation type and the root field's name (``RootField.operation``,
  ``RootField.name``);
* the field's arguments, with the operation's variables (and their defaults)
  put in, as GraphQL resolves them: a variable that was not given and has no
  default leaves its argument (or input object field) out, an explicit
  ``null`` passes ``None``, and an enum literal is its name;
* the selection set, so that the value answered can be reduced to the fields
  the document selected (``select``), under their aliases, as AppSync answered.

Only what an operation document can hold is read: one operation (a document
with several, or with fragment definitions, is refused, since the operation to
run would have to be chosen by name), with variable definitions, directives
(read and ignored: no backend document uses ``@include`` or ``@skip``) and
inline fragments in nested selections (their fields are merged, since no
backend document selects on an interface or union). A document selecting more
than one root field, aliasing it or spreading a fragment at the root is
refused, as ``scripts/api/graphql_documents.py`` holds every document in the
repository to that rule.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Optional

__all__ = ["DocumentError", "Field", "RootField", "parse_root_field", "select"]


class DocumentError(ValueError):
    """The document cannot be sent as one REST request."""


@dataclass(frozen=True)
class Field:
    """One selected field: its name, its alias (or None) and its sub-selection."""

    name: str
    alias: Optional[str] = None
    selections: tuple = ()

    @property
    def key(self) -> str:
        return self.alias or self.name


@dataclass(frozen=True)
class RootField:
    """The operation's one root field, with its arguments resolved."""

    operation: str
    name: str
    arguments: dict = field(default_factory=dict)
    selections: tuple = ()


# ── lexer ───────────────────────────────────────────────────────────────────

_TOKEN = re.compile(
    r"""
    (?P<ignored>[\s,\ufeff]+|\#[^\n\r]*)
  | (?P<spread>\.\.\.)
  | (?P<block>\"\"\"(?:\\\"\"\"|[^"]|"(?!""))*\"\"\")
  | (?P<string>"(?:\\.|[^"\\\n\r])*")
  | (?P<number>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)
  | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
  | (?P<punct>[!$&():=@\[\]{|}])
    """,
    re.VERBOSE,
)

_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _string_value(raw: str) -> str:
    out = []
    i = 1
    end = len(raw) - 1
    while i < end:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt == "u":
            out.append(chr(int(raw[i + 2 : i + 6], 16)))
            i += 6
        elif nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            i += 2
        else:
            raise DocumentError(f"Invalid escape \\{nxt} in a string")
    text = "".join(out)
    # A surrogate pair written as two \u escapes is one character.
    return text.encode("utf-16", "surrogatepass").decode("utf-16")


def _block_string_value(raw: str) -> str:
    """A block string's value, with common indentation removed (GraphQL spec)."""
    lines = raw[3:-3].replace('\\"""', '"""').splitlines()
    indent = None
    for line in lines[1:]:
        stripped = line.lstrip(" \t")
        if stripped:
            width = len(line) - len(stripped)
            indent = width if indent is None else min(indent, width)
    if indent:
        lines = lines[:1] + [line[indent:] for line in lines[1:]]
    while lines and not lines[0].strip(" \t"):
        lines.pop(0)
    while lines and not lines[-1].strip(" \t"):
        lines.pop()
    return "\n".join(lines)


def _tokens(text: str) -> Iterator[tuple]:
    pos = 0
    length = len(text)
    while pos < length:
        match = _TOKEN.match(text, pos)
        if match is None:
            raise DocumentError(f"Unexpected character {text[pos]!r} at offset {pos}")
        pos = match.end()
        kind = match.lastgroup
        if kind == "ignored":
            continue
        yield kind, match.group(kind)
    yield "eof", ""


# ── parser ──────────────────────────────────────────────────────────────────

_UNSET = object()


class _Parser:
    def __init__(self, text: str) -> None:
        self.tokens = list(_tokens(text))
        self.pos = 0

    def peek(self, offset: int = 0) -> tuple:
        return self.tokens[min(self.pos + offset, len(self.tokens) - 1)]

    def take(self) -> tuple:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def at(self, kind: str, value: Optional[str] = None) -> bool:
        tkind, tvalue = self.peek()
        return tkind == kind and (value is None or tvalue == value)

    def expect(self, kind: str, value: Optional[str] = None) -> str:
        tkind, tvalue = self.take()
        if tkind != kind or (value is not None and tvalue != value):
            wanted = value or kind
            raise DocumentError(f"Expected {wanted!r}, found {tvalue or tkind!r}")
        return tvalue

    def skip(self, kind: str, value: Optional[str] = None) -> bool:
        if self.at(kind, value):
            self.pos += 1
            return True
        return False

    # document := operation   (exactly one, no fragment definitions)
    def document(self) -> tuple:
        if self.at("punct", "{"):
            operation, variables = "query", []
        else:
            operation = self.expect("name")
            if operation not in ("query", "mutation", "subscription"):
                raise DocumentError(f"Expected an operation, found {operation!r}")
            if self.at("name"):
                self.take()  # the operation's name
            variables = self.variable_definitions() if self.at("punct", "(") else []
            self.directives()
        selections = self.selection_set(root=True)
        if not self.at("eof"):
            raise DocumentError(
                "The document holds more than one definition; send one operation per request"
            )
        return operation, variables, selections

    def variable_definitions(self) -> list:
        self.expect("punct", "(")
        found = []
        while not self.skip("punct", ")"):
            self.expect("punct", "$")
            name = self.expect("name")
            self.expect("punct", ":")
            self.type_reference()
            default = self.value(const=True) if self.skip("punct", "=") else _UNSET
            self.directives()
            found.append((name, default))
        return found

    def type_reference(self) -> None:
        if self.skip("punct", "["):
            self.type_reference()
            self.expect("punct", "]")
        else:
            self.expect("name")
        self.skip("punct", "!")

    def directives(self) -> None:
        while self.skip("punct", "@"):
            self.expect("name")
            if self.at("punct", "("):
                self.arguments()

    def selection_set(self, root: bool = False) -> tuple:
        """The selections; at the root, the unmerged ``(Field, arguments)`` pairs."""
        self.expect("punct", "{")
        found: list = []
        while not self.skip("punct", "}"):
            if self.skip("spread"):
                if self.at("name") and self.peek()[1] != "on":
                    raise DocumentError("Fragment spreads are not supported")
                if self.skip("name", "on"):
                    self.expect("name")
                self.directives()
                if root:
                    raise DocumentError("A fragment is spread at the root")
                found.extend((item, []) for item in self.selection_set())
                continue
            first = self.expect("name")
            alias = None
            name = first
            if self.skip("punct", ":"):
                alias, name = first, self.expect("name")
            arguments = self.arguments() if self.at("punct", "(") else []
            self.directives()
            sub = self.selection_set() if self.at("punct", "{") else ()
            found.append((Field(name, alias, sub), arguments))
        return tuple(found) if root else tuple(_merge(found))

    def arguments(self) -> list:
        self.expect("punct", "(")
        found = []
        while not self.skip("punct", ")"):
            name = self.expect("name")
            self.expect("punct", ":")
            found.append((name, self.value(const=False)))
        return found

    def value(self, const: bool) -> Any:
        kind, raw = self.take()
        if kind == "punct" and raw == "$":
            if const:
                raise DocumentError("A variable cannot appear in a default value")
            return _Variable(self.expect("name"))
        if kind == "number":
            return float(raw) if any(c in raw for c in ".eE") else int(raw)
        if kind == "string":
            return _string_value(raw)
        if kind == "block":
            return _block_string_value(raw)
        if kind == "name":
            if raw == "true":
                return True
            if raw == "false":
                return False
            if raw == "null":
                return None
            return raw  # an enum value is its name
        if kind == "punct" and raw == "[":
            items = []
            while not self.skip("punct", "]"):
                items.append(self.value(const))
            return _List(items)
        if kind == "punct" and raw == "{":
            fields = []
            while not self.skip("punct", "}"):
                name = self.expect("name")
                self.expect("punct", ":")
                fields.append((name, self.value(const)))
            return _Object(fields)
        raise DocumentError(f"Unexpected {raw or kind!r} where a value was expected")


@dataclass(frozen=True)
class _Variable:
    name: str


@dataclass(frozen=True)
class _List:
    items: list


@dataclass(frozen=True)
class _Object:
    fields: list


def _merge(found: list) -> list:
    """Fields selected twice under one key (as inline fragments can) become one,
    with their sub-selections merged; the arguments are dropped, as nested
    fields are answered by the API, not by this client."""
    merged: dict = {}
    for item, _arguments in found:
        if isinstance(item, Field) and item.key in merged:
            earlier = merged[item.key]
            merged[item.key] = Field(
                earlier.name,
                earlier.alias,
                tuple(_merge([(s, []) for s in earlier.selections + item.selections])),
            )
        else:
            merged[item.key] = item
    return list(merged.values())


def _resolve(value: Any, variables: Mapping[str, Any]) -> Any:
    """The argument value with variables put in; ``_UNSET`` for a variable not
    given (which leaves its argument or object field out)."""
    if isinstance(value, _Variable):
        return variables.get(value.name, _UNSET)
    if isinstance(value, _List):
        return [None if v is _UNSET else v for v in (_resolve(i, variables) for i in value.items)]
    if isinstance(value, _Object):
        out = {}
        for name, item in value.fields:
            resolved = _resolve(item, variables)
            if resolved is not _UNSET:
                out[name] = resolved
        return out
    return value


def parse_root_field(query: str, variables: Optional[Mapping[str, Any]] = None) -> RootField:
    """The operation's root field with its arguments resolved against
    ``variables``. Raises ``DocumentError`` for a document that is not one
    operation selecting one unaliased root field."""
    if not isinstance(query, str) or not query.strip():
        raise DocumentError("The query is empty")
    operation, definitions, roots = _Parser(query).document()
    if len(roots) != 1:
        raise DocumentError(
            f"The document selects {len(roots)} root fields; the API serves one per request"
        )
    root, raw_arguments = roots[0]
    if root.alias and root.alias != root.name:
        raise DocumentError("The root field is aliased; the API answers it under its own name")
    given = dict(variables or {})
    values = {}
    for name, default in definitions:
        if name in given:
            values[name] = given[name]
        elif default is not _UNSET:
            values[name] = _resolve(default, {})
    arguments = {}
    for name, raw in raw_arguments:
        resolved = _resolve(raw, values)
        if resolved is not _UNSET:
            arguments[name] = resolved
    return RootField(operation, root.name, arguments, root.selections)


def select(value: Any, selections: tuple) -> Any:
    """``value`` reduced to the fields ``selections`` names, under their aliases.

    The REST API answers with every field of the return type; AppSync answered
    with the selected ones. A selected field the value lacks is ``None``, as
    GraphQL answers a nullable field it has no value for. ``__typename`` is
    kept when the value carries it.
    """
    if value is None or not selections:
        return value
    if isinstance(value, list):
        return [select(item, selections) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict = {}
    for item in selections:
        if item.name == "__typename":
            if "__typename" in value:
                out[item.key] = value["__typename"]
            continue
        out[item.key] = select(value.get(item.name), item.selections)
    return out
