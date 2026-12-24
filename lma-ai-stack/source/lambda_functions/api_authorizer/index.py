#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Lambda authorizer of the LMA REST API (``POST /op/{field}``) and the realtime
WebSocket API (``$connect``).

Both admit a caller with a valid ID token of the LMA user pool issued to the
web UI's app client (``id_tokens.verify_id_token``, PyJWT) whose token was issued
after any revocation recorded for them in RealtimeTable (``u#<username>``,
written by ``lma_realtime.store.Store.revoke_user``; user management writes one
on a role change or a deletion from the change that moves the clients to this
API, and until then none is written):

* REST (a TOKEN authorizer on the ``Authorization`` header, the raw token or
  ``Bearer <token>``): an Allow policy for ``POST /op/*`` of the stage, which
  API Gateway caches for the token for up to the authorizer's TTL.
* WebSocket (a REQUEST authorizer on the ``Sec-WebSocket-Protocol`` header,
  where the client offers ``lma-realtime.id-token.<token>``): an Allow policy
  for this ``$connect``.

Either way the policy carries the verified caller as its context (username,
sub, role, groups, email, issuer, exp, iat), which is the only identity the
dispatcher and the realtime handler read. Anything else is refused with
``Unauthorized`` (401); the reason is logged, the token never is. A failure to
read the keys or the revocation table refuses too (the error propagates, and
API Gateway answers 500).

Environment: ``USER_POOL_ISSUER`` (``https://cognito-idp.<region>.<suffix>/<pool
id>``), ``ALLOWED_CLIENT_IDS`` (comma-separated), ``REALTIME_TABLE``.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import boto3
import id_tokens as tokens
from botocore.config import Config
from lma_realtime.connections import offered_subprotocols, token_from_subprotocols
from lma_realtime.store import DynamoStore

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

ISSUER = os.environ["USER_POOL_ISSUER"]
CLIENT_IDS = tuple(c.strip() for c in os.environ["ALLOWED_CLIENT_IDS"].split(",") if c.strip())
JWKS = tokens.Jwks(ISSUER)
STORE = DynamoStore(
    boto3.client(
        "dynamodb",
        config=Config(connect_timeout=2, read_timeout=2, retries={"mode": "standard"}),
    ),
    os.environ["REALTIME_TABLE"],
)


class Unauthorized(Exception):
    """Raised with the message ``Unauthorized``, which API Gateway answers with 401."""

    def __init__(self) -> None:
        super().__init__("Unauthorized")


def _allowed_resource(event: dict) -> str:
    """REST: every ``POST /op/<field>`` of the stage; WebSocket: this ``$connect``."""
    method_arn = str(event.get("methodArn") or "")
    if event.get("type") == "TOKEN":
        arn_prefix, _, path = method_arn.partition("/")
        stage = path.split("/", 1)[0]
        return f"{arn_prefix}/{stage}/POST/op/*"
    return method_arn


def _token(event: dict) -> tuple[str | None, str]:
    if event.get("type") == "TOKEN":
        return event.get("authorizationToken"), "rest"
    return token_from_subprotocols(offered_subprotocols(event.get("headers"))), "realtime"


def handler(event: dict, context: Any) -> dict:
    token, kind = _token(event)
    try:
        if not token:
            raise tokens.TokenRejected("missing")
        claims = tokens.verify_id_token(token, issuer=ISSUER, client_ids=CLIENT_IDS, jwks=JWKS)
        role = tokens.role_of(claims)
        username = claims["cognito:username"]
        revoked_after = STORE.revoked_after(username)
        if revoked_after is not None and int(claims["iat"]) < revoked_after:
            raise tokens.TokenRejected("revoked")
    except tokens.TokenRejected as rejected:
        LOGGER.info("%s token refused: %s", kind, rejected.reason)
        raise Unauthorized() from None
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    return {
        "principalId": claims["sub"],
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Action": "execute-api:Invoke",
                    "Effect": "Allow",
                    "Resource": _allowed_resource(event),
                }
            ],
        },
        "context": {
            "username": username,
            "sub": claims["sub"],
            "role": role,
            "groups": ",".join(g for g in groups if isinstance(g, str)),
            "email": str(claims.get("email") or ""),
            "issuer": ISSUER,
            "exp": int(claims["exp"]),
            "iat": int(claims["iat"]),
        },
    }
