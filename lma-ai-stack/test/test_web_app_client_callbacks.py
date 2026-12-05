# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The web app client's sign-in callbacks (no AWS).

The web UI signs in with SRP and needs no callback. The browser extension's
redirect address is fixed by the key in its manifest. The address the
extension's side panel uses when it runs as a web page (``npm start``) is listed
only on a stack deployed with ``EnableBrowserExtensionLocalSignIn=true``, which
defaults to false.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ai_stack_templates import load

REPO_ROOT = Path(__file__).resolve().parents[2]
COGNITO = REPO_ROOT / "lma-cognito-stack" / "deployment" / "lma-cognito-stack.yaml"
MAIN = REPO_ROOT / "lma-main.yaml"
EXTENSION_REDIRECT = "https://bmpfinegchjaiocjnfjfcgeohdiblomp.chromiumapp.org/"
LOCAL_REDIRECT = "http://localhost:3000/"
PARAMETER = "EnableBrowserExtensionLocalSignIn"


@pytest.fixture(scope="module")
def cognito() -> dict:
    return load(COGNITO)


def _callbacks(cognito: dict) -> tuple[list[str], list[str]]:
    """The web app client's callbacks with the parameter true, and with it false."""
    callbacks = cognito["Resources"]["UserPoolClient"]["Properties"]["CallbackURLs"]
    condition, when_true, when_false = callbacks["Fn::If"]
    assert cognito["Conditions"][condition] == {"Fn::Equals": [{"Ref": PARAMETER}, "true"]}
    return when_true, when_false


def test_production_web_app_client_lists_no_loopback_callback(cognito: dict) -> None:
    _, callbacks = _callbacks(cognito)
    assert callbacks == [EXTENSION_REDIRECT]
    assert all(url.startswith("https://") for url in callbacks)


def test_local_sign_in_callback_is_listed_only_when_enabled(cognito: dict) -> None:
    callbacks, _ = _callbacks(cognito)
    assert callbacks == [EXTENSION_REDIRECT, LOCAL_REDIRECT]


def test_local_sign_in_is_off_by_default(cognito: dict) -> None:
    main = load(MAIN)
    for template in (cognito, main):
        parameter = template["Parameters"][PARAMETER]
        assert parameter["Default"] == "false"
        assert parameter["AllowedValues"] == ["true", "false"]
    passed = main["Resources"]["COGNITOSTACK"]["Properties"]["Parameters"][PARAMETER]
    assert passed == {"Ref": PARAMETER}


def test_extension_local_redirect_matches_the_template() -> None:
    oauth = (REPO_ROOT / "lma-browser-extension-stack" / "src" / "lib" / "oauth.ts").read_text()
    assert f"export const LOCAL_REDIRECT_URI = '{LOCAL_REDIRECT}';" in oauth
