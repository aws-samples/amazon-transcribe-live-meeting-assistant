# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""What the appsync_utils gql clients need when the LMA API is not AppSync.

``AppsyncAioGqlClient`` and ``AppsyncRequestsGqlClient`` keep their
interfaces whatever ``LMA_API_TRANSPORT`` says. With ``appsync`` (the default)
they are the gql clients they always were, on gql's own AIOHTTP and requests
transports. With ``rest`` or ``inprocess`` they are given
``lma_api_client.gql_transport``'s transports instead, and the schema the gql
DSL builds its documents from is read from ``schema.graphql`` beside this
module (the AppSync schema, written there by
``scripts/api/generate_api_specs.py``), since the REST API answers no
introspection query.
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Dict

from lma_api_client.gql_transport import LmaApiAsyncTransport, LmaApiSyncTransport

__all__ = ["LmaApiAsyncTransport", "LmaApiSyncTransport", "gql_client_arguments", "schema_sdl"]

SCHEMA_PATH = Path(__file__).with_name("schema.graphql")


@functools.lru_cache(maxsize=1)
def schema_sdl() -> str:
    """The AppSync schema with the scalars and directives AppSync declares itself."""
    return SCHEMA_PATH.read_text(encoding="utf-8")


def gql_client_arguments(kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """The gql ``Client`` arguments for a non-AppSync transport: the schema from
    ``schema.graphql`` in place of fetching it by introspection."""
    arguments = dict(kwargs)
    if arguments.pop("fetch_schema_from_transport", False) and arguments.get("schema") is None:
        arguments["schema"] = schema_sdl()
    return arguments
