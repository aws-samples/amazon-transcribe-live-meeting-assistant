# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of lma_api.tokens: the ID token checks of the API's authorizer.

No AWS and no third-party package: the signing key is an RSA key generated
here from a seeded generator (so no key material is kept in the repository),
and tokens are signed with it the way Cognito signs them (RS256). Where the
``cryptography`` package is installed, a token it signs is verified too.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random

import pytest

from lma_api import tokens

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TEST"
CLIENT = "webclient"
NOW = 1_800_000_000


def _probably_prime(n: int, rng: random.Random) -> bool:
    if n < 4:
        return n in (2, 3)
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d, r = d // 2, r + 1
    for _ in range(24):
        x = pow(rng.randrange(2, n - 2), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int, rng: random.Random) -> int:
    while True:
        candidate = rng.getrandbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _probably_prime(candidate, rng):
            return candidate


def _key(seed: int, bits: int = 2048) -> tuple[int, int, int]:
    rng = random.Random(seed)  # nosec B311 - test key generation, not for real use
    e = 65537
    while True:
        p, q = _prime(bits // 2, rng), _prime(bits // 2, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e and (p * q).bit_length() == bits:
            return p * q, e, pow(e, -1, phi)


KEY = _key(1)
OTHER_KEY = _key(2)
SHORT_KEY = _key(3, bits=1024)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _int_b64(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def _sign(message: bytes, key: tuple) -> bytes:
    n, _, d = key
    size = (n.bit_length() + 7) // 8
    info = (
        bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
    )
    encoded = b"\x00\x01" + b"\xff" * (size - len(info) - 3) + b"\x00" + info
    return pow(int.from_bytes(encoded, "big"), d, n).to_bytes(size, "big")


def claims(**overrides) -> dict:
    base = {
        "sub": "sub-1",
        "iss": ISSUER,
        "aud": CLIENT,
        "token_use": "id",
        "cognito:username": "owner@example.com",
        "cognito:groups": ["User"],
        "lma_role": "User",
        "iat": NOW - 10,
        "exp": NOW + 3600,
        "email": "owner@example.com",
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


def token(body: dict | None = None, *, key=KEY, kid="k1", alg="RS256") -> str:
    header = _b64(json.dumps({"alg": alg, "kid": kid}).encode())
    payload = _b64(json.dumps(body if body is not None else claims()).encode())
    signed = f"{header}.{payload}".encode()
    return f"{header}.{payload}.{_b64(_sign(signed, key))}"


def jwk(key, kid="k1", **extra) -> dict:
    return {"kty": "RSA", "kid": kid, "n": _int_b64(key[0]), "e": _int_b64(key[1]), **extra}


class Fetch:
    def __init__(self, *keys) -> None:
        self.keys = list(keys)
        self.calls = 0

    def __call__(self, url: str) -> dict:
        assert url == ISSUER + "/.well-known/jwks.json"
        self.calls += 1
        return {"keys": self.keys}


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def verify(value: str, fetch=None, now=NOW, client_ids=(CLIENT,)) -> dict:
    jwks = tokens.Jwks(ISSUER, fetch or Fetch(jwk(KEY)), clock=Clock())
    return tokens.verify_id_token(value, issuer=ISSUER, client_ids=client_ids, jwks=jwks, now=now)


def test_a_token_signed_by_the_pool_for_the_web_client_is_accepted() -> None:
    assert verify(token())["cognito:username"] == "owner@example.com"
    assert verify("Bearer " + token())["sub"] == "sub-1"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (token(claims(iss="https://cognito-idp.us-east-1.amazonaws.com/other")), "issuer"),
        (token(claims(aud="mcp-client")), "audience"),
        (token(claims(token_use="access")), "token use"),
        (token(claims(exp=NOW - 61)), "expired"),
        (token(claims(iat=NOW + 120)), "issued in the future"),
        (token(claims(exp=None)), "expired"),
        (token(claims(**{"cognito:username": None})), "no username"),
        (token(claims(**{"cognito:groups": [], "lma_role": None})), "no single role"),
        (token(key=OTHER_KEY), "signature"),
        (token(kid="unknown"), "unknown key"),
        (token(alg="HS256"), "algorithm"),
        (token(alg="none"), "algorithm"),
        ("a.b", "malformed"),
        ("", "malformed"),
    ],
)
def test_a_token_failing_any_check_is_refused(value: str, reason: str) -> None:
    with pytest.raises(tokens.TokenRejected) as refused:
        verify(value)
    assert refused.value.reason == reason


def test_a_token_with_its_payload_changed_after_signing_is_refused() -> None:
    header, _, signature = token().split(".")
    forged = _b64(json.dumps(claims(**{"cognito:groups": ["Admin"], "lma_role": "Admin"})).encode())
    with pytest.raises(tokens.TokenRejected, match="signature"):
        verify(f"{header}.{forged}.{signature}")


def test_an_unsigned_token_is_refused() -> None:
    header = _b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
    payload = _b64(json.dumps(claims()).encode())
    with pytest.raises(tokens.TokenRejected):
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
    fetch = Fetch(jwk(KEY))
    clock = Clock()
    jwks = tokens.Jwks(ISSUER, fetch, clock=clock)

    def check(value: str) -> None:
        tokens.verify_id_token(value, issuer=ISSUER, client_ids=(CLIENT,), jwks=jwks, now=NOW)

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


def test_a_token_signed_by_the_cryptography_package_is_accepted() -> None:
    crypto = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    from cryptography.hazmat.primitives import hashes  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import padding  # noqa: PLC0415

    private = crypto.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.public_key().public_numbers()
    header = _b64(json.dumps({"alg": "RS256", "kid": "c1"}).encode())
    payload = _b64(json.dumps(claims()).encode())
    signature = private.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    value = f"{header}.{payload}.{_b64(signature)}"
    key = {"kty": "RSA", "kid": "c1", "n": _int_b64(numbers.n), "e": _int_b64(numbers.e)}
    assert verify(value, fetch=Fetch(key))["sub"] == "sub-1"
