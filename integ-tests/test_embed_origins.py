# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed web UI is built with the stack's AllowedEmbedOrigins.

The embeddable components exchange postMessage messages only with the web UI's
own origin and the origins of AllowedEmbedOrigins; the embed's allowedOrigins
query parameter can only choose among them (src/hooks/embed-message-origin.js,
unit-tested in embed-message-origin.test.jsx). The list reaches the UI when it is
built, as VITE_ALLOWED_EMBED_ORIGINS, so only a deployed stack shows that the
build it serves was made with the stack's current value.

Read-only, seconds:

``test_ui_build_project_carries_the_embed_origins``
    The stack's web UI build project has VITE_ALLOWED_EMBED_ORIGINS equal to the
    stack's AllowedEmbedOrigins parameter.
``test_served_ui_is_built_with_the_embed_origins``
    With the parameter set, the entry script the web UI serves contains its
    value. With it empty (the default) there is no value to look for, and the
    test skips as an ``optional_feature``, which the scheduled run's
    ``--no-skips`` leaves a skip.

Neither drives an embed in a browser.

    AWS_PROFILE=default python -m pytest integ-tests/test_embed_origins.py --stack-name <stack>
"""

from __future__ import annotations

import re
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


def test_ui_build_project_carries_the_embed_origins(client, cloudformation, embed_origins) -> None:
    ai_stack = cloudformation.describe_stack_resource(
        StackName=client.stack_name, LogicalResourceId="AISTACK"
    )["StackResourceDetail"]["PhysicalResourceId"]
    project = cloudformation.describe_stack_resource(
        StackName=ai_stack, LogicalResourceId="LMAUICodeBuildProject"
    )["StackResourceDetail"]["PhysicalResourceId"]
    codebuild = client.session.client("codebuild", region_name=client.region)
    variables = codebuild.batch_get_projects(names=[project])["projects"][0]["environment"][
        "environmentVariables"
    ]
    by_name = {v["name"]: v.get("value", "") for v in variables}
    assert "VITE_ALLOWED_EMBED_ORIGINS" in by_name, (
        "the web UI build project has no VITE_ALLOWED_EMBED_ORIGINS; the UI is built without the"
        " stack's embed origins"
    )
    assert by_name["VITE_ALLOWED_EMBED_ORIGINS"] == embed_origins


def test_served_ui_is_built_with_the_embed_origins(outputs, embed_origins, request) -> None:
    if not embed_origins:
        # Embedding is off by default, so this skip is not a gap in the run:
        # optional_feature keeps it a skip under --no-skips (conftest.py).
        request.node.add_marker(pytest.mark.optional_feature)
        pytest.skip("AllowedEmbedOrigins is empty, so the served UI holds no list to look for")
    web_url = (outputs.get("ApplicationCloudfrontEndpoint") or outputs.get("CloudfrontEndpoint") or "").rstrip("/")
    assert web_url, "stack has no ApplicationCloudfrontEndpoint output"
    index = _get(web_url + "/")
    scripts = re.findall(r'<script[^>]+type="module"[^>]+src="(/assets/[^"]+\.js)"', index)
    assert scripts, f"the web UI's index.html names no entry script: {index[:300]}"
    assert any(embed_origins in _get(web_url + src) for src in scripts), (
        f"the entry script the web UI serves does not hold AllowedEmbedOrigins ({embed_origins});"
        " the UI was built before the parameter took its current value"
    )
