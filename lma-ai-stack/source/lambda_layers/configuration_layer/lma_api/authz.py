# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The group floor: who may call each field, before any resolver runs.

AppSync refused a field whose auth directives did not admit the caller before
the resolver ran. The REST API keeps that: ``specs/api_rbac_manifest.json``
(generated from the schema's directives) lists, for every root field, the
roles that may call it on the user pool route and whether an IAM caller may.

* A field the manifest does not list is refused.
* A manifest that cannot be read, or is not version 1, refuses every field
  and logs ``API_RBAC_MANIFEST_UNAVAILABLE`` once, to alarm on: a deny-all
  that looks like an outage is a build fault, and the marker says so.
* The refusal uses AppSync's words, ``Not Authorized to access <field> on type
  <Type>``, with ``errorType: "Unauthorized"`` and ``authzControl:
  "api-group-floor"``.

This is a floor: the per-meeting checks of the resolvers (owner, SharedWith,
Admin) still run after it, as they did behind AppSync.
"""

from __future__ import annotations

import logging
from functools import lru_cache

from . import errors, specs
from .identity import IAM, Request

LOGGER = logging.getLogger(__name__)
DENY_ALL_MARKER = "API_RBAC_MANIFEST_UNAVAILABLE"
CONTROL = "api-group-floor"


@lru_cache(maxsize=1)
def _manifest() -> dict:
    """field -> {"type", "cognito": [roles], "iam": bool}; empty when unusable."""
    try:
        manifest = specs.rbac_manifest()
        fields = manifest.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise specs.SpecUnavailable("api_rbac_manifest.json lists no fields")
        for name, entry in fields.items():
            if (
                not isinstance(entry, dict)
                or entry.get("type") not in ("Query", "Mutation", "Subscription")
                or not isinstance(entry.get("cognito"), list)
                or not all(isinstance(role, str) for role in entry["cognito"])
                or not isinstance(entry.get("iam"), bool)
            ):
                raise specs.SpecUnavailable(f"api_rbac_manifest.json: malformed entry {name}")
        return fields
    except specs.SpecUnavailable as error:
        LOGGER.error(
            "%s: no usable api_rbac_manifest.json (%s); every API field is refused",
            DENY_ALL_MARKER,
            error,
        )
        return {}


def entry(field: str) -> dict | None:
    return _manifest().get(field)


def field_type(field: str) -> str | None:
    found = entry(field)
    return found["type"] if found else None


def admits(field: str, *, auth_mode: str, role: str | None) -> bool:
    found = entry(field)
    if found is None:
        return False
    if auth_mode == IAM:
        return found["iam"]
    return role is not None and role in found["cognito"]


def enforce(request: Request, *, expected_type: tuple = ("Query", "Mutation")) -> str:
    """The field's root type, or ``ApiError`` (403) when the caller may not call it.

    ``expected_type`` keeps the REST routes to Query and Mutation fields; the
    realtime handler checks Subscription fields.
    """
    found = entry(request.field)
    type_name = found["type"] if found else None
    if found is None or type_name not in expected_type:
        raise errors.unauthorized(request.field, type_name, CONTROL)
    if not admits(request.field, auth_mode=request.auth_mode, role=request.role):
        raise errors.unauthorized(request.field, type_name, CONTROL)
    return type_name


def reset_cache() -> None:
    """For tests: read the manifest again."""
    _manifest.cache_clear()
