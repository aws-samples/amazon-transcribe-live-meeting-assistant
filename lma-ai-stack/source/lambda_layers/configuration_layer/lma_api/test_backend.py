# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of the backend functions' requests (lma_api.backend, Dispatcher.handle_backend).

A backend function serves one caller, named by its configuration: every
request is that caller's, held to the group floor and then to the caller's
field list; the event can name a field and its arguments and nothing else.
Answers are the IAM route's. No AWS: Lambda is stubbed.
"""

from __future__ import annotations

import json

import pytest

from lma_api import backend, ops, specs
from lma_api.dispatcher import CallableInvoker, Dispatcher
from lma_api.test_lma_api import iam_event

ARN = "arn:aws:sts::123456789012:assumed-role/ApiDispatcherRole/transcriber"
CONSENT = "attestMeetingConsent"
OTHER = "deleteMeetingWhiteboard"


def _env(**changes) -> dict:
    env = {
        backend.CALLER_ENV: "transcriber",
        backend.IDENTITY_ARN_ENV: ARN,
        backend.FIELDS_ENV: f"getCall,{CONSENT}",
        backend.DENIED_ENV: "",
    }
    env.update(changes)
    return {k: v for k, v in env.items() if v is not None}


def _caller(**changes) -> backend.BackendCaller:
    caller = backend.caller_from_environment(_env(**changes))
    assert caller is not None
    return caller


def _dispatcher(seen: dict | None = None) -> Dispatcher:
    def resolver(event, context):
        if seen is not None:
            seen.update(event)
        return {"CallId": "c1"}

    functions = {specs.routes()["fields"][name]["function"]: resolver for name in (CONSENT, OTHER)}
    runtime = ops.Runtime(
        dynamodb=None, tables={"EventSourcingTable": "events", "VirtualParticipantTable": "vps"}
    )
    return Dispatcher(invoker=CallableInvoker(functions), runtime=runtime)


def _errors(answer: dict) -> list:
    return json.loads(answer["body"])["errors"]


# ── the caller, from the function's configuration ───────────────────────────


def test_the_caller_is_read_from_the_functions_configuration() -> None:
    caller = _caller()
    assert caller.name == "transcriber"
    assert caller.user_arn == ARN and caller.account_id == "123456789012"
    assert caller.allowed == frozenset({"getCall", CONSENT}) and caller.denied == frozenset()


def test_every_iam_field_less_the_denied_ones_is_read_from_a_star() -> None:
    caller = _caller(**{backend.FIELDS_ENV: "*", backend.DENIED_ENV: f"{OTHER}, reopenMeeting"})
    assert caller.allowed is None
    assert caller.admits(CONSENT)
    assert not caller.admits(OTHER) and not caller.admits("reopenMeeting")


@pytest.mark.parametrize(
    "changes",
    [
        {backend.CALLER_ENV: None},
        {backend.CALLER_ENV: " "},
        {backend.IDENTITY_ARN_ENV: None},
        {backend.IDENTITY_ARN_ENV: "arn:aws:iam::123456789012:role/ApiDispatcherRole"},
        {backend.IDENTITY_ARN_ENV: "arn:aws:sts::123456789012:assumed-role/ApiDispatcherRole"},
        {backend.FIELDS_ENV: None},
        {backend.FIELDS_ENV: ""},
        {backend.FIELDS_ENV: " , "},
        {backend.FIELDS_ENV: "getCall,get Call"},
        {backend.DENIED_ENV: "reopen-Meeting"},
    ],
)
def test_a_function_with_an_unusable_configuration_serves_no_caller(changes) -> None:
    assert backend.caller_from_environment(_env(**changes)) is None


# ── what a caller may call ──────────────────────────────────────────────────


def test_a_listed_field_is_served_with_the_configured_iam_identity() -> None:
    seen: dict = {}
    answer = _dispatcher(seen).handle_backend(
        {"field": CONSENT, "arguments": {"input": {"CallId": "c1", "Method": "verbal"}}}, _caller()
    )
    assert answer["statusCode"] == 200, answer
    assert seen["identity"]["userArn"] == ARN
    assert seen["identity"]["accountId"] == "123456789012"
    assert seen["identity"]["username"] == "transcriber"
    assert not seen["identity"].get("claims")


def test_a_field_not_on_the_callers_list_is_refused_before_its_resolver_runs() -> None:
    seen: dict = {}
    answer = _dispatcher(seen).handle_backend(
        {"field": OTHER, "arguments": {"input": {"CallId": "c1", "Method": "verbal"}}}, _caller()
    )
    assert answer["statusCode"] == 403
    assert _errors(answer) == [
        {
            "message": f"Not Authorized to access {OTHER} on type Mutation",
            "errorType": "Unauthorized",
            "authzControl": backend.CONTROL,
        }
    ]
    assert seen == {}


def test_a_denied_field_is_refused_to_a_caller_given_every_field() -> None:
    caller = _caller(**{backend.FIELDS_ENV: "*", backend.DENIED_ENV: OTHER})
    answer = _dispatcher().handle_backend({"field": OTHER, "arguments": {}}, caller)
    assert answer["statusCode"] == 403
    assert _errors(answer)[0]["authzControl"] == backend.CONTROL


def test_a_field_the_api_does_not_admit_iam_callers_to_is_refused_even_when_listed() -> None:
    field = "createUploadMeeting"
    caller = _caller(**{backend.FIELDS_ENV: f"getCall,{field}"})
    answer = _dispatcher().handle_backend({"field": field, "arguments": {}}, caller)
    assert answer["statusCode"] == 403
    assert _errors(answer)[0]["authzControl"] == "api-group-floor"
    answer = _dispatcher().handle_backend(
        {"field": field, "arguments": {}}, _caller(**{backend.FIELDS_ENV: "*"})
    )
    assert answer["statusCode"] == 403


def test_a_function_serving_no_caller_refuses_every_request() -> None:
    answer = _dispatcher().handle_backend({"field": CONSENT, "arguments": {}}, None)
    assert answer["statusCode"] == 403
    assert _errors(answer)[0]["errorType"] == "Unauthorized"


# ── the event ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", sorted(backend.IDENTITY_KEYS))
def test_an_event_asserting_who_is_calling_is_refused(key) -> None:
    seen: dict = {}
    event = {"field": CONSENT, "arguments": {}, key: {"userArn": "arn:aws:sts::1:assumed-role/x/y"}}
    answer = _dispatcher(seen).handle_backend(event, _caller())
    assert answer["statusCode"] == 403
    assert _errors(answer)[0]["authzControl"] == "identity"
    assert seen == {}


def test_an_api_gateway_event_is_not_served_by_a_backend_function() -> None:
    answer = _dispatcher().handle_backend(iam_event(CONSENT), _caller())
    assert answer["statusCode"] == 403


@pytest.mark.parametrize(
    ("event", "status"),
    [
        ({"field": CONSENT, "arguments": {}, "extra": 1}, 400),
        ({"arguments": {}}, 404),
        ({"field": "", "arguments": {}}, 404),
        ({"field": CONSENT, "arguments": ["x"]}, 400),
        ("getCall", 400),
    ],
)
def test_an_event_that_is_not_one_field_and_its_arguments_is_refused(event, status) -> None:
    assert _dispatcher().handle_backend(event, _caller())["statusCode"] == status


def test_answers_match_the_iam_routes_answers() -> None:
    """The client reads both transports the same way, so the answers must agree."""
    dispatcher = _dispatcher()
    caller = _caller(**{backend.FIELDS_ENV: "*"})
    for field, arguments in (
        (CONSENT, {"input": {"CallId": "c1", "Method": "verbal"}}),
        ("createUploadMeeting", {}),
        ("notAField", {}),
        (CONSENT, {"input": "not an object"}),
    ):
        direct = dispatcher.handle_backend({"field": field, "arguments": arguments}, caller)
        routed = dispatcher.handle(iam_event(field, arguments, arn=ARN))
        assert direct["statusCode"] == routed["statusCode"], field
        assert json.loads(direct["body"]) == json.loads(routed["body"]), field
