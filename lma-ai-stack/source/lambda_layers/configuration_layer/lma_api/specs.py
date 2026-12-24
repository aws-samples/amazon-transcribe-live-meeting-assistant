# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The generated specs (``specs/*.json``), read once per process."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

SPECS_DIR = Path(__file__).resolve().parent / "specs"
SUPPORTED_VERSION = 1


class SpecUnavailable(Exception):
    """A spec could not be read or is not a version this code understands."""


@lru_cache(maxsize=None)
def load(name: str) -> dict:
    """The parsed spec ``name`` (``api_routes``, ``api_type_spec``, ...)."""
    path = SPECS_DIR / f"{name}.json"
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SpecUnavailable(f"{path.name}: {error}") from error
    if not isinstance(spec, dict):
        raise SpecUnavailable(f"{path.name}: a {type(spec).__name__}, not an object")
    if spec.get("version") != SUPPORTED_VERSION:
        raise SpecUnavailable(f"{path.name}: version {spec.get('version')!r} is not supported")
    return spec


def rbac_manifest() -> dict:
    return load("api_rbac_manifest")


def validation_spec() -> dict:
    return load("api_validation_spec")


def type_spec() -> dict:
    return load("api_type_spec")


def routes() -> dict:
    return load("api_routes")


def subscription_map() -> dict:
    return load("subscription_map")


def parse_type_ref(ref: str) -> tuple:
    """An SDL type reference as nested tuples: ``("non_null", ("list", ("named", "X")))``."""
    ref = ref.strip()
    if ref.endswith("!"):
        return ("non_null", parse_type_ref(ref[:-1]))
    if ref.startswith("[") and ref.endswith("]"):
        return ("list", parse_type_ref(ref[1:-1]))
    return ("named", ref)


def named_type(ref: str) -> str:
    return ref.replace("[", "").replace("]", "").replace("!", "").strip()
