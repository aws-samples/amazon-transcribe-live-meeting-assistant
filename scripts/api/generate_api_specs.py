#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Build the REST dispatcher's specs from schema.graphql, the role matrix and the templates.

``schema.graphql`` stays the definition of the LMA API after AppSync: its
directives say which roles may call each field, its argument and input types
say what a request must look like, and its return types say what a response
may contain. The dispatcher and the realtime publisher (``lma_api`` and
``lma_realtime`` in the configuration layer) read none of that at run time:
they read five JSON files this script writes into
``lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/``, so the
request path needs no GraphQL library and no lookup.

* ``api_rbac_manifest.json`` -- per root field, the Cognito roles that may call
  it and whether an IAM (SigV4) caller may. A field-level auth directive
  replaces the type's, as in AppSync. A field the manifest does not list is
  refused.
* ``api_validation_spec.json`` -- per root field, its arguments (with their SDL
  type), and every enum and input type, so arguments are checked as AppSync
  checked them.
* ``api_type_spec.json`` -- every object and interface type with its fields,
  its type-level auth, and each root field's return type, for projecting a
  result onto the fields the schema declares.
* ``api_routes.json`` -- per Query and Mutation field, how it is served: the
  Lambda function and payload profile, a Python port (``ops``), a publish-only
  operation, or a field only the REST API serves (``native``, listed in
  ``NATIVE_FIELDS``, which AppSync has no resolver for). Built from
  ``scripts/api/inventory_appsync.py``.
* ``subscription_map.json`` -- per Subscription field, its arguments, the
  mutations that feed it, how a subscriber's access is checked and how each
  message is filtered and journaled; and per mutation, the subscriptions it
  feeds.

Usage::

    python3 scripts/api/generate_api_specs.py           # (re)write the specs
    python3 scripts/api/generate_api_specs.py --check   # fail on drift

