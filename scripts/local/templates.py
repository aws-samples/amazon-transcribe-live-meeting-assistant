# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the local API server reads from the CloudFormation templates.

The local server creates the tables and buckets the stacks declare, under local
names, and runs the resolver functions the REST API routes to, with the
environment their templates give them. Everything comes from the templates
themselves, so a table, a bucket or a function added to a template is picked
up without a change here:

* ``tables()``: each ``AWS::DynamoDB::Table`` (keys, attribute definitions,
  secondary indexes, the time-to-live attribute), whatever its condition;
* ``buckets()``: each ``AWS::S3::Bucket`` of the AI stack;
* ``functions()``: each function the REST API's route map names, with its
  source directory, its handler, the layers it is built with and its
  environment.

Local names are ``<prefix>-<LogicalId>`` for tables and
``<prefix>-<logicalid>`` (lowercased) for buckets; ``resolve()`` turns a
template value (``!Ref``, ``!Sub``, ``!GetAtt``, ``!If``) into a local value or
``None`` when it has none locally (an ARN of something the local server does
not run, for example).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
AI_STACK = REPO / "lma-ai-stack"
CONFIGURATION_LAYER = AI_STACK / "source" / "lambda_layers" / "configuration_layer"
ROUTES = CONFIGURATION_LAYER / "lma_api" / "specs" / "api_routes.json"

#: The templates whose tables the local server creates.
TABLE_TEMPLATES = (
    "lma-ai-stack/deployment/lma-ai-stack.yaml",
    "lma-ai-stack/deployment/lma-ai-realtime.yaml",
    "lma-cognito-stack/deployment/lma-cognito-stack.yaml",
    "lma-chat-button-config-stack/deployment/chat-button-config.yaml",
    "lma-llm-template-setup-stack/deployment/llm-template-setup.yaml",
    "lma-nova-sonic-config-stack/deployment/nova-sonic-config.yaml",
)
#: The templates whose buckets and resolver functions the local server uses.
FUNCTION_TEMPLATES = (
    "lma-ai-stack/deployment/lma-ai-stack.yaml",
    "lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml",
)
DEFAULT_PREFIX = "lma-local"


class _Loader(yaml.SafeLoader):
    """Parses CloudFormation short-form intrinsics into their long form."""


def _intrinsic(loader: _Loader, suffix: str, node: yaml.Node) -> dict:
    name = "Fn::" + suffix if suffix not in ("Ref", "Condition") else suffix
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
        if name == "Fn::GetAtt" and isinstance(value, str):
            value = value.split(".", 1)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {name: value}


_Loader.add_multi_constructor("!", _intrinsic)


@lru_cache(maxsize=None)
def load(relative: str) -> dict:
    """A template, with intrinsics in their long form."""
    text = (REPO / relative).read_text(encoding="utf-8")
    return yaml.load(text, Loader=_Loader)  # noqa: S506 - SafeLoader subclass


def table_name(prefix: str, logical_id: str) -> str:
    return f"{prefix}-{logical_id}"


def bucket_name(prefix: str, logical_id: str) -> str:
    return f"{prefix}-{logical_id}".lower()[:63]


def tables() -> dict:
    """``{logical id: CreateTable arguments without TableName}`` for every table."""
    found: dict = {}
    for relative in TABLE_TEMPLATES:
        for logical_id, resource in (load(relative).get("Resources") or {}).items():
            if resource.get("Type") != "AWS::DynamoDB::Table":
                continue
            found[logical_id] = _create_table_arguments(resource.get("Properties") or {})
    return found


def _plain_index(index: Any) -> dict | None:
    """A secondary index with only what CreateTable takes locally (no
    throughput, no warm throughput, no contributor insights)."""
    if not isinstance(index, dict) or not isinstance(index.get("IndexName"), str):
        return None
    projection = index.get("Projection") or {"ProjectionType": "ALL"}
    kept = {"ProjectionType": projection.get("ProjectionType", "ALL")}
    if projection.get("NonKeyAttributes"):
        kept["NonKeyAttributes"] = list(projection["NonKeyAttributes"])
    return {"IndexName": index["IndexName"], "KeySchema": index["KeySchema"], "Projection": kept}


def _create_table_arguments(properties: dict) -> dict:
    arguments: dict = {
        "AttributeDefinitions": properties["AttributeDefinitions"],
        "KeySchema": properties["KeySchema"],
        "BillingMode": "PAY_PER_REQUEST",
    }
    for key in ("GlobalSecondaryIndexes", "LocalSecondaryIndexes"):
        indexes = [i for i in map(_plain_index, properties.get(key) or []) if i]
        if indexes:
            arguments[key] = indexes
    ttl = properties.get("TimeToLiveSpecification") or {}
    if isinstance(ttl.get("AttributeName"), str):
        arguments["_ttl"] = ttl["AttributeName"]
    return arguments


def buckets() -> list:
    """The logical ids of the AI stack's buckets."""
    found = []
    for relative in FUNCTION_TEMPLATES:
        for logical_id, resource in (load(relative).get("Resources") or {}).items():
            if resource.get("Type") == "AWS::S3::Bucket":
                found.append(logical_id)
    return sorted(set(found))


