#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Lambda authorizer of the LMA REST API (``POST /op/{field}``) and the realtime
WebSocket API (``$connect``).

Both admit a caller with a valid ID token of the LMA user pool issued to the
web UI's app client (``id_tokens.verify_id_token``, PyJWT) whose token was issued
after any revocation recorded for them in RealtimeTable (``u#<username>``,
written by ``lma_realtime.store.Store.revoke_user``, which user management
calls on a role change or a deletion):

* REST (a TOKEN authorizer on the ``Authorization`` header, the raw token or
  ``Bearer <token>``): an Allow policy for ``POST /op/*`` of the stage, which
  API Gateway caches for the token for up to the authorizer's TTL.
* WebSocket (a REQUEST authorizer on the ``Sec-WebSocket-Protocol`` header,
  where the client offers ``lma-realtime.id-token.<token>``): an Allow policy
  for this ``$connect``.

Each decision is one JSON log line (``"access": "lma-api-authorizer"``): the
decision (``allow`` / ``deny``), a reason code (``REASON_CODES``; ``ok`` for an
allow), the route (the REST method's stage, method and path, or ``$connect``),
the source IP where API Gateway gives one (the WebSocket's ``$connect``; a TOKEN
authorizer's event carries none), and the caller's sub only once the token's
signature has verified. Never the token or a header. Each refusal is also
counted in the ``ApiAuthorizerDenials`` metric (``DENIAL_METRIC``; an
embedded-metric record in ``METRIC_NAMESPACE``), as a total and per reason.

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

import json
import logging
import os
import time
from typing import Any

import boto3
import id_tokens as tokens
from botocore.config import Config
from lma_realtime.connections import offered_subprotocols, token_from_subprotocols
from lma_realtime.store import DynamoStore

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

#: The metric each refusal is counted in (metrics_utils.catalogue holds the same name).
DENIAL_METRIC = "ApiAuthorizerDenials"
#: id_tokens' refusal reasons, and the authorizer's own, as the codes logged and counted.
REASON_CODES = {
    "missing": "missing_token",
    "malformed": "malformed",
    "algorithm": "bad_algorithm",
    "unknown key": "unknown_key",
    "signature": "bad_signature",
    "audience": "wrong_audience",
    "issuer": "wrong_issuer",
    "expired": "expired",
    "issued in the future": "not_yet_valid",
    "missing claim": "missing_claim",
    "invalid": "invalid",
    "token use": "wrong_token_use",
    "no username": "no_username",
    "role not in groups": "no_role",
    "no single role": "no_role",
    "revoked": "revoked",
}
#: The code of a decision the authorizer could not make (the keys or the
#: revocation table could not be read): refused, API Gateway answers 500.
ERROR_CODE = "error"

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


def _route(event: dict) -> str:
    """The REST method's ``<stage>/<method>/<path>``, or ``$connect``."""
    if event.get("type") == "TOKEN":
        _, _, path = str(event.get("methodArn") or "").partition("/")
        return path
    return str((event.get("requestContext") or {}).get("routeKey") or "$connect")


def _source_ip(event: dict) -> str | None:
    ip = ((event.get("requestContext") or {}).get("identity") or {}).get("sourceIp")
    return ip if isinstance(ip, str) else None


def _decision(event: dict, kind: str, allowed: bool, reason: str, sub: str | None) -> None:
    """One log line per decision, and the denial metric for a refusal. Never raises."""
    try:
        LOGGER.info(
            json.dumps(
                {
                    "access": "lma-api-authorizer",
                    "api": kind,
                    "decision": "allow" if allowed else "deny",
                    "reason": reason,
                    "route": _route(event),
                    "sourceIp": _source_ip(event),
                    "sub": sub,
                }
            )
        )
        if not allowed:
            _denial_metric(reason)
    except Exception:  # noqa: BLE001 - the decision stands whatever the log does
        LOGGER.warning("could not record an authorizer decision")


def _denial_metric(reason: str, sink=print) -> None:
    """One embedded-metric record of DENIAL_METRIC: the total (no dimension) and
    the count per reason (``Reason``, one of a fixed set of codes, so the number
    of series stays bounded), in METRIC_NAMESPACE; nothing when it is unset."""
    namespace = os.environ.get("METRIC_NAMESPACE", "").strip()
    if not namespace:
        return
    sink(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": namespace,
                            "Dimensions": [[], ["Reason"]],
                            "Metrics": [{"Name": DENIAL_METRIC, "Unit": "Count"}],
                        }
                    ],
                },
                "Reason": reason,
                DENIAL_METRIC: 1,
            }
        )
    )


def handler(event: dict, context: Any) -> dict:
    token, kind = _token(event)
    claims: dict = {}
    try:
        if not token:
            raise tokens.TokenRejected("missing")
        claims = tokens.verify_id_token(token, issuer=ISSUER, client_ids=CLIENT_IDS, jwks=JWKS)
        role = tokens.role_of(claims)
        username = claims["cognito:username"]
        revoked_after = STORE.revoked_after(username)
        # Whole seconds, written just after the change in Cognito: a token issued
        # in that same second may predate the change, so it is refused too (a
        # token renewed in that second is then renewed again).
        if revoked_after is not None and int(claims["iat"]) <= revoked_after:
            raise tokens.TokenRejected("revoked")
    except tokens.TokenRejected as rejected:
        reason = REASON_CODES.get(rejected.reason, "invalid")
        _decision(event, kind, False, reason, claims.get("sub"))
        raise Unauthorized() from None
    except Exception:
        _decision(event, kind, False, ERROR_CODE, claims.get("sub"))
        raise
    _decision(event, kind, True, "ok", claims["sub"])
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
