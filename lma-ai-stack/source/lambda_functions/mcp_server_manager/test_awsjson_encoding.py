#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every AWSJSON value this Lambda returns reaches the client encoded once.

An AWSJSON field arrives at the client as one JSON string, which the SDK and the
UI parse once into the object. The REST dispatcher passes the handler's result
through (``api_routes.json``: ``error_passthrough``) and its projection carries
each AWSJSON value as JSON text, serializing a value that is not a string.

So a handler returns an AWSJSON value as an object or a list. These tests run
the real handler for every field served by this Lambda whose result holds an
AWSJSON value, carry its return value as JSON, and parse each value once as a
client does: the result must be the object, not text. A new field of that
kind fails ``test_every_awsjson_field_of_this_lambda_is_evaluated`` until it has
a case here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple

import mcp_library
import pytest
from graphql import (
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    build_ast_schema,
    get_named_type,
    parse,
)

# resolved: no DNS, since an import resolves each OAuth token URL's host.
from test_mcp_library import (  # pylint: disable=unused-import
    ADMIN,
    IAM,
    RECORDS,
    FakeTable,
    _export,
    _run,
    resolved,  # noqa: F401
)

AI_STACK = Path(__file__).resolve().parents[3]
SCHEMA = AI_STACK / "source" / "api" / "schema.graphql"
ROUTES = (
    AI_STACK
    / "source"
    / "lambda_layers"
    / "configuration_layer"
    / "lma_api"
    / "specs"
    / "api_routes.json"
)
FUNCTION = "MCPServerManagerFunction"

# The AWS scalars and auth directives the schema uses, so graphql-core can
# build the schema. Nothing about the schema's own types is changed.
PRELUDE = """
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

# The response template every resolver of this data source uses: any AppSync
# error first, then the handler's result as JSON.
SCHEMA_OBJECT = build_ast_schema(parse(PRELUDE + SCHEMA.read_text(encoding="utf-8")))


def _holds_awsjson(graphql_type: Any, seen: Tuple[str, ...] = ()) -> bool:
    named = get_named_type(graphql_type)
    if isinstance(named, GraphQLScalarType):
        return named.name == "AWSJSON"
    if isinstance(named, GraphQLObjectType) and named.name not in seen:
        return any(
            _holds_awsjson(field.type, seen + (named.name,)) for field in named.fields.values()
        )
    return False


def _awsjson_values(graphql_type: Any, value: Any) -> Iterator[Any]:
    """Every value in ``value`` at a position the schema types AWSJSON."""
    if value is None:
        return
    if isinstance(graphql_type, GraphQLNonNull):
        yield from _awsjson_values(graphql_type.of_type, value)
    elif isinstance(graphql_type, GraphQLList):
        for item in value:
            yield from _awsjson_values(graphql_type.of_type, item)
    elif isinstance(graphql_type, GraphQLScalarType):
        if graphql_type.name == "AWSJSON":
            yield value
    elif isinstance(graphql_type, GraphQLObjectType):
        for name, field in graphql_type.fields.items():
            if name in value:
                yield from _awsjson_values(field.type, value[name])


def _resolvers() -> Dict[Tuple[str, str], str]:
    """(type, field) -> how the REST dispatcher shapes the result, for this
    Lambda's fields (``api_routes.json``)."""
    fields = json.loads(ROUTES.read_text(encoding="utf-8"))["fields"]
    return {
        (route["type"], name): route.get("response", "")
        for name, route in fields.items()
        if route.get("route") == "lambda" and route.get("function") == FUNCTION
    }


RESOLVERS = _resolvers()


def _imported_table() -> FakeTable:
    """A table holding two imported servers that still wait for their credentials."""
    table = FakeTable([])
    # AppSync hands an AWSJSON argument to the request template as a parsed map,
    # so the handler receives the library as an object.
    result = _run(table, "importMCPServerLibrary", ADMIN, library=_export([RECORDS[2], RECORDS[5]]))
    assert result["Success"], result
    assert all(server["CredentialsRequired"] for server in result["Servers"])
    return table


def _export_case() -> Any:
    return _run(FakeTable(RECORDS), "exportMCPServerLibrary", IAM)


def _list_case() -> Any:
    return _run(_imported_table(), "listInstalledMCPServers", ADMIN)


def _get_case() -> Any:
    table = _imported_table()
    server_id = next(iter(table.items))
    return _run(table, "getMCPServer", ADMIN, serverId=server_id)


#: A handler run per field, each one returning at least one AWSJSON value.
CASES: Dict[Tuple[str, str], Callable[[], Any]] = {
    ("Query", "exportMCPServerLibrary"): _export_case,
    ("Query", "listInstalledMCPServers"): _list_case,
    ("Query", "getMCPServer"): _get_case,
}


def _as_the_client_reads_it(field: Tuple[str, str], result: Any) -> List[Any]:
    """The AWSJSON values of ``result`` as a client has them after one JSON parse."""
    # The dispatcher sends the handler's result as JSON; it is read back here.
    value = json.loads(json.dumps(result))
    graphql_type = SCHEMA_OBJECT.type_map[field[0]].fields[field[1]].type
    # Each AWSJSON value is carried as JSON; the client parses it once.
    return [json.loads(json.dumps(item)) for item in _awsjson_values(graphql_type, value)]


def test_every_awsjson_field_of_this_lambda_is_evaluated() -> None:
    holding = {
        field
        for field in RESOLVERS
        if _holds_awsjson(SCHEMA_OBJECT.type_map[field[0]].fields[field[1]].type)
    }
    assert holding, "found no field of this Lambda holding AWSJSON; the parser is broken"
    assert holding == set(CASES), (
        "add a case to CASES for each field of this Lambda whose result holds AWSJSON"
    )


@pytest.mark.parametrize("field", list(CASES), ids=lambda field: ".".join(field))
def test_the_dispatcher_passes_the_result_through(field: Tuple[str, str]) -> None:
    # The model above holds for a result passed through unchanged; another
    # response shape needs its own case.
    assert RESOLVERS[field] == "error_passthrough", RESOLVERS[field]


@pytest.mark.parametrize("field", list(CASES), ids=lambda field: ".".join(field))
def test_each_awsjson_value_reaches_the_client_as_an_object(field: Tuple[str, str]) -> None:
    values = _as_the_client_reads_it(field, CASES[field]())
    assert values, f"the {field[1]} case returned no AWSJSON value to check"
    for value in values:
        assert isinstance(value, (dict, list)), (
            f"{field[1]}: one parse gave {type(value).__name__} {str(value)[:60]!r}; "
            "return the object from the handler, not its JSON text"
        )


def test_the_exported_library_is_the_document_after_one_parse() -> None:
    (document,) = _as_the_client_reads_it(("Query", "exportMCPServerLibrary"), _export_case())
    assert document["kind"] == mcp_library.LIBRARY_KIND
    assert len(document["servers"]) == len(RECORDS)


def test_the_imported_settings_are_the_settings_after_one_parse() -> None:
    settings = _as_the_client_reads_it(("Query", "listInstalledMCPServers"), _list_case())
    by_type = {entry["authType"]: entry for entry in settings}
    assert by_type["custom_headers"]["headers"] == {"X-API-Key": "", "X-Team": ""}
    assert by_type["oauth_client_credentials"]["oauth"]["clientId"] == "client-id-123"