@lru_cache(maxsize=None)
def routes() -> dict:
    return json.loads(ROUTES.read_text(encoding="utf-8"))


def _parameters() -> dict:
    """Every parameter default of the function templates (the first one wins)."""
    defaults: dict = {}
    for relative in FUNCTION_TEMPLATES:
        for name, parameter in (load(relative).get("Parameters") or {}).items():
            if isinstance(parameter, dict) and "Default" in parameter:
                defaults.setdefault(name, parameter["Default"])
    return defaults


#: Templates with backend functions a local deployment runs that are not
#: routes of the API (``functions(extra=...)``).
BACKEND_TEMPLATES = ("lma-meetingassist-setup-stack/template.yaml",)


def functions(extra=()) -> dict:
    """``{logical id: {"source", "handler", "layers", "environment"}}`` for each
    function the route map names (and each of ``extra``) that a function
    template declares. ``layers`` are the configuration layer directories the
    function is built with."""
    wanted = set(routes()["functions"]) | set(extra)
    found: dict = {}
    searched = FUNCTION_TEMPLATES + (BACKEND_TEMPLATES if extra else ())
    for relative in searched:
        template_dir = (REPO / relative).parent
        template = load(relative)
        # A function with no Timeout of its own has the template's SAM Globals one.
        global_timeout = ((template.get("Globals") or {}).get("Function") or {}).get("Timeout")
        for logical_id, resource in (template.get("Resources") or {}).items():
            if logical_id not in wanted or "Function" not in str(resource.get("Type")):
                continue
            properties = resource.get("Properties") or {}
            metadata = resource.get("Metadata") or {}
            image = metadata.get("LmaImage") or {}
            zipped = metadata.get("LmaZip") or {}
            code = properties.get("Code")
            source = (
                image.get("Source")
                or properties.get("CodeUri")
                or zipped.get("Source")
                or (code if isinstance(code, str) else None)
            )
            if not isinstance(source, str):
                continue
            command = (properties.get("ImageConfig") or {}).get("Command") or []
            handler = properties.get("Handler") or (command[0] if command else "index.handler")
            found[logical_id] = {
                "source": (template_dir / source).resolve(),
                "handler": handler,
                "layers": list(image.get("Layers") or zipped.get("Layers") or []),
                "environment": dict(((properties.get("Environment") or {}).get("Variables") or {})),
                "timeout": properties.get("Timeout", global_timeout),
            }
    return found


_SUB_NAME = re.compile(r"\$\{([^}!]+)\}")


def resolve(value: Any, names: dict, defaults: dict | None = None) -> str | None:
    """A template value as a local string, or None when it has none.

    ``names`` maps logical ids and pseudo parameters to local values;
    parameter defaults fill the rest of ``!Ref``.
    """
    defaults = _parameters() if defaults is None else defaults
    if isinstance(value, (str, int, float, bool)):
        return str(value).lower() if isinstance(value, bool) else str(value)
    if not isinstance(value, dict) or len(value) != 1:
        return None
    ((kind, argument),) = value.items()
    if kind == "Ref":
        if argument in names:
            return names[argument]
        default = defaults.get(argument)
        return None if default is None else str(default)
    if kind == "Fn::Sub":
        text, variables = (
            (argument, {}) if isinstance(argument, str) else (argument[0], argument[1])
        )
        local = dict(names)
        for name, inner in (variables or {}).items():
            resolved = resolve(inner, names, defaults)
            if resolved is None:
                return None
            local[name] = resolved
        missing = False

        def substitute(match: re.Match) -> str:
            nonlocal missing
            name = match.group(1)
            if name in local:
                return local[name]
            default = defaults.get(name)
            if default is None:
                missing = True
                return ""
            return str(default)

        out = _SUB_NAME.sub(substitute, text)
        return None if missing else out
    if kind == "Fn::GetAtt":
        joined = ".".join(argument) if isinstance(argument, list) else str(argument)
        return names.get(joined)
    if kind == "Fn::Split" and isinstance(argument, list) and len(argument) == 2:
        joined = resolve(argument[1], names, defaults)
        return None if joined is None else json.dumps(joined.split(str(argument[0])))
    if kind == "Fn::Select" and isinstance(argument, list) and len(argument) == 2:
        listed = resolve(argument[1], names, defaults)
        try:
            return str(json.loads(listed)[int(argument[0])]) if listed is not None else None
        except (ValueError, IndexError, TypeError):
            return None
    if kind == "Fn::If":
        # A condition the local server cannot evaluate: the "true" branch, as the
        # default deployment has every optional feature its defaults turn on.
        return resolve(argument[1], names, defaults)
    return None


__all__ = [
    "AI_STACK",
    "CONFIGURATION_LAYER",
    "DEFAULT_PREFIX",
    "REPO",
    "bucket_name",
    "buckets",
    "functions",
    "load",
    "resolve",
    "routes",
    "table_name",
    "tables",
]
