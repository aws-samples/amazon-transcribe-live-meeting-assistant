# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The upload driver uses the meeting id the backend returns.

``createUploadMeeting`` makes every upload's id itself, so the driver sends no
``callId`` and reports the one in the answer. No AWS and no network: aiohttp
is replaced by a fake that records the GraphQL request and answers it.
"""

from __future__ import annotations

import asyncio
import re
import sys
import types

from lma_load.drivers import upload_driver
from lma_load.stack_info import LMAStackInfo

RUN_ID = "lt-20260510T131456-abc123"
SERVER_ID = "loadtest-lt-20260510T131456-abc123-upload-00007-20260510T131500-1a2b3c4d"


class _Response:
    def __init__(self, body=None, status=200):
        self.body = body
        self.status = status

    async def json(self, content_type=None):  # aiohttp's signature
        return self.body

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


def _fake_aiohttp(sent: list) -> types.ModuleType:
    class ClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def post(self, url, headers, json):  # noqa: A002 - aiohttp's name
            sent.append((url, json))
            value = {
                "callId": SERVER_ID,
                "uploadUrl": "https://bucket.example/put",
                "contentType": "audio/wav",
            }
            if "/op/" in url:  # the REST API answers the field's value
                return _Response(value)
            return _Response({"data": {"createUploadMeeting": value}})

        def put(self, url, data, headers):
            return _Response(status=200)

    module = types.ModuleType("aiohttp")
    module.ClientSession = ClientSession
    return module


def _upload(stack):
    return asyncio.run(
        upload_driver._upload_one(
            idx=7,
            stack=stack,
            wav_bytes=b"RIFF",
            jwt_id="token",
            run_id=RUN_ID,
            agent_label="user@example.com",
        )
    )


def test_an_upload_reports_the_meeting_id_the_backend_made(monkeypatch) -> None:
    sent: list = []
    monkeypatch.setitem(sys.modules, "aiohttp", _fake_aiohttp(sent))
    stack = LMAStackInfo("s", "us-east-1", api_base_url="https://r.execute-api.us-east-1.amazonaws.com/prod")
    result = _upload(stack)
    [(url, request)] = sent
    assert url == "https://r.execute-api.us-east-1.amazonaws.com/prod/op/createUploadMeeting"
    assert "callId" not in request["arguments"]["input"]
    assert result == {**result, "callId": SERVER_ID, "status": "ok"}


def test_an_older_stack_is_called_through_appsync(monkeypatch) -> None:
    sent: list = []
    monkeypatch.setitem(sys.modules, "aiohttp", _fake_aiohttp(sent))
    stack = LMAStackInfo("s", "us-east-1", appsync_graphql_url="https://appsync.example/graphql")
    result = _upload(stack)
    [(url, request)] = sent
    assert url == "https://appsync.example/graphql"
    assert "callId" not in request["variables"]["input"]
    assert result == {**result, "callId": SERVER_ID, "status": "ok"}


def test_the_upload_topic_starts_the_backends_id_with_the_run_marker() -> None:
    """The backend's id begins with the topic's slug (upload_meeting_initiator
    _slugify), and `lma-load cleanup` matches pending uploads by
    ``loadtest-<run-id>-``."""
    topic = upload_driver.upload_topic(RUN_ID, 7)
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", topic).strip("-_.")[:64]
    assert slug.startswith(f"loadtest-{RUN_ID}-")
