# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Verifying the Cognito ID tokens the REST API and the WebSocket API accept.

The API's Lambda authorizer (``api_authorizer``) admits a caller with an ID
token of the LMA user pool, issued to the web UI's app client, as AppSync did
with ``AppIdClientRegex``. ``verify_id_token`` checks, in order:

* the token is a JWS signed with RS256 by a key the pool publishes (its JWKS,
  read once per container and read again when a token names a key id the
  cached set does not hold, at most once a minute);
* ``iss`` is the pool, ``token_use`` is ``id`` and ``aud`` is one of the
  allowed app clients;
* ``exp`` has not passed (with a 60-second allowance for clock differences),
  and ``iat`` is not in the future beyond the same allowance;
* the token names exactly one LMA role (``role_of``).

The RSA signature is checked here with the standard library (PKCS #1 v1.5 with
SHA-256 is one modular exponentiation and a byte comparison), so the
authorizer needs no third-party package; keys shorter than 2048 bits are
refused.

``TokenRejected`` carries a short reason for the authorizer's log. The reason
is never returned to the caller, and the token itself is never logged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from typing import Any, Callable, Iterable, Mapping

#: The roles of the LMA user pool's groups (the pre token generation trigger
#: puts exactly one of them in ``cognito:groups`` and in ``lma_role``).
ROLES = ("Admin", "User", "Participant")

LEEWAY_SECONDS = 60
MIN_KEY_BITS = 2048
JWKS_REFRESH_SECONDS = 60
JWKS_TIMEOUT_SECONDS = 3

#: DER prefix of a SHA-256 DigestInfo (RFC 8017 section 9.2, note 1).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class TokenRejected(Exception):
    """The token is not one the API accepts; ``reason`` is for the log only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _b64url(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise TokenRejected("malformed")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as error:
        raise TokenRejected("malformed") from error


def _json_part(text: str) -> dict:
    try:
        value = json.loads(_b64url(text))
    except ValueError as error:
        raise TokenRejected("malformed") from error
    if not isinstance(value, dict):
        raise TokenRejected("malformed")
    return value


def _int_of(b64: str) -> int:
    return int.from_bytes(_b64url(b64), "big")


def rsa_sha256_verify(modulus: int, exponent: int, message: bytes, signature: bytes) -> bool:
    """Whether ``signature`` is an RSASSA-PKCS1-v1_5 SHA-256 signature of
    ``message`` by the public key (``modulus``, ``exponent``)."""
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    value = int.from_bytes(signature, "big")
    if value >= modulus:
        return False
    encoded = pow(value, exponent, modulus).to_bytes(size, "big")
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    padding = size - len(digest_info) - 3
    if padding < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding + b"\x00" + digest_info
    return hmac.compare_digest(encoded, expected)


class Jwks:
    """The pool's signing keys, by key id.

    ``fetch`` returns the JWKS document (``{"keys": [...]}``); by default it is
    read over HTTPS from ``<issuer>/.well-known/jwks.json``. A key id the cached
    set does not hold triggers one more read, at most once every
    ``JWKS_REFRESH_SECONDS``, so a token naming an unknown key cannot make every
    request fetch the set again.
    """

    def __init__(
        self,
        issuer: str,
        fetch: Callable[[str], Mapping[str, Any]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.url = issuer.rstrip("/") + "/.well-known/jwks.json"
        self._fetch = fetch or _https_json
        self._clock = clock
        self._keys: dict = {}
        self._read_at: float | None = None
        self._lock = threading.Lock()

    def _load(self) -> None:
        document = self._fetch(self.url)
        keys = {}
        for key in (document or {}).get("keys") or []:
            if not isinstance(key, dict) or key.get("kty") != "RSA" or not key.get("kid"):
                continue
            if key.get("use") not in (None, "sig") or key.get("alg") not in (None, "RS256"):
                continue
            try:
                modulus, exponent = _int_of(key["n"]), _int_of(key["e"])
            except (KeyError, TokenRejected):
                continue
            if modulus.bit_length() < MIN_KEY_BITS or exponent < 3:
                continue
            keys[key["kid"]] = (modulus, exponent)
        self._keys = keys
        self._read_at = self._clock()

    def key(self, kid: str) -> tuple | None:
        with self._lock:
            if self._read_at is None:
                self._load()
            found = self._keys.get(kid)
            if found is None and self._clock() - (self._read_at or 0) >= JWKS_REFRESH_SECONDS:
                self._load()
                found = self._keys.get(kid)
            return found


def _https_json(url: str) -> Mapping[str, Any]:
    if not url.startswith("https://"):
        raise TokenRejected("jwks url is not https")
    import urllib.request  # noqa: PLC0415

    with urllib.request.urlopen(url, timeout=JWKS_TIMEOUT_SECONDS) as answer:  # nosec B310 - https only, checked above
        return json.loads(answer.read().decode("utf-8"))


def role_of(claims: Mapping[str, Any]) -> str:
    """The caller's one LMA role: ``lma_role`` when the token has one (it must
    be one of the token's groups), otherwise the only role among the groups. A
    token with no role, with several and no ``lma_role``, or with an
    ``lma_role`` its groups do not hold, is refused."""
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.replace("[", "").replace("]", "").split(",")]
    roles = [g for g in groups if g in ROLES]
    named = claims.get("lma_role")
    if named in ROLES:
        if named in roles:
            return named
        raise TokenRejected("role not in groups")
    if len(set(roles)) == 1:
        return roles[0]
    raise TokenRejected("no single role")


def verify_id_token(
    token: str,
    *,
    issuer: str,
    client_ids: Iterable[str],
    jwks: Jwks,
    now: float | None = None,
) -> dict:
    """The claims of a valid ID token; raises ``TokenRejected``."""
    if not isinstance(token, str):
        raise TokenRejected("missing")
    token = token.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenRejected("malformed")
    header = _json_part(parts[0])
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        raise TokenRejected("algorithm")
    key = jwks.key(header["kid"])
    if key is None:
        raise TokenRejected("unknown key")
    signed = f"{parts[0]}.{parts[1]}".encode("ascii")
    if not rsa_sha256_verify(key[0], key[1], signed, _b64url(parts[2])):
        raise TokenRejected("signature")
    claims = _json_part(parts[1])
    now = time.time() if now is None else now
    if claims.get("iss") != issuer:
        raise TokenRejected("issuer")
    if claims.get("token_use") != "id":
        raise TokenRejected("token use")
    allowed = {c for c in client_ids if c}
    if not allowed or claims.get("aud") not in allowed:
        raise TokenRejected("audience")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or exp + LEEWAY_SECONDS < now:
        raise TokenRejected("expired")
    if not isinstance(iat, (int, float)) or iat - LEEWAY_SECONDS > now:
        raise TokenRejected("issued in the future")
    username = claims.get("cognito:username")
    if not isinstance(username, str) or not username or not isinstance(claims.get("sub"), str):
        raise TokenRejected("no username")
    role_of(claims)
    return claims


__all__ = ["Jwks", "ROLES", "TokenRejected", "role_of", "rsa_sha256_verify", "verify_id_token"]
