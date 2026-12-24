# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Run a resolver port offline, answering as AppSync's evaluate API answered.

The dispatcher's ports (``lma_api.ops``) are Python functions per resolver
template, taking the template's context and returning what it rendered. Tests
that used to send a template and a context to AppSync's EvaluateMappingTemplate
API call ``evaluate(port, context)`` instead and read the same response shape:
``{"evaluationResult": <JSON text>}`` for a rendered request or value, or
``{"error": {"message", "type"}}`` for ``$util.error``. An early return
(``#return``) renders its value. ``env`` stands in for the values a template's
``!Sub`` filled in (table names, record expiry).
"""

from __future__ import annotations

import importlib
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

LAYER = Path(__file__).resolve().parents[1] / "source" / "lambda_layers" / "configuration_layer"
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))

from lma_api.appsync import AppSyncError, Context, EarlyReturn  # noqa: E402


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def evaluate(port: Callable[[Context], Any], context: dict, env: dict | None = None) -> dict:
    """``port`` on ``context`` (a dict as the evaluate API took it)."""
    ctx = Context.from_dict(context)
    if env:
        ctx.env = dict(env)
    try:
        rendered = port(ctx)
    except EarlyReturn as early:
        rendered = early.value
    except AppSyncError as error:
        return {"error": {"message": error.message, "type": error.error_type}}
    return {"evaluationResult": json.dumps(rendered, default=_default), "stash": ctx.stash}


def port(module: str, name: str) -> Callable[[Context], Any]:
    """The port ``name`` of ``lma_api.ops.<module>``."""
    return getattr(importlib.import_module(f"lma_api.ops.{module}"), name)
