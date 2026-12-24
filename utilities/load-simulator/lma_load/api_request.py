# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A signed-in user's LMA API request, as the web UI sends it.

``user_request`` posts one GraphQL document with a Cognito ID token to the
stack's REST API (``POST <ApiBaseUrl>/op/<field>`` with the field's
arguments, the web UI's transport), and answers in the GraphQL response shape
(``{"data": {field: value}}`` or ``{"errors": [...]}``), so a driver reads
it as it reads the documents it sends.
"""

from __future__ import annotations

from typing import Any

from lma_sdk._core.graphql_document import parse_root_field, select


def api_url(stack) -> str | None:
    """Where a user's requests go: the REST API's base URL (None without one)."""
    return (getattr(stack, "api_base_url", None) or "").rstrip("/") or None


async def user_request(session, stack, document: str, variables: dict | None, id_token: str) -> dict:
    """One document as the user; the response in the GraphQL shape (never raises for a status)."""
    headers = {"authorization": id_token, "content-type": "application/json"}
    rest = api_url(stack)
    if not rest:
        return {
            "errors": [
                {
                    "errorType": "Configuration",
                    "message": "The stack has no ApiBaseUrl output: it predates the LMA REST API",
                }
            ]
        }
    root = parse_root_field(document, variables or {})
    async with session.post(f"{rest}/op/{root.name}", headers=headers, json={"arguments": root.arguments}) as resp:
        status = resp.status
        body: Any = await resp.json(content_type=None)
    if 200 <= status < 300:
        return {"data": {root.name: select(body, root.selections)}}
    errors = body.get("errors") if isinstance(body, dict) else None
    if errors:
        return {"data": {root.name: None}, "errors": errors}
    message = body.get("message") if isinstance(body, dict) else None
    return {"errors": [{"errorType": f"HTTP{status}", "message": str(message or f"HTTP {status}")}]}
