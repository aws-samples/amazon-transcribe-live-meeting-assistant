# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The web UI is built with the deployment's AllowedEmbedOrigins (no AWS).

The embeddable components exchange postMessage messages only with the web UI's
own origin and the origins of the stack parameter AllowedEmbedOrigins, which the
UI reads as VITE_ALLOWED_EMBED_ORIGINS (src/hooks/embed-message-origin.js). The
value is fixed when the UI is built, so the build project must receive the
parameter, and the custom resource that runs the build must name it, or a stack
update that changes only the parameter would keep serving a UI built with the
old list. LocalUITestingEnv carries it for a local build.
"""

from __future__ import annotations

from pathlib import Path

from ai_stack_templates import flattened

UI_HOOK = (
    Path(__file__).resolve().parents[1]
    / "source"
    / "ui"
    / "src"
    / "hooks"
    / "embed-message-origin.js"
)


def test_ui_build_receives_the_embed_origins() -> None:
    resources = flattened()["Resources"]
    variables = resources["LMAUICodeBuildProject"]["Properties"]["Environment"][
        "EnvironmentVariables"
    ]
    by_name = {v["Name"]: v["Value"] for v in variables}
    assert by_name["VITE_ALLOWED_EMBED_ORIGINS"] == {"Ref": "AllowedEmbedOrigins"}
    assert "import.meta.env.VITE_ALLOWED_EMBED_ORIGINS" in UI_HOOK.read_text(encoding="utf-8")


def test_changing_embed_origins_rebuilds_the_ui() -> None:
    run = flattened()["Resources"]["CodeBuildRun"]["Properties"]
    assert run["AllowedEmbedOrigins"] == {"Ref": "AllowedEmbedOrigins"}


def test_local_ui_env_carries_the_embed_origins() -> None:
    value = flattened()["Outputs"]["LocalUITestingEnv"]["Value"]
    text = value["Fn::Sub"][0] if isinstance(value["Fn::Sub"], list) else value["Fn::Sub"]
    assert "VITE_ALLOWED_EMBED_ORIGINS=${AllowedEmbedOrigins}" in text.split()


TOKEN_VERIFY = UI_HOOK.with_name("embed-token-verify.js")


def test_ui_build_receives_the_partition_url_suffix() -> None:
    """Token mode builds the Cognito endpoint and issuer with the partition's suffix."""
    resources = flattened()["Resources"]
    variables = resources["LMAUICodeBuildProject"]["Properties"]["Environment"][
        "EnvironmentVariables"
    ]
    by_name = {v["Name"]: v["Value"] for v in variables}
    assert by_name["VITE_AWS_URL_SUFFIX"] == {"Ref": "AWS::URLSuffix"}
    source = TOKEN_VERIFY.read_text(encoding="utf-8")
    assert "import.meta.env.VITE_AWS_URL_SUFFIX" in source
    assert ".amazonaws.com/" not in source
    value = flattened()["Outputs"]["LocalUITestingEnv"]["Value"]
    text = value["Fn::Sub"][0] if isinstance(value["Fn::Sub"], list) else value["Fn::Sub"]
    assert "VITE_AWS_URL_SUFFIX=${AWS::URLSuffix}" in text.split()
