# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""How the WebSocket driver passes the Cognito tokens to the transcriber (no network)."""

from __future__ import annotations

import asyncio
import urllib.parse

import pytest

from lma_load.drivers import ws_streaming_driver as driver

ACCESS = "eyJh.YWNj.c2ln"
ID = "eyJh.aWQ.c2ln"


def test_tokens_are_offered_as_subprotocols_on_a_url_without_them():
    attempts = driver.connection_attempts("wss://x/api/v1/ws", ACCESS, ID)
    assert attempts[0] == (
        "wss://x/api/v1/ws",
        ["lma-transcriber", f"lma-transcriber.access-token.{ACCESS}", f"lma-transcriber.id-token.{ID}"],
    )
    url, protocols = attempts[1]
    assert protocols is None
    assert urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["authorization"] == [f"Bearer {ACCESS}"]
    assert len(attempts) == 2


def test_a_missing_id_token_is_not_offered():
    assert driver.token_subprotocols(ACCESS, None) == ["lma-transcriber", f"lma-transcriber.access-token.{ACCESS}"]


def test_a_token_that_is_not_a_subprotocol_value_uses_only_the_query_string():
    assert driver.token_subprotocols(ACCESS, "has space") is None
    assert driver.token_subprotocols("", ID) is None
    attempts = driver.connection_attempts("wss://x", ACCESS, "has space")
    assert [protocols for _, protocols in attempts] == [None]


class Refused(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"server rejected WebSocket connection: HTTP {status}")

        class Response:
            status_code = status

        self.response = Response()


def test_a_401_to_the_subprotocols_is_retried_with_the_query_string():
    calls: list = []

    async def connect(url, subprotocols=None, **kwargs):
        calls.append((url, subprotocols, kwargs))
        if subprotocols:
            raise Refused(401)
        return "socket"

    opened = asyncio.run(driver.open_transcriber(connect, "wss://x", ACCESS, ID, max_size=None))
    assert opened == "socket"
    assert [(u, p) for u, p, _ in calls] == driver.connection_attempts("wss://x", ACCESS, ID)
    assert all(kwargs == {"max_size": None} for _, _, kwargs in calls)


@pytest.mark.parametrize("error", [Refused(403), Refused(429), TimeoutError(), OSError("unreachable")])
def test_other_connect_errors_are_raised_without_a_retry(error):
    calls: list = []

    async def connect(url, subprotocols=None, **kwargs):
        calls.append(url)
        raise error

    with pytest.raises(type(error)):
        asyncio.run(driver.open_transcriber(connect, "wss://x", ACCESS, ID))
    assert calls == ["wss://x"]


def test_redaction_removes_raw_and_url_encoded_tokens():
    url = driver.query_url("wss://x", "a+b/c=", ID)
    text = driver.redact_tokens(f"bad URI {url} and a.b {ID}", "a+b/c=", ID)
    assert "a+b/c=" not in text
    assert urllib.parse.quote_plus("a+b/c=") not in text
    assert ID not in text
    assert text.count("[REDACTED]") == 3
