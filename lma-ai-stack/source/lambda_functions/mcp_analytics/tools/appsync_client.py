# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""One GraphQL request to the LMA API, signed with this function's IAM role.

Sent through the configuration layer's ``lma_api_client`` (the REST API's IAM
route unless ``LMA_API_TRANSPORT`` says otherwise), for every tool that calls
the API. The
API treats the role as a backend caller, so the tool making the request checks
the MCP caller's access first (tools/access.py).
"""

from typing import Any, Dict, Optional

import lma_api_client  # configuration layer

TIMEOUT_SECONDS = 30


def execute(query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The whole response, ``{"data": ..., "errors": [...]}``; ValueError when
    the client is not configured."""
    try:
        return lma_api_client.execute(query, variables or {}, timeout=TIMEOUT_SECONDS)
    except lma_api_client.LmaApiError as error:
        raise ValueError(error.message) from error


def graphql(query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The `data` of the response; the first error's message is raised as ValueError."""
    result = execute(query, variables)
    if result.get("errors"):
        raise ValueError(result["errors"][0].get("message") or "The request failed")
    return result.get("data") or {}
