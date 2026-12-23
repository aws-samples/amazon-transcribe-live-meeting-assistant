# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The web UI receives the deployment's AllowedEmbedOrigins (no AWS).

The embeddable components exchange postMessage messages only with the web UI's
own origin and the origins of the stack parameter AllowedEmbedOrigins, which the
UI reads as VITE_ALLOWED_EMBED_ORIGINS (src/hooks/embed-message-origin.js) from
the runtime-config.json the WebUIDeployment custom resource writes. The custom
resource's RuntimeConfig must name the parameter, so a stack update that changes
only the parameter writes the new list. LocalUITestingEnv carries it for a
local build.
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


def _runtime_config() -> dict:
    return flattened()["Resources"]["WebUIDeployment"]["Properties"]["RuntimeConfig"]


def test_ui_runtime_config_carries_the_embed_origins() -> None:
    assert _runtime_config()["VITE_ALLOWED_EMBED_ORIGINS"] == {"Ref": "AllowedEmbedOrigins"}
    assert "runtimeEnv.VITE_ALLOWED_EMBED_ORIGINS" in UI_HOOK.read_text(encoding="utf-8")


def test_local_ui_env_carries_the_embed_origins() -> None:
    value = flattened()["Outputs"]["LocalUITestingEnv"]["Value"]
    text = value["Fn::Sub"][0] if isinstance(value["Fn::Sub"], list) else value["Fn::Sub"]
    assert "VITE_ALLOWED_EMBED_ORIGINS=${AllowedEmbedOrigins}" in text.split()


TOKEN_VERIFY = UI_HOOK.with_name("embed-token-verify.js")


def test_ui_runtime_config_carries_the_partition_url_suffix() -> None:
    """Token mode builds the Cognito endpoint and issuer with the partition's suffix."""
    assert _runtime_config()["VITE_AWS_URL_SUFFIX"] == {"Ref": "AWS::URLSuffix"}
    source = TOKEN_VERIFY.read_text(encoding="utf-8")
    assert "runtimeEnv.VITE_AWS_URL_SUFFIX" in source
    assert ".amazonaws.com/" not in source
    value = flattened()["Outputs"]["LocalUITestingEnv"]["Value"]
    text = value["Fn::Sub"][0] if isinstance(value["Fn::Sub"], list) else value["Fn::Sub"]
    assert "VITE_AWS_URL_SUFFIX=${AWS::URLSuffix}" in text.split()
