# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The transcriber is told which app client's access tokens to admit (no AWS).

The server admits an access token only when it was issued to one of the app
clients named in its ``USERPOOL_CLIENT_IDS`` environment variable, and admits
none when the variable is empty
(lma-websocket-transcriber-stack/source/app/src/utils/jwt-verifier.ts). So the
task definition must set it from the stack's ``UserPoolClientIds`` parameter,
and the main stack must pass the web app client, which the web UI, the browser
extension and the Desktop Capture Apps sign in through.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from ai_stack_templates import load

REPO_ROOT = Path(__file__).resolve().parents[2]
TRANSCRIBER = (
    REPO_ROOT / "lma-websocket-transcriber-stack" / "deployment" / "lma-websocket-transcriber.yaml"
)
MAIN = REPO_ROOT / "lma-main.yaml"


@pytest.fixture(scope="module")
def transcriber() -> dict:
    return load(TRANSCRIBER)


def _environment(transcriber: dict) -> dict:
    task = transcriber["Resources"]["TranscriberWebsocketTaskDef"]["Properties"]
    (container,) = task["ContainerDefinitions"]
    return {item["Name"]: item["Value"] for item in container["Environment"]}


def test_the_task_definition_names_the_admitted_app_clients(transcriber: dict) -> None:
    assert _environment(transcriber)["USERPOOL_CLIENT_IDS"] == {"Ref": "UserPoolClientIds"}


def test_the_app_client_parameter_has_no_default(transcriber: dict) -> None:
    parameter = transcriber["Parameters"]["UserPoolClientIds"]
    assert "Default" not in parameter, (
        "an empty default would leave the transcriber admitting no token"
    )
    pattern = re.compile(parameter["AllowedPattern"])
    assert pattern.match("abc123")
    assert pattern.match("abc123,def456")
    assert not pattern.match("")


def test_the_main_stack_passes_the_web_app_client() -> None:
    stack = load(MAIN)["Resources"]["WEBSOCKETTRANSCRIBERSTACK"]["Properties"]["Parameters"]
    assert stack["UserPoolClientIds"] == {"Fn::GetAtt": "COGNITOSTACK.Outputs.CognitoClientId"}
