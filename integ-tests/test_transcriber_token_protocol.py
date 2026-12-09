# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed transcriber accepts tokens offered as WebSocket subprotocols.

See docs/websocket-streaming-api.md, section 4.

Through the stack's CloudFront WebSocket endpoint (``LMAWebsocketEndpoint``), so
that the distribution's origin request policy is exercised as well as the
server:

``test_tokens_offered_as_subprotocols_are_accepted``
    A connection whose URL carries no token, offering ``lma-transcriber`` and the
    test user's tokens as subprotocols, opens; the server answers with
    ``lma-transcriber``; and it answers ``CONSENT_SETTINGS``, which needs an
    authenticated connection.
``test_tokens_in_the_query_string_are_still_accepted``
    The query string form opens and is answered as before, with no subprotocol.
``test_the_synthetic_meeting_client_connects_with_subprotocols``
    The synthetic meeting kit's connection (``scripts/synthetic_meetings/delivery.py``,
    ``open_websocket``) opens on its first attempt, the subprotocols, and is
    answered with ``lma-transcriber``; its query string fallback is not needed.
    The load simulator's WebSocket driver makes the same attempts, and the
    integration probes (``transcriber_auth.py``) offer the same subprotocols.
``test_the_capabilities_document_is_answered_without_a_token``
    ``GET /api/v1/capabilities`` beside the WebSocket path, with no token,
    answers 200 with ``{"tokenProtocol": "lma-transcriber"}``, uncached and
    readable from any origin. The browser extension and the Desktop Capture
    Apps read it before they connect, and put the tokens in the query string
    only after a 401 from it, which is what a transcriber without the route
    answers.
``test_a_refused_connection_leaves_the_capabilities_unchanged``
    A connection that offers a token the transcriber does not accept is refused
    before it opens, as an expired one is, while the capabilities document still
    says the transcriber reads subprotocols. So a refused connection is not a
    sign that the transcriber predates them, and the clients do not treat it as
    one.

Read-only and seconds: ``CONSENT_SETTINGS`` creates no meeting. The first three
tests are opt-in like the other streaming tests: they need a Cognito test user
(``LMA_TEST_USERNAME`` / ``LMA_TEST_PASSWORD`` or ``LMA_TEST_USER_SECRET_ID``)
and pycognito + websockets (integ-tests/requirements.txt), and skip without
them. The last two need only the stack's outputs (and websockets for the
second).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import cognito_test_user
import pytest
import transcriber_auth

SUBPROTOCOL = transcriber_auth.SUBPROTOCOL
KIT_DIR = Path(__file__).resolve().parents[1] / "scripts" / "synthetic_meetings"
TIMEOUT_SECONDS = 20


@pytest.fixture(scope="module")
def target(client) -> dict:
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    try:
        import pycognito  # noqa: F401
        import websockets  # noqa: F401
    except ImportError:
        pytest.skip("pycognito / websockets not installed (pip install -r integ-tests/requirements.txt)")
    from meeting_consent_probe import Stack, tokens_for_test_user

    stack = Stack.find(client.stack_name, client.region)
    _, tokens = tokens_for_test_user(stack)
    return {"endpoint": stack.outputs["LMAWebsocketEndpoint"], "tokens": tokens}


async def _ask_settings(url: str, subprotocols: list[str] | None) -> tuple[str | None, dict | None]:
    import websockets

    kwargs = {"subprotocols": subprotocols} if subprotocols else {}
    async with websockets.connect(url, max_size=None, open_timeout=25, **kwargs) as ws:
        await ws.send(json.dumps({"callEvent": "CONSENT_SETTINGS"}))
        deadline = time.monotonic() + TIMEOUT_SECONDS
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                raw = await asyncio.wait_for(ws.recv(), remaining)
            except TimeoutError:
                break
            if isinstance(raw, str) and json.loads(raw).get("event") == "CONSENT_SETTINGS":
                return ws.subprotocol, json.loads(raw)
        return ws.subprotocol, None