Exit codes: 0 written / no drift; 1 drift; 2 the inputs cannot be read or are
inconsistent (a field without roles, a subscription without a family, ...).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from graphql import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLInterfaceType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    build_ast_schema,
    parse,
)
from graphql.language import (
    InterfaceTypeDefinitionNode,
    ObjectTypeDefinitionNode,
    print_ast,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inventory_appsync  # noqa: E402

REPO = inventory_appsync.REPO
APPSYNC = inventory_appsync.APPSYNC
SCHEMA = APPSYNC / "schema.graphql"
ROLE_MATRIX = APPSYNC / "role-matrix.json"
SPECS_DIR = (
    REPO / "lma-ai-stack" / "source" / "lambda_layers" / "configuration_layer" / "lma_api" / "specs"
)
#: The schema as the gql clients of the transcript enrichment layer read it
#: when the LMA API is not reached through AppSync (no introspection there).
GQL_SCHEMA_COPY = (
    REPO
    / "lma-ai-stack"
    / "source"
    / "lambda_layers"
    / "transcript_enrichment_layer"
    / "appsync_utils"
    / "schema.graphql"
)
ROOT_TYPES = ("Query", "Mutation", "Subscription")
SPEC_VERSION = 1

#: AppSync declares these scalars and directives itself; graphql-core needs them
#: spelled out to build the schema. Nothing else about the schema is altered.
APPSYNC_PRELUDE = """
scalar AWSDate
scalar AWSTime
scalar AWSDateTime
scalar AWSTimestamp
scalar AWSEmail
scalar AWSJSON
scalar AWSURL
scalar AWSPhone
scalar AWSIPAddress
directive @aws_subscribe(mutations: [String!]!) on FIELD_DEFINITION
directive @aws_auth(cognito_groups: [String!]) on FIELD_DEFINITION
directive @aws_cognito_user_pools(cognito_groups: [String!]) on OBJECT | FIELD_DEFINITION
directive @aws_iam on OBJECT | FIELD_DEFINITION
directive @aws_api_key on OBJECT | FIELD_DEFINITION
directive @aws_oidc on OBJECT | FIELD_DEFINITION
directive @aws_lambda on OBJECT | FIELD_DEFINITION
"""

#: The JSON shape each scalar takes in a request and a response. AWSJSON is a
#: JSON document carried as a string; AWSTimestamp is epoch seconds.
SCALARS = {
    "ID": "id",
    "String": "string",
    "Int": "int",
    "Float": "float",
    "Boolean": "boolean",
    "AWSDate": "string",
    "AWSTime": "string",
    "AWSDateTime": "string",
    "AWSTimestamp": "int",
    "AWSEmail": "string",
    "AWSJSON": "json",
    "AWSURL": "string",
    "AWSPhone": "string",
    "AWSIPAddress": "string",
}

#: How each subscription is checked and filtered by lma_realtime. Families:
#:   A -- filtered per message on the meeting's Owner and SharedWith (Admins
#:        unfiltered); subscribing to a meeting that exists needs read access.
#:   B -- the meeting must exist and the caller have access when subscribing;
#:        messages are matched on the arguments (and, for chat, the Requester).
#:   C -- the Participant view of a meeting's transcript.
#:   D -- unshare notices, matched on a whole SharedWith entry.
#: ``journal`` names where a message is recorded for changesSince: ``meeting``
#: (the meeting's journal), ``list`` (the caller's list journal) or ``none``.
SUBSCRIPTIONS = {
    "onCreateCall": {"family": "A", "journal": ["list"]},
    "onUpdateCall": {"family": "A", "journal": ["meeting", "list"]},
    "onAddTranscriptSegment": {
        "family": "A",
        "journal": ["meeting"],
        "required": ["CallId"],
        "match": ["Channel"],
        "journal_finals_only": True,
    },
    "onAddVideoKeyframe": {"family": "A", "journal": ["meeting"], "required": ["CallId"]},
    "onMeetingNotification": {"family": "A", "journal": ["meeting", "list"]},
    "onMeetingWhiteboard": {"family": "A", "journal": ["meeting"]},
    "onUpdateMeetingConsent": {"family": "A", "journal": ["meeting"]},
    "onShareMeetings": {"family": "A", "journal": ["list"]},
    "onDeleteCall": {"family": "A", "journal": ["list"]},
    "onCreateVirtualParticipant": {"family": "A", "journal": ["list"]},
    "onUpdateVirtualParticipant": {"family": "A", "journal": ["list"]},
    "onUnshareCall": {"family": "D", "journal": ["list"]},
    "onVNCPreviewToggle": {"family": "B", "journal": [], "required": ["CallId"]},
    "onSendChatMessage": {
        "family": "B",
        "journal": [],
        "required": ["CallId"],
        "requester": True,
    },
    "onAddChatToken": {
        "family": "B",
        # Only the completion marker, which carries the whole answer: a page
        # that polls, or one catching up after a reconnect, still gets the
        # answer; the chunks before it are not kept.
        "journal": ["meeting"],
        "journal_complete_only": True,
        "required": ["CallId", "MessageId"],
        "match": ["MessageId"],
        "requester": True,
    },
    "onAddParticipantTranscriptSegment": {
        "family": "C",
        "journal": ["meeting"],
        "required": ["CallId"],
        "journal_finals_only": True,
        "excluded_channels": ["AGENT_ASSISTANT", "CHAT_ASSISTANT"],
        # participantTranscriptSubscription.js ALLOWED_FIELDS
        "fields": [
            "CallId",
            "SegmentId",
            "StartTime",
            "EndTime",
            "Transcript",
            "IsPartial",
            "Channel",
            "Speaker",
            "LanguageCode",
            "CreatedAt",
        ],
    },
}

#: Mutations none of whose messages are journaled (chat tokens journal only
#: their completion marker, through ``journal_complete_only``).
NOT_JOURNALED_MUTATIONS: tuple = ()


class SpecError(Exception):
    """The inputs are inconsistent; regenerating will not fix it."""


# ── schema reading ──────────────────────────────────────────────────────────


def load_schema(text: str | None = None):
    text = text if text is not None else SCHEMA.read_text(encoding="utf-8")
    document = parse(APPSYNC_PRELUDE + text)
    return document, build_ast_schema(document, assume_valid_sdl=True)


def type_ref(graphql_type) -> str:
    """A type reference in SDL form: ``[String!]!``."""
    if isinstance(graphql_type, GraphQLNonNull):
        return type_ref(graphql_type.of_type) + "!"
    if isinstance(graphql_type, GraphQLList):
        return "[" + type_ref(graphql_type.of_type) + "]"
    return graphql_type.name


def _auth(directives) -> dict | None:
    """The auth directives of a node: ``{"cognito": [groups] | True | None, "iam": bool}``,
    or None when it has none."""
    found = {"cognito": None, "iam": False}
    seen = False
    for directive in directives or []:
        name = directive.name.value
        if name == "aws_iam":
            found["iam"] = True
            seen = True
        elif name == "aws_cognito_user_pools":
            seen = True
            groups = True
            for argument in directive.arguments or []:
                if argument.name.value == "cognito_groups":
                    values = getattr(argument.value, "values", None)
                    groups = (
                        [argument.value.value]
                        if values is None
                        else [value.value for value in values]
                    )
            found["cognito"] = groups
        elif name in ("aws_api_key", "aws_oidc", "aws_lambda", "aws_auth"):
            raise SpecError(f"auth directive @{name} is not supported by the REST API")
    return found if seen else None


def _definitions(document) -> dict:
    found = {}
    for node in document.definitions:
        if isinstance(node, (ObjectTypeDefinitionNode, InterfaceTypeDefinitionNode)):
            found[node.name.value] = node
    return found


def _default(value_node) -> object:
    from graphql import value_from_ast  # noqa: PLC0415

    return value_from_ast(value_node, None) if value_node is not None else None


def _args(field_args: dict) -> list[dict]:
    out = []
    for name, arg in field_args.items():
        entry = {"name": name, "type": type_ref(arg.type)}
        if arg.ast_node is not None and arg.ast_node.default_value is not None:
            entry["default"] = print_ast(arg.ast_node.default_value)
        out.append(entry)
    return out


# ── the specs ───────────────────────────────────────────────────────────────


def build_rbac_manifest(document, matrix: dict) -> dict:
    definitions = _definitions(document)
    fields: dict[str, dict] = {}
    for type_name in ROOT_TYPES:
        node = definitions[type_name]
        type_auth = _auth(node.directives) or {"cognito": True, "iam": False}
        for field in node.fields or []:
            name = field.name.value
            if name in fields:
                raise SpecError(f"{name} is declared on two root types")
            auth = _auth(field.directives) or type_auth
            cognito = auth["cognito"]
            if cognito is True:
                raise SpecError(
                    f"{type_name}.{name} admits every signed-in user without naming roles; "
                    "name its cognito_groups"
                )
            roles = sorted(cognito or [])
            unknown = set(roles) - set(matrix["roles"])
            if unknown:
                raise SpecError(f"{type_name}.{name} names unknown roles {sorted(unknown)}")
            fields[name] = {"type": type_name, "cognito": roles, "iam": bool(auth["iam"])}
    return {
        "_comment": (
            "GENERATED FILE - do not edit. The roles (cognito) and IAM access (iam) of "
            "every root field, from the schema.graphql auth directives. A field not "
            "listed here is refused. Regenerate with "
            "python3 scripts/api/generate_api_specs.py."
        ),
        "generated_from": "lma-ai-stack/source/appsync/schema.graphql",
        "roles": sorted(matrix["roles"]),
        "version": SPEC_VERSION,
        "fields": dict(sorted(fields.items())),
    }


def build_validation_spec(schema) -> dict:
    fields: dict[str, dict] = {}
    for type_name in ROOT_TYPES:
        root = schema.get_type(type_name)
        for name, field in root.fields.items():
            fields[name] = {"type": type_name, "args": _args(field.args)}
    enums, inputs = {}, {}
    for name, graphql_type in schema.type_map.items():
        if name.startswith("__"):
            continue
        if isinstance(graphql_type, GraphQLEnumType):
            enums[name] = list(graphql_type.values)
        elif isinstance(graphql_type, GraphQLInputObjectType):
            inputs[name] = _args(graphql_type.fields)
    return {
        "_comment": (
            "GENERATED FILE - do not edit. Argument signatures of every root field and "
            "the enum and input types they use, from schema.graphql. Regenerate with "
            "python3 scripts/api/generate_api_specs.py."
        ),
        "version": SPEC_VERSION,
        "scalars": SCALARS,
        "fields": dict(sorted(fields.items())),
        "enums": dict(sorted(enums.items())),
        "inputs": dict(sorted(inputs.items())),
    }


def build_type_spec(document, schema) -> dict:
    definitions = _definitions(document)
    types: dict[str, dict] = {}
    for name, graphql_type in schema.type_map.items():
        if name.startswith("__") or name in ROOT_TYPES:
            continue
        if isinstance(graphql_type, (GraphQLObjectType, GraphQLInterfaceType)):
            node = definitions.get(name)
            auth = _auth(node.directives if node else None)
            # A type without auth directives takes the API's default mode, the
            # user pool, with no group restriction.
            auth = auth or {"cognito": True, "iam": False}
            types[name] = {
                "kind": "object" if isinstance(graphql_type, GraphQLObjectType) else "interface",
                "auth": {"cognito": auth["cognito"] or False, "iam": auth["iam"]},
                "fields": {
                    field_name: type_ref(field.type)
                    for field_name, field in graphql_type.fields.items()
                },
            }
            field_auth = {}
            for field_node in (node.fields if node else None) or []:
                restricted = _auth(field_node.directives)
                if restricted:
                    field_auth[field_node.name.value] = {
                        "cognito": restricted["cognito"] or False,
                        "iam": restricted["iam"],
                    }
            if field_auth:
                types[name]["field_auth"] = field_auth
    roots = {}
    for type_name in ROOT_TYPES:
        for field_name, field in schema.get_type(type_name).fields.items():
            roots[field_name] = type_ref(field.type)
    enums = sorted(
        name
        for name, graphql_type in schema.type_map.items()
        if isinstance(graphql_type, GraphQLEnumType) and not name.startswith("__")
    )
    scalars = sorted(
        name
        for name, graphql_type in schema.type_map.items()
        if isinstance(graphql_type, GraphQLScalarType)
    )
    unknown = sorted(set(scalars) - set(SCALARS))
    if unknown:
        raise SpecError(f"scalars without a JSON shape: {unknown}")
    return {
        "_comment": (
            "GENERATED FILE - do not edit. Every object and interface type with its "
            "fields and auth, and each root field's return type, from schema.graphql; "
            "used to project results onto the schema's fields. Regenerate with "
            "python3 scripts/api/generate_api_specs.py."
        ),
        "version": SPEC_VERSION,
        "scalars": SCALARS,
        "enums": enums,
        "roots": dict(sorted(roots.items())),
        "types": dict(sorted(types.items())),
    }


#: Fields only the REST API serves, with no AppSync resolver (AppSync answers
#: them null): name -> (type, the ``lma_api`` handler that serves it).
NATIVE_FIELDS = {"changesSince": ("Query", "realtime.changes_since")}


def build_routes(schema, rows: list[dict]) -> dict:
    by_field = {row["field"]: row for row in rows if row["deployed"]}
    routes: dict[str, dict] = {}
    functions: dict[str, dict] = {}
    for type_name in ("Query", "Mutation"):
        for name in schema.get_type(type_name).fields:
            if name in NATIVE_FIELDS:
                native_type, handler = NATIVE_FIELDS[name]
                if native_type != type_name:
                    raise SpecError(f"{name}: native on {native_type}, schema on {type_name}")
                if name in by_field:
                    raise SpecError(f"{name} is native but has an AppSync resolver")
                routes[name] = {"type": type_name, "route": "native", "handler": handler}
                continue
            row = by_field.get(name)
            if row is None:
                raise SpecError(f"{type_name}.{name} has no deployed resolver")
            if row["type"] != type_name:
                raise SpecError(f"{name}: resolver is on {row['type']}, schema on {type_name}")
            route: dict = {"type": type_name, "route": row["port"], "resolver": row["resource"]}
            if row.get("condition"):
                route["condition"] = row["condition"]
            if row["port"] == "lambda":
                function = row["data_source"]["function"]
                route.update(
                    {
                        "function": function,
                        "payload": row["payload"],
                        "response": row["response_shape"],
                    }
                )
                entry = functions.setdefault(function, {"data_sources": [], "fields": []})
                if row["data_source"]["name"] not in entry["data_sources"]:
                    entry["data_sources"].append(row["data_source"]["name"])
                entry["fields"].append(name)
            elif row["port"] in ("ops", "publish"):
                route["op"] = name
                invokes = [
                    step["data_source"]["function"]
                    for step in row.get("functions", [])
                    if step["data_source"]["type"] == "AWS_LAMBDA"
                ]
                tables = sorted(
                    {
                        step["data_source"]["table"]
                        for step in row.get("functions", [])
                        if step["data_source"].get("table")
                    }
                    | ({row["data_source"]["table"]} if row["data_source"].get("table") else set())
                )
                invokes = list(dict.fromkeys(invokes))
                if invokes:
                    route["invokes"] = invokes
                    for function in invokes:
                        entry = functions.setdefault(function, {"data_sources": [], "fields": []})
                        entry["fields"].append(name)
                if tables:
                    route["tables"] = tables
            else:
                raise SpecError(f"{type_name}.{name}: port {row['port']} cannot be routed")
            routes[name] = route
    for entry in functions.values():
        entry["data_sources"].sort()
        entry["fields"].sort()
    return {
        "_comment": (
            "GENERATED FILE - do not edit. How the REST dispatcher serves each Query "
            "and Mutation field: invoke a resolver Lambda with a payload profile "
            "(lambda), run a Python port of its AppSync templates (ops), publish "
            "without a write (publish) or serve a REST-only field (native). From the "
            "resolver inventory "
            "(scripts/api/inventory_appsync.py). "
            "Regenerate with python3 scripts/api/generate_api_specs.py."
        ),
        "version": SPEC_VERSION,
        "functions": dict(sorted(functions.items())),
        "fields": dict(sorted(routes.items())),
    }


def build_subscription_map(document, schema, manifest: dict) -> dict:
    definitions = _definitions(document)
    subscriptions: dict[str, dict] = {}
    feeds: dict[str, list[str]] = {}
    root = schema.get_type("Subscription")
    declared = set(root.fields)
    unknown = sorted(declared - set(SUBSCRIPTIONS))
    stale = sorted(set(SUBSCRIPTIONS) - declared)
    if unknown:
        raise SpecError(f"subscriptions without a family in generate_api_specs.py: {unknown}")
    if stale:
        raise SpecError(f"SUBSCRIPTIONS names fields the schema does not declare: {stale}")
    for node in definitions["Subscription"].fields:
        name = node.name.value
        mutations: list[str] = []
        for directive in node.directives or []:
            if directive.name.value == "aws_subscribe":
                for argument in directive.arguments:
                    mutations = [value.value for value in argument.value.values]
        if not mutations:
            raise SpecError(f"Subscription.{name} names no mutations")
        field = root.fields[name]
        plan = dict(SUBSCRIPTIONS[name])
        for arg in plan.get("required", []):
            if arg not in field.args:
                raise SpecError(f"Subscription.{name}: required argument {arg} is not declared")
        entry = {
            "args": _args(field.args),
            "returns": type_ref(field.type),
            "mutations": mutations,
            "roles": manifest["fields"][name]["cognito"],
            **plan,
        }
        entry.setdefault("required", [])
        entry.setdefault("match", [])
        subscriptions[name] = entry
        for mutation in mutations:
            feeds.setdefault(mutation, []).append(name)
    mutation_fields = schema.get_type("Mutation").fields
    for mutation in feeds:
        if mutation not in mutation_fields:
            raise SpecError(f"a subscription names mutation {mutation}, which is not declared")
    return {
        "_comment": (
            "GENERATED FILE - do not edit. Every Subscription field, the mutations that "
            "feed it and how lma_realtime checks, filters and journals its messages; "
            "and, per mutation, the subscriptions it feeds. From schema.graphql and "
            "the family table in scripts/api/generate_api_specs.py. Regenerate with "
            "python3 scripts/api/generate_api_specs.py."
        ),
        "version": SPEC_VERSION,
        "not_journaled": list(NOT_JOURNALED_MUTATIONS),
        "subscriptions": dict(sorted(subscriptions.items())),
        "mutations": {name: sorted(fields) for name, fields in sorted(feeds.items())},
    }


def build_all() -> dict[str, dict]:
    document, schema = load_schema()
    matrix = json.loads(ROLE_MATRIX.read_text(encoding="utf-8"))
    rows = inventory_appsync.inventory()
    manifest = build_rbac_manifest(document, matrix)
    return {
        "api_rbac_manifest.json": manifest,
        "api_validation_spec.json": build_validation_spec(schema),
        "api_type_spec.json": build_type_spec(document, schema),
        "api_routes.json": build_routes(schema, rows),
        "subscription_map.json": build_subscription_map(document, schema, manifest),
    }


def gql_schema_copy() -> str:
    """The schema with the prelude graphql-core needs, for ``GQL_SCHEMA_COPY``."""
    return (
        "# Generated by scripts/api/generate_api_specs.py from\n"
        "# lma-ai-stack/source/appsync/schema.graphql. Do not edit.\n"
        + APPSYNC_PRELUDE.lstrip("\n")
        + SCHEMA.read_text(encoding="utf-8")
    )


def dump(spec: dict) -> str:
    return json.dumps(spec, indent=2, sort_keys=False, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="fail (exit 1) on drift")
    args = parser.parse_args(argv)
    try:
        specs = build_all()
        inventory_check = inventory_appsync.main(["--check"]) if args.check else 0
    except (SpecError, inventory_appsync.InventoryError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    drift = [] if inventory_check == 0 else ["appsync_inventory.json"]
    outputs = [(SPECS_DIR / name, dump(spec)) for name, spec in specs.items()]
    outputs.append((GQL_SCHEMA_COPY, gql_schema_copy()))
    for path, rendered in outputs:
        name = path.name
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != rendered:
                drift.append(name)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rendered, encoding="utf-8")
            print(f"Wrote {path.relative_to(REPO)}")
    if args.check:
        if drift:
            print(
                f"DRIFT: {', '.join(drift)} out of date with schema.graphql, role-matrix.json "
                "or the templates.\nRegenerate: python3 scripts/api/inventory_appsync.py && "
                "python3 scripts/api/generate_api_specs.py",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {len(outputs)} specs match their sources")
    return 0


if __name__ == "__main__":
    sys.exit(main())
