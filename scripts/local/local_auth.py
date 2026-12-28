# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How the local API server checks who is calling.

``POST /op/{field}`` and ``GET /ws`` take an ID token, checked by the API's own
authorizer (``api_authorizer``) with one of two key sets:

* ``cognito`` (the default): the user pool's published keys, so the token is
  one Cognito issued to a real sign-in, exactly as on a deployed stack.
* ``dev`` (``LMA_LOCAL_AUTH=dev``): a key generated on this machine and kept in
  ``~/.lma-local/dev-signing-key.pem`` (mode 0600), and tokens minted with it
  by ``api_server.py token``. For trying the API with no user pool at all. The
  server accepts it only on loopback, only when every AWS endpoint it uses is
  local, and prints a banner saying so.

``POST /iam/op/{field}`` takes a SigV4 signature (service ``execute-api``),
recomputed here with the server's own AWS credentials, which in local mode
are the AWS Emulator's keys for this run: a backend function the server runs,
or a script with the same credentials, is admitted; a request signed with any
other key, unsigned, or signed more than five minutes ago is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

DEV_ISSUER = "https://lma-local.invalid/dev"
DEV_CLIENT_ID = "lma-local-dev"
DEV_KEY_ID = "lma-local-dev-1"
DEV_TOKEN_SECONDS = 3600
SIGV4_MAX_SKEW_SECONDS = 300
ROLES = ("Admin", "User", "Participant")


def default_key_path() -> Path:
    return (
        Path(os.environ.get("LMA_LOCAL_HOME") or Path.home() / ".lma-local") / "dev-signing-key.pem"
    )


# ── dev tokens ──────────────────────────────────────────────────────────────


def load_or_create_dev_key(path: Path | None = None) -> Any:
    """The dev signing key (an RSA private key), created with mode 0600 on first use."""
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: PLC0415

    path = path or default_key_path()
    if path.exists():
        if path.stat().st_mode & 0o077:
            raise PermissionError(f"{path} must be readable by its owner only (chmod 600)")
        return serialization.load_pem_private_key(path.read_bytes(), password=None)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(pem)
    return key


def dev_jwks_document(private_key: Any) -> dict:
    """The JWKS document of the dev key's public half."""
    import jwt  # noqa: PLC0415

    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": DEV_KEY_ID, "use": "sig", "alg": "RS256"})
    return {"keys": [jwk]}


def mint_dev_token(
    private_key: Any,
    username: str,
    role: str,
    *,
    email: str | None = None,
    seconds: int = DEV_TOKEN_SECONDS,
    now: float | None = None,
) -> str:
    """An ID token shaped as Cognito's (``cognito:username``, ``cognito:groups``,
    ``token_use: id``), signed with the dev key."""
    import jwt  # noqa: PLC0415

    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    if not username or not isinstance(username, str):
        raise ValueError("a username is needed")
    issued = int(now if now is not None else time.time())
    claims = {
        "iss": DEV_ISSUER,
        "aud": DEV_CLIENT_ID,
        "sub": str(uuid.uuid5(uuid.NAMESPACE_URL, f"lma-local:{username}")),
        "cognito:username": username,
        "cognito:groups": [role],
        "token_use": "id",
        "iat": issued,
        "auth_time": issued,
        "exp": issued + seconds,
    }
    if email:
        claims["email"] = email
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": DEV_KEY_ID})


# ── SigV4 on the IAM route ──────────────────────────────────────────────────


def _authorization(service: str) -> re.Pattern:
    return re.compile(
        r"AWS4-HMAC-SHA256\s+Credential=(?P<key>[^/,\s]+)/(?P<date>\d{8})/(?P<region>[^/,\s]+)"
        + "/"
        + re.escape(service)
        + r"/aws4_request,\s*SignedHeaders=(?P<signed>[a-z0-9;-]+),\s*"
        r"Signature=(?P<signature>[0-9a-f]{64})"
    )


_AUTHORIZATION = _authorization("execute-api")


class SignatureRejected(Exception):
    """The request is not signed with the server's credentials; ``reason`` is for the log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def verify_sigv4(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    credentials: Any,
    now: float | None = None,
    service: str = "execute-api",
) -> str:
    """The access key id a request was signed with, if its SigV4 signature is
    the one ``credentials`` produce for it; raises ``SignatureRejected``.

    ``url`` is the URL as the client addressed it (scheme, the ``Host`` header,
    path and query); ``headers`` the request's headers. ``service`` is the
    service the request is signed for: ``execute-api`` (the IAM route),
    ``lambda`` or ``s3`` (the local deployment's backend endpoints). For ``s3``
    the payload hash the request declares must be the body's.
    """
    from botocore.auth import S3SigV4Auth, SigV4Auth  # noqa: PLC0415
    from botocore.awsrequest import AWSRequest  # noqa: PLC0415
    from botocore.credentials import ReadOnlyCredentials  # noqa: PLC0415

    if credentials is None:
        raise SignatureRejected("no server credentials")
    lowered = {str(k).lower(): v for k, v in headers.items()}
    pattern = _AUTHORIZATION if service == "execute-api" else _authorization(service)
    match = pattern.fullmatch((lowered.get("authorization") or "").strip())
    if not match:
        raise SignatureRejected("not signed")
    if not hmac.compare_digest(match["key"], credentials.access_key):
        raise SignatureRejected("unknown key")
    signed = match["signed"].split(";")
    if "host" not in signed or "x-amz-date" not in signed:
        raise SignatureRejected("host or date not signed")
    amz_date = lowered.get("x-amz-date") or ""
    try:
        when = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise SignatureRejected("bad date") from None
    current = time.time() if now is None else now
    if abs(when.timestamp() - current) > SIGV4_MAX_SKEW_SECONDS or amz_date[:8] != match["date"]:
        raise SignatureRejected("stale")
    token = getattr(credentials, "token", None)
    if token and not hmac.compare_digest(lowered.get("x-amz-security-token") or "", token):
        raise SignatureRejected("session token")
    missing = [name for name in signed if name != "host" and name not in lowered]
    if missing:
        raise SignatureRejected("signed header missing")
    request = AWSRequest(
        method=method,
        url=url,
        data=body,
        headers={name: lowered[name] for name in signed if name != "host"},
    )
    request.context["timestamp"] = amz_date
    if service == "s3":
        declared = lowered.get("x-amz-content-sha256") or ""
        if "x-amz-content-sha256" not in signed or not hmac.compare_digest(
            declared, hashlib.sha256(body or b"").hexdigest()
        ):
            raise SignatureRejected("payload hash")
    signer = (S3SigV4Auth if service == "s3" else SigV4Auth)(
        ReadOnlyCredentials(credentials.access_key, credentials.secret_key, token),
        service,
        match["region"],
    )
    canonical = signer.canonical_request(request)
    expected = signer.signature(signer.string_to_sign(request, canonical), request)
    if not hmac.compare_digest(expected, match["signature"]):
        raise SignatureRejected("signature")
    return match["key"]


__all__ = [
    "DEV_CLIENT_ID",
    "DEV_ISSUER",
    "SignatureRejected",
    "default_key_path",
    "dev_jwks_document",
    "load_or_create_dev_key",
    "mint_dev_token",
    "verify_sigv4",
]