def test_tokens_offered_as_subprotocols_are_accepted(target: dict) -> None:
    tokens = target["tokens"]
    subprotocols = transcriber_auth.token_subprotocols(tokens)
    assert len(subprotocols) == 4  # lma-transcriber, then the access, id and refresh tokens
    assert "?" not in target["endpoint"]
    selected, settings = asyncio.run(_ask_settings(target["endpoint"], subprotocols))
    assert selected == SUBPROTOCOL
    assert settings is not None, "the transcriber did not answer CONSENT_SETTINGS"


def test_tokens_in_the_query_string_are_still_accepted(target: dict) -> None:
    tokens = target["tokens"]
    url = (
        f"{target['endpoint']}?authorization=Bearer%20{tokens['access']}"
        f"&id_token={tokens['id']}&refresh_token={tokens['refresh']}"
    )
    selected, settings = asyncio.run(_ask_settings(url, None))
    assert selected is None
    assert settings is not None, "the transcriber did not answer CONSENT_SETTINGS"


def test_the_synthetic_meeting_client_connects_with_subprotocols(target: dict) -> None:
    import websockets

    if str(KIT_DIR) not in sys.path:
        sys.path.insert(0, str(KIT_DIR))
    import delivery  # pylint: disable=import-outside-toplevel

    attempts: list = []

    def connect(url: str, subprotocols: list[str] | None):
        attempts.append(subprotocols is not None)
        return websockets.connect(url, subprotocols=subprotocols, open_timeout=25)

    async def run() -> str | None:
        ws = await delivery.open_websocket(connect, target["endpoint"], target["tokens"])
        async with ws:
            return ws.subprotocol

    assert asyncio.run(run()) == SUBPROTOCOL
    assert attempts == [True], "the first attempt, with the tokens as subprotocols, did not open"


def _capabilities_url(endpoint: str) -> str:
    """``wss://host/api/v1/ws`` -> ``https://host/api/v1/capabilities``, as the clients derive it."""
    parts = urlsplit(endpoint)
    scheme = {"wss": "https", "ws": "http"}[parts.scheme]
    return urlunsplit((scheme, parts.netloc, parts.path.rsplit("/", 1)[0] + "/capabilities", "", ""))


def _get_capabilities(endpoint: str) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(_capabilities_url(endpoint), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as error:
        return error.code, {k.lower(): v for k, v in error.headers.items()}, error.read()


def test_the_capabilities_document_is_answered_without_a_token(outputs: dict) -> None:
    endpoint = outputs["LMAWebsocketEndpoint"]
    status, headers, body = _get_capabilities(endpoint)
    assert status == 200, f"capabilities answered {status}: {body[:200]!r}"
    assert json.loads(body) == {"tokenProtocol": SUBPROTOCOL}
    assert headers.get("cache-control") == "no-store"
    assert headers.get("access-control-allow-origin") == "*"


def test_a_refused_connection_leaves_the_capabilities_unchanged(outputs: dict) -> None:
    try:
        import websockets
    except ImportError:
        pytest.skip("websockets not installed (pip install -r integ-tests/requirements.txt)")
    endpoint = outputs["LMAWebsocketEndpoint"]
    # A well-formed token the user pool did not sign, as an expired one is refused.
    not_signed = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJub3QtYS11c2VyIn0.c2lnbmF0dXJl"

    async def attempt() -> int | None:
        try:
            async with websockets.connect(
                endpoint,
                subprotocols=transcriber_auth.token_subprotocols({"access": not_signed}),
                open_timeout=25,
            ):
                return None
        except Exception as error:  # noqa: BLE001 (the refusal's class varies by websockets version)
            return getattr(getattr(error, "response", None), "status_code", None) or getattr(
                error, "status_code", None
            )

    refused_with = asyncio.run(attempt())
    assert refused_with == 401, f"expected the upgrade to be refused with 401, got {refused_with!r}"
    status, _, body = _get_capabilities(endpoint)
    assert status == 200 and json.loads(body) == {"tokenProtocol": SUBPROTOCOL}
