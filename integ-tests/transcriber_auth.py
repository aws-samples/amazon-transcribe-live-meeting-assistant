# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How the integration probes pass Cognito tokens to the WebSocket transcriber.

The probes offer the tokens as WebSocket subprotocols, the form the LMA clients
use (docs/websocket-streaming-api.md, section 4), so the upgrade URL carries no
token. ``test_transcriber_token_protocol.py`` tests the query string form, which
the transcriber still accepts, and ``security_access_probe.py`` sends
deliberately malformed ``authorization`` query values. No fallback to the query
string here: the probes run against a stack built from this code, so a refused
subprotocol connection is a failure to report, not one to work around.
"""

from __future__ import annotations

from typing import Any, Mapping

TOKEN_PROTOCOL = "lma-transcriber"


def token_subprotocols(tokens: Mapping[str, str]) -> list[str]:
    """``lma-transcriber`` and one subprotocol per token present (access, id, refresh)."""
    protocols = [TOKEN_PROTOCOL, f"{TOKEN_PROTOCOL}.access-token.{tokens['access']}"]
    for kind in ("id", "refresh"):
        if tokens.get(kind):
            protocols.append(f"{TOKEN_PROTOCOL}.{kind}-token.{tokens[kind]}")
    return protocols


def connect(endpoint: str, tokens: Mapping[str, str], **kwargs: Any):
    """``websockets.connect`` to ``endpoint`` with the tokens offered as subprotocols."""
    import websockets  # pylint: disable=import-outside-toplevel

    return websockets.connect(endpoint, subprotocols=token_subprotocols(tokens), **kwargs)
