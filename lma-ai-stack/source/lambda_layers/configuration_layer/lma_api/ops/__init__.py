# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Python ports of the AppSync resolvers that are not a Lambda function.

AppSync answered 28 fields with a DynamoDB data source, two with a NONE data
source (publish only) and 11 with a pipeline of functions. Each is ported here
template by template: a ``Step`` has the template's request and response as
Python functions of a ``Context``, and a resolver is one step (``Unit``) or a
``Pipeline`` of steps between a before and an after template. ``run`` executes
one with AppSync's semantics:

* the request renders a data source request; ``EarlyReturn`` (``#return``,
  ``runtime.earlyReturn``) skips the data source and the response, and its
  value is the step's result (in a pipeline, the next step's
  ``ctx.prev.result``);
* a DynamoDB request runs against the step's table (``lma_api.dynamodb``); a
  Lambda request invokes the step's function with the rendered payload; a NONE
  request's payload is its result;
* a data source error is put in ``ctx.error`` for the response to handle, as
  in AppSync; ``AppSyncError`` (``$util.error``) ends the resolver;
* in a pipeline the stash is shared, each step's result is the next step's
  ``ctx.prev.result``, and the after template reads the last one.

Each step has the key its template is known by (its file name, or
``<Resource>.<Property>`` for an inline template), so the fixtures recorded
from AppSync's evaluate API find the port of each template they hold
(``steps()``).

Ports register themselves by module: every module of this package that defines
``RESOLVERS`` (field -> Unit or Pipeline) is loaded by ``registry()``.
"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Protocol

from ..appsync import AppSyncError, Context, EarlyReturn
from ..dynamodb import DataSourceError, execute

Template = Callable[[Context], Any]


def _passthrough(ctx: Context) -> Any:
    return ctx.result


def _empty(ctx: Context) -> Any:
    return {}


@dataclass(frozen=True)
class Step:
    """One template pair (or one JS function's request and response).

    ``data_source`` is ``("dynamodb", "<table Ref name>")``, ``("lambda",
    "<function logical id>")`` or ``("none", None)``. ``request_key`` and
    ``response_key`` name the templates as the fixtures do.
    """

    name: str
    data_source: tuple
    request: Template
    response: Template = _passthrough
    request_key: str | None = None
    response_key: str | None = None


@dataclass(frozen=True)
class Unit:
    step: Step


@dataclass(frozen=True)
class Pipeline:
    steps: tuple
    before: Template = _empty
    after: Template = _passthrough
    before_key: str | None = None
    after_key: str | None = None


class Invoker(Protocol):
    """Invokes a resolver Lambda (by its logical id) with a payload."""

    def invoke(self, function: str, payload: Any) -> Any: ...


@dataclass
class Runtime:
    """Where the ports' data sources are.

    ``tables`` maps a table's template Ref name (``EventSourcingTable``) to its
    physical name; ``config`` carries the other values the templates' ``!Sub``
    filled in (``MeetingRecordExpirationInDays``, ...).
    """

    dynamodb: Any = None
    tables: dict = field(default_factory=dict)
    invoker: Invoker | None = None
    config: dict = field(default_factory=dict)

    def table(self, ref: str) -> str:
        try:
            return self.tables[ref]
        except KeyError:
            raise AppSyncError(f"No table configured for {ref}", "InternalError") from None


def _data_source(step: Step, request: Any, runtime: Runtime) -> Any:
    kind, name = step.data_source
    if kind == "dynamodb":
        return execute(request, runtime.table(name), runtime.dynamodb)
    if kind == "lambda":
        if runtime.invoker is None:
            raise AppSyncError(f"No invoker configured for {name}", "InternalError")
        return runtime.invoker.invoke(name, (request or {}).get("payload"))
    if kind == "none":
        # A NONE data source answers with the request's payload (VTL) or the
        # request itself less its version (JS).
        if isinstance(request, dict) and "payload" in request:
            return request["payload"]
        return request
    raise AppSyncError(f"Unknown data source {kind}", "InternalError")


def run_step(step: Step, ctx: Context, runtime: Runtime) -> Any:
    """One step: request, data source, response."""
    ctx.error = None
    try:
        request = step.request(ctx)
    except EarlyReturn as early:
        ctx.result = early.value
        return early.value
    try:
        ctx.result = _data_source(step, request, runtime)
    except DataSourceError as error:
        ctx.result = error.result
        ctx.error = error.error
    except LambdaError as error:
        # As AppSync's Lambda data source reports any error the function raises.
        ctx.result = error.payload
        ctx.error = {"type": "Lambda:Unhandled", "message": error.message}
    return step.response(ctx)


class LambdaError(Exception):
    """A resolver Lambda raised: ``$ctx.error`` of the step that invoked it."""

    def __init__(self, error_type: str | None, message: str, payload: Any = None):
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.payload = payload


def run(resolver: Unit | Pipeline, ctx: Context, runtime: Runtime) -> Any:
    """The field's value, or ``AppSyncError``."""
    ctx.env = {**runtime.config, **runtime.tables, **ctx.env}
    if isinstance(resolver, Unit):
        return run_step(resolver.step, ctx, runtime)
    try:
        ctx.prev = {"result": resolver.before(ctx)}
    except EarlyReturn as early:
        return early.value
    for step in resolver.steps:
        value = run_step(step, ctx, runtime)
        ctx.prev = {"result": value}
    ctx.result = ctx.prev.get("result")
    ctx.error = None
    return resolver.after(ctx)


@lru_cache(maxsize=1)
def registry() -> dict:
    """field -> Unit or Pipeline, from every module of this package."""
    found: dict = {}
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("test_"):
            continue
        module = importlib.import_module(f"{__name__}.{module_info.name}")
        for name, resolver in getattr(module, "RESOLVERS", {}).items():
            if name in found:
                raise RuntimeError(f"{name} is ported twice ({module_info.name})")
            found[name] = resolver
    return found


def steps() -> dict:
    """(template key, "request" | "response") -> the port of that template."""
    found: dict = {}

    def add(key: str | None, function: str, template: Template) -> None:
        if key is None:
            return
        existing = found.get((key, function))
        if existing is not None and existing is not template:
            raise RuntimeError(f"{key} {function} is ported twice")
        found[(key, function)] = template

    for resolver in registry().values():
        step_list = (resolver.step,) if isinstance(resolver, Unit) else resolver.steps
        if isinstance(resolver, Pipeline):
            add(resolver.before_key, "request", resolver.before)
            add(resolver.after_key, "response", resolver.after)
        for step in step_list:
            add(step.request_key, "request", step.request)
            add(step.response_key, "response", step.response)
    return found


__all__ = [
    "AppSyncError",
    "Context",
    "EarlyReturn",
    "Invoker",
    "LambdaError",
    "Pipeline",
    "Runtime",
    "Step",
    "Unit",
    "registry",
    "run",
    "run_step",
    "steps",
]
