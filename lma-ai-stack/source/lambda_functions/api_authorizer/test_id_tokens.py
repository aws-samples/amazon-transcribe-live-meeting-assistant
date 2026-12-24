# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of id_tokens: the ID token checks of the API's authorizer (no AWS).

Tokens are signed here with RSA keys the test makes, the way Cognito signs them
(RS256 under a ``kid`` the key set publishes), and altered or self-made ones are
built to be refused.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("api_authorizer_id_tokens", HERE / "id_tokens.py")
tokens = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = tokens
_spec.loader.exec_module(tokens)

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TEST"
CLIENT = "webclient"

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SHORT_KEY = rsa.generate_private_key(public_exponent=65537, key_size=1024)


def jwk(key, kid="k1", **extra) -> dict:
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {**public, "kid": kid, **extra}


def claims(**overrides) -> dict:
    now = int(time.time())
    base = {
        "sub": "sub-1",
        "iss": ISSUER,
        "aud": CLIENT,
        "token_use": "id",
        "cognito:username": "owner@example.com",
        "cognito:groups": ["User"],
        "lma_role": "User",
        "iat": now - 10,
        "exp": now + 3600,
        "email": "owner@example.com",
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def token(body: dict | None = None, *, key=KEY, kid="k1") -> str:
    return jwt.encode(
        body if body is not None else claims(), key, algorithm="RS256", headers={"kid": kid}
    )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Fetch:
    def __init__(self, *keys) -> None:
        self.keys = list(keys)
        self.calls = 0

    def __call__(self, url: str) -> dict:
        assert url == ISSUER + "/.well-known/jwks.json"
        self.calls += 1
        return {"keys": self.keys}


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def verify(value: str, fetch=None, client_ids=(CLIENT,)) -> dict:
    jwks = tokens.Jwks(ISSUER, fetch or Fetch(jwk(KEY)), clock=Clock())
    return tokens.verify_id_token(value, issuer=ISSUER, client_ids=client_ids, jwks=jwks)


def test_a_token_signed_by_the_pool_for_the_web_client_is_accepted() -> None:
    assert verify(token())["cognito:username"] == "owner@example.com"
    assert verify("Bearer " + token())["sub"] == "sub-1"


@pytest.mark.parametrize(
    ("body", "key", "kid", "reason"),
    [
        (claims(iss="https://cognito-idp.us-east-1.amazonaws.com/other"), KEY, "k1", "issuer"),
        (claims(aud="mcp-client"), KEY, "k1", "audience"),
        (claims(token_use="access"), KEY, "k1", "token use"),
        (claims(exp=int(time.time()) - 120), KEY, "k1", "expired"),
        (claims(iat=int(time.time()) + 600), KEY, "k1", "issued in the future"),
        (claims(exp=None), KEY, "k1", "missing claim"),
        (claims(sub=None), KEY, "k1", "missing claim"),
        (claims(**{"cognito:username": None}), KEY, "k1", "no username"),
        (claims(**{"cognito:groups": [], "lma_role": None}), KEY, "k1", "no single role"),
        (claims(), OTHER_KEY, "k1", "signature"),
        (claims(), KEY, "unknown", "unknown key"),
    ],
)
def test_a_token_failing_any_check_is_refused(body, key, kid, reason) -> None:
    with pytest.raises(tokens.TokenRejected) as refused:
        verify(token(body, key=key, kid=kid))
    assert refused.value.reason == reason


@pytest.mark.parametrize("value", ["a.b", "", "not a token", "a.b.c"])
def test_a_malformed_token_is_refused(value) -> None:
    with pytest.raises(tokens.TokenRejected):
        verify(value)


def test_a_token_with_its_payload_changed_after_signing_is_refused() -> None:
    header, _, signature = token().split(".")
    forged = _b64(json.dumps(claims(**{"cognito:groups": ["Admin"], "lma_role": "Admin"})).encode())
    with pytest.raises(tokens.TokenRejected, match="signature"):
        verify(f"{header}.{forged}.{signature}")


@pytest.mark.parametrize("alg", ["none", "HS256"])
def test_a_token_naming_another_algorithm_is_refused(alg) -> None:
    header = _b64(json.dumps({"alg": alg, "kid": "k1"}).encode())
    payload = _b64(json.dumps(claims()).encode())
    with pytest.raises(tokens.TokenRejected, match="algorithm"):
        verify(f"{header}.{payload}.")


def test_the_audience_must_be_one_of_the_allowed_clients_and_some_must_be_allowed() -> None:
    with pytest.raises(tokens.TokenRejected, match="audience"):
        verify(token(), client_ids=())
    assert verify(token(claims(aud="second")), client_ids=(CLIENT, "second"))


def test_a_short_key_in_the_key_set_is_not_used() -> None:
    with pytest.raises(tokens.TokenRejected, match="unknown key"):
        verify(token(key=SHORT_KEY), fetch=Fetch(jwk(SHORT_KEY)))


def test_a_key_marked_for_another_use_is_not_used() -> None:
    with pytest.raises(tokens.TokenRejected, match="unknown key"):
        verify(token(), fetch=Fetch(jwk(KEY, use="enc")))


def test_the_key_set_is_read_again_for_a_new_key_but_at_most_once_a_minute() -> None:
    fetch, clock = Fetch(jwk(KEY)), Clock()
    jwks = tokens.Jwks(ISSUER, fetch, clock=clock)

    def check(value: str) -> None:
        tokens.verify_id_token(value, issuer=ISSUER, client_ids=(CLIENT,), jwks=jwks)

    check(token())
    assert fetch.calls == 1
    fetch.keys.append(jwk(OTHER_KEY, kid="k2"))
    with pytest.raises(tokens.TokenRejected):
        check(token(key=OTHER_KEY, kid="k2"))  # within the minute: not read again
    assert fetch.calls == 1
    clock.now += tokens.JWKS_REFRESH_SECONDS
    check(token(key=OTHER_KEY, kid="k2"))
    assert fetch.calls == 2
    for _ in range(5):
        with pytest.raises(tokens.TokenRejected):
            check(token(kid="k9"))
    assert fetch.calls == 2


@pytest.mark.parametrize(
    ("groups", "named", "role"),
    [
        (["Admin"], "Admin", "Admin"),
        (["Participant"], None, "Participant"),
        (["User", "us-east-1_X_Google"], "User", "User"),
        (["Admin", "User"], "User", "User"),
    ],
)
def test_the_role_is_the_tokens_one_lma_role(groups, named, role) -> None:
    assert tokens.role_of({"cognito:groups": groups, "lma_role": named}) == role


@pytest.mark.parametrize(
    ("groups", "named"),
    [([], None), (["Admin", "User"], None), (["User"], "Admin"), (["Viewer"], "Viewer")],
)
def test_a_token_without_exactly_one_role_it_holds_is_refused(groups, named) -> None:
    with pytest.raises(tokens.TokenRejected):
        tokens.role_of({"cognito:groups": groups, "lma_role": named})


def test_the_key_set_is_read_over_https_only() -> None:
    with pytest.raises(tokens.TokenRejected):
        tokens._https_json("http://example.com/jwks.json")
