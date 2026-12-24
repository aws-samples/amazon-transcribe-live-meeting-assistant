# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A resolver's result reduced to what the schema says the field returns.

AppSync returned only the fields a query selected, each serialized as its
type. The REST API answers one field with all of its return type's fields, so
this module applies the type instead (``specs/api_type_spec.json``):

* an object keeps the fields its type declares and loses every other attribute
  of the stored item (passwords on Virtual Participant rows, internal keys,
  anything a schema type leaves out);
* ``AWSJSON`` is carried as JSON text: a value that is not a string is
  serialized, as AppSync serialized it;
* numbers read from DynamoDB (``Decimal``) become ``int`` or ``float``; ``ID``
  and ``String`` values that are not strings become their text, as AppSync
  serialized them (a list as ``[a, b]``, a map as ``{k=v}``, a boolean as
  ``true``);
* a type whose auth directives do not admit the caller is answered as null
  with an ``Unauthorized`` error, as AppSync answered a field of it
  (``apply_type_auth``; the realtime publisher, which sends to subscribers
  already checked, does not apply it);
* a field the item does not hold is left out, and a null is kept, whatever
  the field's nullability: a client selected only some fields from AppSync, so
  a missing non-null field it did not select never failed its request, and the
  REST API answers every field. ``strict=True`` applies GraphQL's rule instead
  (a null in a non-null position nulls the nearest nullable parent).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from . import specs
from .identity import IAM


@dataclass
class Projection:
    """What a projection produced, and the errors GraphQL would have reported."""

    value: Any
    errors: list = field(default_factory=list)


class _NullError(Exception):
    """A null in a non-null position, propagating to the nearest nullable parent."""


def _number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _plain(value: Any) -> Any:
    """``value`` with Decimals as numbers and sets as lists, recursively."""
    if isinstance(value, Decimal):
        return _number(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(v) for v in value)
    return value


def _text(value: Any) -> str:
    """A list or map in an ``ID`` or ``String`` field as AppSync writes it: a
    list ``[a, b]``, a map ``{k=v}``, as the Java collections render (measured:
    a stored SharedWith list read through ``Call.SharedWith: String`` is
    ``"[a, b]"``)."""
    if isinstance(value, Decimal):
        value = _number(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}={_text(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_text(v) for v in value) + "]"
    if isinstance(value, (set, frozenset)):
        return "[" + ", ".join(_text(v) for v in sorted(value, key=str)) + "]"
    return str(value)


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _number(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def _admitted(auth: dict | None, auth_mode: str, role: str | None) -> bool:
    if not auth:
        return True
    if auth_mode == IAM:
        return bool(auth.get("iam"))
    cognito = auth.get("cognito")
    if cognito is True:
        return True
    if isinstance(cognito, list):
        return role in cognito
    return False


class Projector:
    def __init__(
        self,
        *,
        auth_mode: str = IAM,
        role: str | None = None,
        apply_type_auth: bool = True,
        type_spec: dict | None = None,
        strict: bool = False,
    ) -> None:
        self.spec = type_spec or specs.type_spec()
        self.strict = strict
        self.auth_mode = auth_mode
        self.role = role
        self.apply_type_auth = apply_type_auth
        self.errors: list = []

    def _scalar(self, value: Any, name: str) -> Any:
        kind = self.spec["scalars"].get(name)
        if kind == "json":
            if isinstance(value, str):
                return value
            return json.dumps(value, default=_json_default, separators=(",", ":"))
        if isinstance(value, Decimal):
            value = _number(value)
        if kind in ("id", "string"):
            if isinstance(value, bool):
                return "true" if value else "false"
            if isinstance(value, (int, float)):
                return str(value)
            if isinstance(value, (dict, list, tuple, set, frozenset)):
                return _text(value)
            return value
        if kind == "int" and isinstance(value, float) and value.is_integer():
            return int(value)
        return _plain(value)

    def _object(self, value: Any, name: str, path: str) -> Any:
        definition = self.spec["types"][name]
        if self.apply_type_auth and not _admitted(
            definition.get("auth"), self.auth_mode, self.role
        ):
            self.errors.append(
                {
                    "message": f"Not Authorized to access {path.rsplit('.', 1)[-1]} on type {name}",
                    "errorType": "Unauthorized",
                    "path": path,
                }
            )
            return None
        if not isinstance(value, dict):
            self.errors.append(
                {"message": f"{path}: expected an object of type {name}", "path": path}
            )
            return None
        out: dict = {}
        field_auth = definition.get("field_auth") or {}
        for field_name, ref in definition["fields"].items():
            where = f"{path}.{field_name}"
            if self.apply_type_auth and field_name in field_auth:
                if not _admitted(field_auth[field_name], self.auth_mode, self.role):
                    if field_name in value:
                        out[field_name] = None
                    continue
            if field_name not in value:
                # Absent stays absent: a client reading it sees null either way.
                if self.strict and ref.endswith("!"):
                    out[field_name] = self._value(None, specs.parse_type_ref(ref), where)
                continue
            out[field_name] = self._value(value[field_name], specs.parse_type_ref(ref), where)
        return out

    def _value(self, value: Any, ref: tuple, path: str) -> Any:
        kind = ref[0]
        if kind == "non_null":
            result = self._value(value, ref[1], path)
            if result is None and self.strict:
                raise _NullError(path)
            return result
        if value is None:
            return None
        try:
            if kind == "list":
                items = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
                return [self._value(item, ref[1], f"{path}[{i}]") for i, item in enumerate(items)]
            name = ref[1]
            if name in self.spec["types"]:
                return self._object(value, name, path)
            if name in self.spec["enums"]:
                return value
            return self._scalar(value, name)
        except _NullError as error:
            self.errors.append(
                {"message": f"Cannot return null for non-nullable type at {error.args[0]}"}
            )
            return None


def project(
    value: Any,
    type_ref: str,
    *,
    auth_mode: str = IAM,
    role: str | None = None,
    apply_type_auth: bool = True,
    path: str = "",
    strict: bool = False,
) -> Projection:
    """``value`` projected onto ``type_ref`` (an SDL type reference)."""
    projector = Projector(
        auth_mode=auth_mode, role=role, apply_type_auth=apply_type_auth, strict=strict
    )
    try:
        result = projector._value(value, specs.parse_type_ref(type_ref), path)
    except _NullError as error:
        projector.errors.append(
            {"message": f"Cannot return null for non-nullable type at {error.args[0] or 'root'}"}
        )
        result = None
    return Projection(result, projector.errors)


def project_field(value: Any, field: str, **options: Any) -> Projection:
    """``value`` projected onto the return type of root field ``field``."""
    return project(value, specs.type_spec()["roots"][field], path=field, **options)


def project_fields(value: Any, type_name: str, fields: list, **options: Any) -> Projection:
    """``value`` reduced to ``fields`` of object type ``type_name`` (each projected
    onto its own type), for messages that carry a fixed list of fields."""
    definition = specs.type_spec()["types"][type_name]
    if not isinstance(value, dict):
        return Projection(None, [])
    subset = {name: value[name] for name in fields if name in value}
    projector = Projector(apply_type_auth=False, **options)
    out = {}
    for name, item in subset.items():
        try:
            out[name] = projector._value(
                item, specs.parse_type_ref(definition["fields"][name]), name
            )
        except _NullError:
            out[name] = None
    return Projection(out, projector.errors)
