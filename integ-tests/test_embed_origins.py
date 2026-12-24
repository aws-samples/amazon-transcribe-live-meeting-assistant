# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed web UI serves the stack's AllowedEmbedOrigins.

The embeddable components exchange postMessage messages only with the web UI's
own origin and the origins of AllowedEmbedOrigins; the embed's allowedOrigins
query parameter can only choose among them (src/hooks/embed-message-origin.js,
unit-tested in embed-message-origin.test.jsx). The list reaches the UI in the
runtime-config.json the stack writes next to it at deployment, as
VITE_ALLOWED_EMBED_ORIGINS, so only a deployed stack shows that what it serves
carries the stack's current value.

Read-only, seconds:

``test_served_runtime_config_carries_the_embed_origins``
    The runtime-config.json the web UI serves has VITE_ALLOWED_EMBED_ORIGINS
    equal to the stack's AllowedEmbedOrigins parameter, empty included.

It does not drive an embed in a browser.

    AWS_PROFILE=default python -m pytest integ-tests/test_embed_origins.py --stack-name <stack>
"""

from __future__ import annotations

import json
import urllib.request

import pytest

TIMEOUT = 30


def _get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as response:  # nosec B310 - https stack endpoint
        return response.read().decode("utf-8", errors="replace")


@pytest.fixture(scope="module")
def cloudformation(client):
    return client.session.client("cloudformation", region_name=client.region)


@pytest.fixture(scope="module")
def embed_origins(client, cloudformation) -> str:
    stack = cloudformation.describe_stacks(StackName=client.stack_name)["Stacks"][0]
    return next(
        (
            p.get("ParameterValue", "")
            for p in stack.get("Parameters", [])
            if p["ParameterKey"] == "AllowedEmbedOrigins"
        ),
        "",
    )


def test_served_runtime_config_carries_the_embed_origins(outputs, embed_origins) -> None:
    web_url = (outputs.get("ApplicationCloudfrontEndpoint") or outputs.get("CloudfrontEndpoint") or "").rstrip("/")
    assert web_url, "stack has no ApplicationCloudfrontEndpoint output"
    body = _get(web_url + "/runtime-config.json")
    try:
        config = json.loads(body)
    except ValueError:
        pytest.fail(f"the web UI serves no runtime-config.json (got: {body[:200]!r})")
    assert config.get("VITE_ALLOWED_EMBED_ORIGINS") == embed_origins, (
        "the served runtime-config.json does not hold the stack's AllowedEmbedOrigins"
    )
