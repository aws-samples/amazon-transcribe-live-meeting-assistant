# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Verifying the Cognito ID tokens the REST API and the WebSocket API accept.

The API's Lambda authorizer admits a caller with an ID token of the LMA user
pool, issued to the web UI's app client, as AppSync did with
``AppIdClientRegex``. ``verify_id_token`` checks, with PyJWT:

* the token is a JWS signed with RS256 by a key the pool publishes, of at least
  2048 bits (its JWKS, read once per container and read again when a token
  names a key id the cached set does not hold, at most once a minute, so a
  token naming an unknown key cannot make every request fetch the set again);
* ``iss`` is the pool, ``aud`` one of the allowed app clients, ``exp`` not
  passed and ``iat`` not in the future (both with a 60-second allowance for
  clock differences), and ``token_use`` is ``id``;
* the token names a username and a sub, and exactly one LMA role (``role_of``).

``TokenRejected`` carries a short reason for the authorizer's log. The reason is
never returned to the caller, and the token itself is never logged.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Iterable, Mapping

import jwt

#: The roles of the LMA user pool's groups (the pre token generation trigger
#: puts exactly one of them in ``cognito:groups`` and in ``lma_role``).
ROLES = ("Admin", "User", "Participant")

LEEWAY_SECONDS = 60
MIN_KEY_BITS = 2048
JWKS_REFRESH_SECONDS = 60
JWKS_TIMEOUT_SECONDS = 3


class TokenRejected(Exception):
    """The token is not one the API accepts; ``reason`` is for the log only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Jwks:
    """The pool's RS256 signing keys, by key id.

    ``fetch`` returns the JWKS document (``{"keys": [...]}``); by default it is
    read over HTTPS from ``<issuer>/.well-known/jwks.json``.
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
        for entry in (document or {}).get("keys") or []:
            if not isinstance(entry, dict) or entry.get("kty") != "RSA" or not entry.get("kid"):
                continue
            if entry.get("use") not in (None, "sig") or entry.get("alg") not in (None, "RS256"):
                continue
            try:
                key = jwt.PyJWK(entry, algorithm="RS256").key
            except (jwt.PyJWKError, jwt.InvalidKeyError, ValueError, TypeError):
                continue
            if getattr(key, "key_size", 0) < MIN_KEY_BITS:
                continue
            keys[entry["kid"]] = key
        self._keys = keys
        self._read_at = self._clock()

    def key(self, kid: str) -> Any:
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


_REASONS = (
    (jwt.ExpiredSignatureError, "expired"),
    (jwt.ImmatureSignatureError, "issued in the future"),
    (jwt.InvalidAudienceError, "audience"),
    (jwt.InvalidIssuerError, "issuer"),
    (jwt.InvalidSignatureError, "signature"),
    (jwt.MissingRequiredClaimError, "missing claim"),
    (jwt.InvalidAlgorithmError, "algorithm"),
    (jwt.DecodeError, "malformed"),
)


def verify_id_token(
    token: str,
    *,
    issuer: str,
    client_ids: Iterable[str],
    jwks: Jwks,
) -> dict:
    """The claims of a valid ID token; raises ``TokenRejected``."""
    if not isinstance(token, str) or not token.strip():
        raise TokenRejected("missing")
    token = token.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    allowed = sorted({c for c in client_ids if c})
    if not allowed:
        raise TokenRejected("audience")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.DecodeError as error:
        raise TokenRejected("malformed") from error
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        raise TokenRejected("algorithm")
    key = jwks.key(header["kid"])
    if key is None:
        raise TokenRejected("unknown key")
    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],
            audience=allowed,
            issuer=issuer,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as error:
        for kind, reason in _REASONS:
            if isinstance(error, kind):
                raise TokenRejected(reason) from None
        raise TokenRejected("invalid") from None
    if claims.get("token_use") != "id":
        raise TokenRejected("token use")
    username = claims.get("cognito:username")
    if not isinstance(username, str) or not username or not isinstance(claims.get("sub"), str):
        raise TokenRejected("no username")
    role_of(claims)
    return claims


__all__ = ["Jwks", "ROLES", "TokenRejected", "role_of", "verify_id_token"]
