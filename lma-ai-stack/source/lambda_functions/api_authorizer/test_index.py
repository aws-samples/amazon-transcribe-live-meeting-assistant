# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests of the API's Lambda authorizer (no AWS).

The token checks themselves are tested in the configuration layer
(``lma_api/test_tokens.py``); these cover what the authorizer adds: where the
token is read from on each API, the policy and context it answers with, the
revocation check, and that every refusal is the plain ``Unauthorized``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"
ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TEST"

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ["USER_POOL_ISSUER"] = ISSUER
os.environ["ALLOWED_CLIENT_IDS"] = "webclient"
os.environ["REALTIME_TABLE"] = "realtime"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(LAYER))
from lma_realtime.store import MemoryStore  # noqa: E402

KEYS = _load("authorizer_test_tokens", LAYER / "lma_api" / "test_tokens.py")
index = _load("api_authorizer_index", HERE / "index.py")

REST_ARN = "arn:aws:execute-api:us-east-1:123456789012:abc123/prod/POST/op/getCall"
WS_ARN = "arn:aws:execute-api:us-east-1:123456789012:ws123/live/$connect"


@pytest.fixture(autouse=True)
def wired(monkeypatch):
    from lma_api import tokens  # noqa: PLC0415

    monkeypatch.setattr(index, "JWKS", tokens.Jwks(ISSUER, KEYS.Fetch(KEYS.jwk(KEYS.KEY))))
    monkeypatch.setattr(index, "ISSUER", KEYS.ISSUER)
    monkeypatch.setattr(index, "CLIENT_IDS", (KEYS.CLIENT,))
    store = MemoryStore()
    monkeypatch.setattr(index, "STORE", store)
    return store


def fresh(**overrides) -> str:
    now = int(time.time())
    return KEYS.token(KEYS.claims(iat=now - 5, exp=now + 3600, **overrides))


def rest(token: str) -> dict:
    return {"type": "TOKEN", "authorizationToken": token, "methodArn": REST_ARN}


def ws(protocols: str) -> dict:
    return {
        "type": "REQUEST",
        "methodArn": WS_ARN,
        "headers": {"Sec-WebSocket-Protocol": protocols},
        "requestContext": {"routeKey": "$connect", "eventType": "CONNECT"},
    }


def test_a_rest_caller_is_allowed_every_op_of_the_stage_and_given_its_identity() -> None:
    answer = index.handler(rest(fresh()), None)
    [statement] = answer["policyDocument"]["Statement"]
    assert statement == {
        "Action": "execute-api:Invoke",
        "Effect": "Allow",
        "Resource": "arn:aws:execute-api:us-east-1:123456789012:abc123/prod/POST/op/*",
    }
    context = answer["context"]
    assert context["username"] == "owner@example.com" and context["role"] == "User"
    assert context["sub"] == "sub-1" and context["groups"] == "User"
    assert all(isinstance(v, (str, int)) for v in context.values())


def test_bearer_and_raw_tokens_are_both_read() -> None:
    assert index.handler(rest("Bearer " + fresh()), None)["principalId"] == "sub-1"


def test_the_realtime_caller_offers_the_token_as_a_subprotocol() -> None:
    answer = index.handler(ws("lma-realtime, lma-realtime.id-token." + fresh()), None)
    assert answer["policyDocument"]["Statement"][0]["Resource"] == WS_ARN
    assert answer["context"]["role"] == "User"


@pytest.mark.parametrize(
    "event",
    [
        rest(""),
        rest("not-a-token"),
        ws("lma-realtime"),
        ws(""),
        {"type": "REQUEST", "methodArn": WS_ARN, "headers": {}},
    ],
)
def test_a_missing_or_malformed_token_is_unauthorized(event) -> None:
    with pytest.raises(index.Unauthorized, match="^Unauthorized$"):
        index.handler(event, None)


def test_a_token_for_another_app_client_is_unauthorized() -> None:
    with pytest.raises(index.Unauthorized):
        index.handler(rest(fresh(aud="another-client")), None)


def test_a_token_issued_before_a_revocation_is_unauthorized(wired) -> None:
    wired.revoke_user("owner@example.com", now=time.time() + 1)
    with pytest.raises(index.Unauthorized):
        index.handler(rest(fresh()), None)
    with pytest.raises(index.Unauthorized):
        index.handler(ws("lma-realtime, lma-realtime.id-token." + fresh()), None)


def test_a_token_issued_after_the_revocation_is_accepted(wired) -> None:
    wired.revoke_user("owner@example.com", now=time.time() - 120)
    assert index.handler(rest(fresh()), None)["context"]["username"] == "owner@example.com"


def test_the_token_is_not_logged(caplog) -> None:
    caplog.set_level("DEBUG")
    value = fresh(aud="another-client")
    with pytest.raises(index.Unauthorized):
        index.handler(rest(value), None)
    assert value not in caplog.text
    assert value.split(".")[2] not in json.dumps([r.getMessage() for r in caplog.records])
