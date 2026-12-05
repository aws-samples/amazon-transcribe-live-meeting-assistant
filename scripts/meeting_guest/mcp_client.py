#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A small client for a stack's MCP API key endpoint, for ``run_takes.py``.

The key file is JSON with the endpoint (the stack's ``MCPServerApiKeyEndpoint``
output) and a personal API key made on the MCP Servers Configuration page::

    {"endpoint": "<the MCPServerApiKeyEndpoint output>", "keyValue": "<key>"}

Keep it outside the repository, readable only by you. The key is sent as a
Bearer header and never printed. From the command line::

    mcp_client.py --key-file ~/.lma/mcp-api-key.json list
    mcp_client.py --key-file ~/.lma/mcp-api-key.json call list_meetings '{"limit": 5}'
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

TIMEOUT_S = 90


class McpError(RuntimeError):
    """The endpoint answered with an error, or with something that is not a tool result."""


def load_key_file(path: Path) -> tuple[str, str]:
    """``(endpoint, key)`` from a key file; the endpoint must be HTTPS."""
    data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    endpoint, key = data.get("endpoint"), data.get("keyValue")
    if not isinstance(endpoint, str) or not isinstance(key, str) or not endpoint or not key:
        raise ValueError(f"{path}: needs string fields 'endpoint' and 'keyValue'")
    if urlparse(endpoint).scheme != "https":
        raise ValueError(f"{path}: the endpoint must be an https:// URL")
    return endpoint, key


def _post(endpoint: str, key: str, body: bytes) -> dict[str, Any]:
    if urlparse(endpoint).scheme != "https":
        raise ValueError("the endpoint must be an https:// URL")
    request = urllib.request.Request(  # noqa: S310 (the scheme is https, checked above)
        endpoint,
        body,
        {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        # nosec B310: the URL's scheme is checked to be https above.
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # nosec B310
            return json.load(response)
    except urllib.error.HTTPError as err:
        raise McpError(f"HTTP {err.code}: {err.read().decode('utf-8', 'replace')[:300]}") from err


def tool_result(answer: dict[str, Any]) -> Any:
    """The JSON a ``tools/call`` answer carries (its first text part), or McpError."""
    if "error" in answer:
        raise McpError(json.dumps(answer["error"])[:500])
    result = answer.get("result") or {}
    texts = [
        p.get("text", "") for p in result.get("content") or [] if p.get("type", "text") == "text"
    ]
    if not texts:
        raise McpError(f"no content in the answer: {json.dumps(answer)[:300]}")
    text = "\n".join(texts)
    if result.get("isError"):
        raise McpError(text[:500])
    try:
        return json.loads(text)
    except ValueError:
        return text


class McpClient:
    """Calls tools on one MCP API key endpoint."""

    def __init__(
        self,
        endpoint: str,
        key: str,
        post: Optional[Callable[[str, str, bytes], dict[str, Any]]] = None,
    ):
        self.endpoint = endpoint
        self._key = key
        self._post = post or _post
        self._id = 0

    @classmethod
    def from_key_file(cls, path: Path) -> "McpClient":
        return cls(*load_key_file(path))

    def __repr__(self) -> str:  # never the key
        return f"McpClient({self.endpoint!r})"

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        return self._post(self.endpoint, self._key, json.dumps(body).encode("utf-8"))

    def call(self, tool: str, arguments: Optional[dict[str, Any]] = None) -> Any:
        """A tool's answer, parsed from JSON when it is JSON."""
        return tool_result(self.rpc("tools/call", {"name": tool, "arguments": arguments or {}}))

    def tools(self) -> list[str]:
        answer = self.rpc("tools/list", {})
        return [t["name"] for t in (answer.get("result") or {}).get("tools", [])]


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--key-file", type=Path, required=True)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list the endpoint's tools")
    p = sub.add_parser("call", help="call one tool")
    p.add_argument("tool")
    p.add_argument("arguments", nargs="?", default="{}", help="JSON object")
    args = parser.parse_args(argv)
    client = McpClient.from_key_file(args.key_file)
    if args.cmd == "list":
        print("\n".join(client.tools()))
        return 0
    try:
        print(json.dumps(client.call(args.tool, json.loads(args.arguments)), indent=1))
    except McpError as err:
        print(err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
