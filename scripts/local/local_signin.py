# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Sign-in for the single user of a local deployment.

A local deployment has no Amazon Cognito user pool. It has one user, an
Admin, who signs in with a password: the one in ``LMA_LOCAL_PASSWORD``, or
else one generated on first start and kept in the deployment's state
directory, readable by its owner only (``lma-local password`` prints it).
The server that checks it runs in the deployment's ``lma`` container. Inside
that container it listens on all of the container's addresses, which is what
a published port reaches, and it refuses to do so outside a container; the
port is published on ``127.0.0.1`` only, and the server answers only requests
that name it as ``127.0.0.1:<port>`` or ``localhost:<port>``.

A successful sign-in returns an ID token and an access token shaped as
Cognito's (the claims the API's authorizer, the web UI and the transcriber
read), signed with an RSA key generated on first start and kept beside the
password, plus a refresh token. Tokens last an hour; the refresh token, held
in this server's memory, gets new ones for up to a week, until the server
restarts or the user signs out.

The public half of the key is written to ``jwks.json`` in the public
directory (``publish_jwks``; the state directory when none is given), where
the transcriber reads it to check the access tokens it is
given.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ISSUER = "https://lma-local.invalid/local-user"
CLIENT_ID = "lma-local-ui"
KEY_ID = "lma-local-1"
TOKEN_SECONDS = 3600
REFRESH_SECONDS = 7 * 24 * 3600
DEFAULT_USERNAME = "admin"
#: Failed sign-ins allowed before each further attempt waits LOCKOUT_SECONDS.
MAX_FAILURES = 5
LOCKOUT_SECONDS = 30


class SignInRefused(Exception):
    """Wrong password or refresh token, or too many failures; ``reason`` is for the user."""

    def __init__(self, reason: str, status: int = 401) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def load_or_create_password(state: Path, environ=os.environ) -> str:
    """``LMA_LOCAL_PASSWORD``, else the stored password, else a new one."""
    given = (environ.get("LMA_LOCAL_PASSWORD") or "").strip()
    if given:
        if len(given) < 8:
            raise ValueError("LMA_LOCAL_PASSWORD must be at least 8 characters")
        return given
    path = state / "sign-in-password"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    password = secrets.token_urlsafe(18)
    _write_private(path, (password + "\n").encode("utf-8"))
    return password


def load_or_create_key(state: Path) -> Any:
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: PLC0415

    path = state / "signing-key.pem"
    if path.exists():
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    _write_private(
        path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    return key


def jwks_document(private_key: Any) -> dict:
    import jwt  # noqa: PLC0415

    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": KEY_ID, "use": "sig", "alg": "RS256"})
    return {"keys": [jwk]}


class LocalSignIn:
    """The local user's sign-in (see the module docstring)."""

    def __init__(
        self,
        state: Path,
        *,
        username: str = DEFAULT_USERNAME,
        email: str = "",
        environ=os.environ,
        clock=time.time,
    ) -> None:
        self.state = Path(state)
        self.username = username
        self.email = email or f"{username}@localhost"
        self.password = load_or_create_password(self.state, environ)
        self.key = load_or_create_key(self.state)
        self.jwks = jwks_document(self.key)
        self.sub = str(uuid.uuid5(uuid.NAMESPACE_URL, f"lma-local-user:{username}"))
        self.clock = clock
        self._refresh: dict = {}
        self._failures = 0
        self._locked_until = 0.0
        self._lock = threading.Lock()

    def publish_jwks(self, directory: Path | None = None) -> Path:
        """Write ``jwks.json`` (public keys only) for the transcriber, in
        ``directory`` (the state directory when not given)."""
        directory = Path(directory or self.state)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "jwks.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.jwks), encoding="utf-8")
        temporary.chmod(0o644)
        temporary.replace(path)
        return path

    def _claims(self, token_use: str, now: int) -> dict:
        claims = {
            "iss": ISSUER,
            "sub": self.sub,
            "cognito:groups": ["Admin"],
            "token_use": token_use,
            "auth_time": now,
            "iat": now,
            "exp": now + TOKEN_SECONDS,
            "jti": str(uuid.uuid4()),
        }
        if token_use == "id":
            claims.update(
                {
                    "aud": CLIENT_ID,
                    "cognito:username": self.username,
                    "email": self.email,
                    "email_verified": True,
                }
            )
        else:
            claims.update(
                {
                    "client_id": CLIENT_ID,
                    "username": self.username,
                    "scope": "aws.cognito.signin.user.admin",
                }
            )
        return claims

    def tokens(self) -> dict:
        import jwt  # noqa: PLC0415

        now = int(self.clock())
        headers = {"kid": KEY_ID}
        return {
            "idToken": jwt.encode(self._claims("id", now), self.key, "RS256", headers=headers),
            "accessToken": jwt.encode(
                self._claims("access", now), self.key, "RS256", headers=headers
            ),
            "expiresIn": TOKEN_SECONDS,
            "username": self.username,
        }

    def _new_refresh_token(self) -> str:
        now = self.clock()
        for expired in [t for t, expiry in self._refresh.items() if expiry < now]:
            del self._refresh[expired]
        token = secrets.token_urlsafe(32)
        self._refresh[token] = self.clock() + REFRESH_SECONDS
        return token

    def sign_in(self, username: str, password: str) -> dict:
        with self._lock:
            now = self.clock()
            if now < self._locked_until:
                raise SignInRefused(
                    f"Too many failed sign-ins. Try again in {int(self._locked_until - now) + 1} seconds.",
                    status=429,
                )
            right_user = hmac.compare_digest(
                (username or "").strip().lower(), self.username.lower()
            )
            right_password = hmac.compare_digest(
                (password or "").encode("utf-8"), self.password.encode("utf-8")
            )
            if not (right_user and right_password):
                self._failures += 1
                if self._failures >= MAX_FAILURES:
                    self._locked_until = now + LOCKOUT_SECONDS
                raise SignInRefused("Incorrect username or password.")
            self._failures = 0
            answer = self.tokens()
            answer["refreshToken"] = self._new_refresh_token()
            return answer

    def refresh(self, refresh_token: str) -> dict:
        with self._lock:
            expiry = self._refresh.get(refresh_token or "")
            if expiry is None or expiry < self.clock():
                self._refresh.pop(refresh_token or "", None)
                raise SignInRefused("The session has ended. Sign in again.")
            return self.tokens()

    def sign_out(self, refresh_token: str) -> None:
        with self._lock:
            self._refresh.pop(refresh_token or "", None)


__all__ = [
    "CLIENT_ID",
    "ISSUER",
    "KEY_ID",
    "LocalSignIn",
    "SignInRefused",
    "jwks_document",
    "load_or_create_key",
    "load_or_create_password",
]
