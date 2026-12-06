# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The deployed web app client's sign-in callbacks and the hosted UI's answers.

``test_web_app_client_lists_the_local_callback_only_when_enabled``
    The web app client (``CognitoUserPoolClientId``) lists ``http://localhost:3000/``
    as a callback only when the stack was deployed with
    ``EnableBrowserExtensionLocalSignIn=true``, and otherwise lists no ``http://``
    address.
``test_hosted_ui_offers_sign_in_for_a_pkce_request_from_the_extension``
    An authorization request as the browser extension makes it, with its
    redirect address and an S256 code challenge, is answered with the sign-in
    page.
``test_hosted_ui_refuses_the_local_redirect_unless_enabled``
    The same request with the local redirect address is not answered with the
    sign-in page, unless the stack enables it.

The hosted UI is addressed as the served extension addresses it, by the
``cognitoDomain`` of the ``lma_config.json`` in ``ChromeExtensionDownloadUrl``.

Read-only, seconds, and no test user: nothing signs in. Needs only the stack's
outputs, its extension download and permission to describe its app client.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import pytest

EXTENSION_REDIRECT = "https://bmpfinegchjaiocjnfjfcgeohdiblomp.chromiumapp.org/"
LOCAL_REDIRECT = "http://localhost:3000/"
PARAMETER = "EnableBrowserExtensionLocalSignIn"


def served_hosted_ui(download_url: str) -> str:
    """The hosted UI address the served extension signs in at: ``cognitoDomain`` in its ``lma_config.json``.

    This is the address the extension itself uses, whether the user pool has a
    prefix domain or a custom one.
    """
    with urllib.request.urlopen(download_url, timeout=60) as response:  # noqa: S310 - the stack's own https URL
        data = response.read()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        assert "lma_config.json" in names, f"no lma_config.json at the root of {download_url}"
        config = json.loads(archive.read("lma_config.json"))
    assert config.get("cognitoDomain"), f"no cognitoDomain in the lma_config.json of {download_url}"
    return config["cognitoDomain"].rstrip("/")


@pytest.fixture(scope="module")
def web_client(client, outputs) -> dict:
    cognito = client.session.client("cognito-idp")
    pool_id = outputs["CognitoUserPoolTokenIssuerUrl"].rstrip("/").rsplit("/", 1)[1]
    app_client = cognito.describe_user_pool_client(UserPoolId=pool_id, ClientId=outputs["CognitoUserPoolClientId"])
    stack = client.session.client("cloudformation").describe_stacks(StackName=client.stack_name)["Stacks"][0]
    parameters = {p["ParameterKey"]: p.get("ParameterValue") for p in stack.get("Parameters", [])}
    return {
        "client": app_client["UserPoolClient"],
        "hosted_ui": served_hosted_ui(outputs["ChromeExtensionDownloadUrl"]),
        "local_enabled": parameters.get(PARAMETER) == "true",
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


def _authorize(web_client: dict, redirect_uri: str) -> tuple[int, str]:
    """(status, Location) of a PKCE authorization request, without following the redirect."""
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": web_client["client"]["ClientId"],
            "redirect_uri": redirect_uri,
            "scope": "email openid profile",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(f"{web_client['hosted_ui']}/oauth2/authorize?{query}", timeout=20) as response:
            return response.status, response.headers.get("Location") or ""
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Location") or ""


def _offers_sign_in(status: int, location: str) -> bool:
    return status in (301, 302, 303) and urllib.parse.urlsplit(location).path.rstrip("/") == "/login"


def test_web_app_client_lists_the_local_callback_only_when_enabled(web_client: dict) -> None:
    callbacks = web_client["client"].get("CallbackURLs", [])
    assert EXTENSION_REDIRECT in callbacks
    if web_client["local_enabled"]:
        assert LOCAL_REDIRECT in callbacks
    else:
        assert [url for url in callbacks if url.startswith("http://")] == [], callbacks


def test_hosted_ui_offers_sign_in_for_a_pkce_request_from_the_extension(web_client: dict) -> None:
    status, location = _authorize(web_client, EXTENSION_REDIRECT)
    assert _offers_sign_in(status, location), f"HTTP {status}, Location {location[:200]!r}"


def test_hosted_ui_refuses_the_local_redirect_unless_enabled(web_client: dict) -> None:
    status, location = _authorize(web_client, LOCAL_REDIRECT)
    if web_client["local_enabled"]:
        assert _offers_sign_in(status, location), f"HTTP {status}, Location {location[:200]!r}"
    else:
        assert not _offers_sign_in(status, location), f"HTTP {status}, Location {location[:200]!r}"
