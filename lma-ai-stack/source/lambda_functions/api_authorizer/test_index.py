# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests of the API's Lambda authorizer (no AWS).

The token checks themselves are tested in ``test_id_tokens.py``; these cover what the authorizer adds: where the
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

sys.path.insert(0, str(HERE))
KEYS = _load("authorizer_test_id_tokens", HERE / "test_id_tokens.py")
index = _load("api_authorizer_index", HERE / "index.py")

REST_ARN = "arn:aws:execute-api:us-east-1:123456789012:abc123/prod/POST/op/getCall"
WS_ARN = "arn:aws:execute-api:us-east-1:123456789012:ws123/live/$connect"


@pytest.fixture(autouse=True)
def wired(monkeypatch):
    monkeypatch.setattr(index, "JWKS", index.tokens.Jwks(ISSUER, KEYS.Fetch(KEYS.jwk(KEYS.KEY))))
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


# ── the decision log and the denial metric ──────────────────────────────────


def _decisions(caplog) -> list:
    lines = []
    for record in caplog.records:
        try:
            line = json.loads(record.getMessage())
        except ValueError:
            continue
        if isinstance(line, dict) and line.get("access") == "lma-api-authorizer":
            lines.append(line)
    return lines


@pytest.fixture
def metrics(monkeypatch) -> list:
    printed: list = []
    monkeypatch.setenv("METRIC_NAMESPACE", "LMA-Test")
    real = index._denial_metric
    monkeypatch.setattr(index, "_denial_metric", lambda reason: real(reason, sink=printed.append))
    return printed


WS_EVENT_IP = "198.51.100.7"


def _ws_with_ip(protocols: str) -> dict:
    event = ws(protocols)
    event["requestContext"]["identity"] = {"sourceIp": WS_EVENT_IP}
    return event


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (lambda: rest(""), "missing_token"),
        (lambda: rest("not-a-token"), "malformed"),
        (lambda: rest(fresh(aud="another-client")), "wrong_audience"),
        (lambda: rest(fresh(token_use="access")), "wrong_token_use"),
        (lambda: rest(KEYS.token(KEYS.claims(iat=1, exp=2))), "expired"),
        (lambda: ws("lma-realtime"), "missing_token"),
    ],
)
def test_each_refusal_is_one_line_with_its_reason_and_one_metric(caplog, metrics, make, reason):
    caplog.set_level("INFO")
    event = make()
    with pytest.raises(index.Unauthorized):
        index.handler(event, None)
    (line,) = _decisions(caplog)
    assert line["decision"] == "deny" and line["reason"] == reason
    assert line["sub"] is None
    assert line["route"] in ("prod/POST/op/getCall", "$connect")
    (record,) = [json.loads(m) for m in metrics]
    assert record["ApiAuthorizerDenials"] == 1 and record["Reason"] == reason
    directive = record["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == "LMA-Test"
    assert directive["Dimensions"] == [[], ["Reason"]]
    token = index._token(event)[0]
    if token:
        assert token not in caplog.text and token not in json.dumps(metrics)


def test_an_allow_is_one_line_with_the_sub_and_no_metric(caplog, metrics):
    caplog.set_level("INFO")
    value = fresh()
    index.handler(_ws_with_ip("lma-realtime, lma-realtime.id-token." + value), None)
    (line,) = _decisions(caplog)
    assert line == {
        "access": "lma-api-authorizer",
        "api": "realtime",
        "decision": "allow",
        "reason": "ok",
        "route": "$connect",
        "sourceIp": WS_EVENT_IP,
        "sub": KEYS.claims()["sub"],
    }
    assert metrics == []
    assert value not in caplog.text


def test_a_revoked_token_is_logged_with_its_verified_sub(caplog, metrics, wired):
    caplog.set_level("INFO")
    wired.revoke_user("owner@example.com", now=time.time() + 1)
    value = fresh()
    with pytest.raises(index.Unauthorized):
        index.handler(rest(value), None)
    (line,) = _decisions(caplog)
    assert line["reason"] == "revoked" and line["sub"] == KEYS.claims()["sub"]
    assert line["sourceIp"] is None  # a TOKEN authorizer's event carries none
    assert value not in caplog.text and "Authorization" not in caplog.text
    assert [json.loads(m)["Reason"] for m in metrics] == ["revoked"]


def test_a_token_issued_in_the_second_of_the_revocation_is_refused_and_a_later_one_is_not(wired):
    issued = int(time.time()) - 30
    wired.revoke_user("owner@example.com", now=issued + 0.4)
    same_second = KEYS.token(KEYS.claims(iat=issued, exp=issued + 3600))
    with pytest.raises(index.Unauthorized):
        index.handler(rest(same_second), None)
    later = KEYS.token(KEYS.claims(iat=issued + 1, exp=issued + 3600))
    assert index.handler(rest(later), None)["policyDocument"]["Statement"][0]["Effect"] == "Allow"


def test_a_decision_that_cannot_be_made_is_logged_counted_and_raised(caplog, metrics, monkeypatch):
    caplog.set_level("INFO")

    class Broken:
        def revoked_after(self, username):
            raise RuntimeError("the table cannot be read")

    monkeypatch.setattr(index, "STORE", Broken())
    with pytest.raises(RuntimeError):
        index.handler(rest(fresh()), None)
    (line,) = _decisions(caplog)
    assert line["decision"] == "deny" and line["reason"] == "error"
    assert [json.loads(m)["Reason"] for m in metrics] == ["error"]


def test_every_refusal_reason_of_the_token_checks_has_a_code() -> None:
    source = (HERE / "id_tokens.py").read_text(encoding="utf-8")
    import re

    raised = set(re.findall(r'TokenRejected\("([^"]+)"\)', source)) - {"jwks url is not https"}
    raised |= {reason for _, reason in index.tokens._REASONS}
    assert raised <= set(index.REASON_CODES), raised - set(index.REASON_CODES)


def test_no_metric_is_written_without_a_namespace(monkeypatch) -> None:
    printed: list = []
    monkeypatch.delenv("METRIC_NAMESPACE", raising=False)
    index._denial_metric("expired", sink=printed.append)
    assert printed == []
