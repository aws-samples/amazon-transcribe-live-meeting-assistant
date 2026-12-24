# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Runs the API's resolver functions in the local API server's process.

``LocalInvoker`` stands where ``lma_api.dispatcher.LambdaInvoker`` stands on a
deployed stack: the dispatcher asks it for a function by template logical id,
and it imports that function's handler from the source directory its template
names (``Metadata.LmaImage.Source`` or ``CodeUri``) and calls it with the
payload the dispatcher built, as Lambda would.

Each function runs with the environment its template gives it, resolved to
local names (``templates.resolve``: the local tables and buckets, the local
API URL, parameter defaults). Values with no local counterpart (the ARN of a
function local mode does not run, for example) are left unset, so the code
paths that need them fail as they would on a stack without that resource.
Because Lambda gives each function a process of its own and local mode does
not, invocations run one at a time, each with its function's environment in
``os.environ`` while it runs.

A function's handler module is imported on its first call, with the
function's directory and its layers on ``sys.path``; a function that cannot be
imported here (it needs a package local mode does not install, for example)
is answered with ``NotAvailableLocally`` and the import error is logged.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

import templates

LOGGER = logging.getLogger("lma.local.invoker")

LAYERS_DIR = templates.AI_STACK / "source" / "lambda_layers"


class LocalContext:
    """The part of Lambda's context object the resolvers read."""

    def __init__(self, function: str) -> None:
        self.function_name = function
        self.invoked_function_arn = f"arn:aws:lambda:{os.environ.get('AWS_REGION', 'us-east-1')}:000000000000:function:{function}"
        self.aws_request_id = "local"
        self.memory_limit_in_mb = 512

    @staticmethod
    def get_remaining_time_in_millis() -> int:
        return 30_000


class LocalInvoker:
    """Invokes resolver functions in process (see the module docstring).

    ``names`` maps template logical ids and pseudo parameters to local values
    (``api_server.local_names``); ``functions`` defaults to every function the
    route map names (``templates.functions()``); ``loader`` is for tests.
    """

    def __init__(
        self,
        names: Mapping[str, str],
        functions: Mapping[str, dict] | None = None,
        loader: Callable[[str, dict], Callable] | None = None,
    ) -> None:
        self.names = dict(names)
        self.functions = dict(templates.functions() if functions is None else functions)
        self._loader = loader or _import_handler
        self._handlers: dict = {}
        # Re-entrant: a function may call the API, which may invoke another function.
        self._lock = threading.RLock()

    def deployed(self, function: str) -> bool:
        return function in self.functions

    def environment(self, function: str) -> dict:
        """The function's environment, resolved to local values."""
        spec = self.functions[function]
        resolved = {}
        for name, value in (spec.get("environment") or {}).items():
            local = templates.resolve(value, self.names)
            if local is not None:
                resolved[name] = local
        return resolved

    def invoke(self, function: str, payload: Any) -> Any:
        from lma_api import errors  # noqa: PLC0415
        from lma_api.dispatcher import _json_default  # noqa: PLC0415
        from lma_api.ops import LambdaError  # noqa: PLC0415

        if function not in self.functions:
            raise errors.ApiError(
                "This operation is not available on this stack", "NotFound", status=404
            )
        event = json.loads(json.dumps(payload, default=_json_default))
        with self._lock:
            environment = self.environment(function)
            saved = {name: os.environ.get(name) for name in environment}
            try:
                os.environ.update(environment)
                handler = self._handler(function)
                if handler is None:
                    raise errors.ApiError(
                        f"{function} cannot run in local mode (see the server log)",
                        "NotAvailableLocally",
                        status=501,
                    )
                try:
                    result = handler(event, LocalContext(function))
                except Exception as error:  # noqa: BLE001 - reported as Lambda reports it
                    raise LambdaError(type(error).__name__, str(error), None) from error
            finally:
                # Only the names the function set: other threads of the server
                # read the environment meanwhile.
                for name, value in saved.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
        return json.loads(json.dumps(result, default=_json_default))

    def _handler(self, function: str) -> Callable | None:
        if function not in self._handlers:
            try:
                self._handlers[function] = self._loader(function, self.functions[function])
            except Exception:  # noqa: BLE001 - logged, answered NotAvailableLocally
                LOGGER.exception("could not import %s for local mode", function)
                self._handlers[function] = None
        return self._handlers[function]


def _import_handler(function: str, spec: dict) -> Callable:
    """Import ``<source>/<module>.py`` and return its handler attribute.

    The module is loaded under a name of its own (every function's file is
    ``index.py``); the function's sibling modules it imports are removed from
    ``sys.modules`` afterwards, so the next function's same-named siblings are
    its own.
    """
    source = Path(spec["source"])
    module_name, _, attribute = str(spec.get("handler") or "index.handler").rpartition(".")
    path = source / (module_name.replace(".", "/") + ".py")
    # The layers stay on the path (their packages have names of their own, and
    # a handler may import from them when called); the function's directory
    # is on it only while the handler is imported.
    for layer in spec.get("layers") or []:
        if str(LAYERS_DIR / layer) not in sys.path:
            sys.path.append(str(LAYERS_DIR / layer))
    before = set(sys.modules)
    added = [str(source)] if str(source) not in sys.path else []
    sys.path[:0] = added
    try:
        unique = f"lma_local_fn_{function}"
        module_spec = importlib.util.spec_from_file_location(unique, path)
        if module_spec is None or module_spec.loader is None:
            raise ImportError(f"no module at {path}")
        module = importlib.util.module_from_spec(module_spec)
        sys.modules[unique] = module
        module_spec.loader.exec_module(module)
        return getattr(module, attribute)
    finally:
        for name in set(sys.modules) - before:
            file = getattr(sys.modules[name], "__file__", None) or ""
            if file.startswith(str(source) + os.sep):
                sys.modules.pop(name, None)
        for p in added:
            if p in sys.path:
                sys.path.remove(p)


__all__ = ["LocalContext", "LocalInvoker"]
