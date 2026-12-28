# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of lma_api: identity, group floor, validation, projection, errors, dispatch.

The ports' templates are held to AppSync's recorded output in
lma-ai-stack/test/test_api_ops_match_appsync.py; these tests cover the request
path around them. No AWS: DynamoDB and Lambda are stubbed.
"""

from __future__ import annotations

import io
import json
import time
from decimal import Decimal

import boto3
import pytest
from botocore.stub import Stubber

from lma_api import authz, errors, identity, ops, payloads, projection, specs, validation
from lma_api.dispatcher import CallableInvoker, Dispatcher, LambdaInvoker

OWNER = "owner@example.com"
LISTED = "bob@example.com"


def rest_event(
    field: str,
    arguments: dict | None = None,
    *,
    role: str = "User",
    username: str = OWNER,
    groups=None,
    body=None,
) -> dict:
    authorizer = {
        "username": username,
        "sub": f"sub-{username}",
        "email": username,
        "role": role,
        "groups": ",".join(groups if groups is not None else [role]),
        "exp": "1900000000",
        "iat": "1800000000",
        "issuer": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
    }
    return {
        "resource": "/op/{field}",
        "path": f"/op/{field}",
        "httpMethod": "POST",
        "headers": {"User-Agent": "test-agent", "Content-Type": "application/json"},
        "pathParameters": {"field": field},
        "requestContext": {
            "resourcePath": "/op/{field}",
            "authorizer": authorizer,
            "identity": {"sourceIp": "203.0.113.5"},
        },
        "body": json.dumps(body if body is not None else {"arguments": arguments or {}}),
    }


def iam_event(field: str, arguments: dict | None = None, *, arn: str | None = None) -> dict:
    return {
        "resource": "/iam/op/{field}",
        "pathParameters": {"field": field},
        "headers": {},
        "requestContext": {
            "resourcePath": "/iam/op/{field}",
            "identity": {
                "sourceIp": "10.0.0.1",
                "userArn": arn or "arn:aws:sts::123456789012:assumed-role/LambdaRole/session",
                "accountId": "123456789012",
                "user": "AROAEXAMPLE:session",
            },
        },
        "body": json.dumps({"arguments": arguments or {}}),
    }


# ── identity ────────────────────────────────────────────────────────────────


def test_a_user_pool_caller_is_named_by_cognito_username() -> None:
    request = identity.normalize(
        rest_event("getCall", {"CallId": "c1"}, username="alice-uuid-name")
    )
    assert request.identity["username"] == "alice-uuid-name"
    assert request.identity["claims"]["cognito:username"] == "alice-uuid-name"
    assert request.identity["groups"] == ["User"]
    assert request.identity["sourceIp"] == ["203.0.113.5"]
    assert request.role == "User" and request.auth_mode == identity.COGNITO
    assert request.headers["user-agent"] == "test-agent"


def test_the_identitys_groups_carry_the_verified_role_and_no_other() -> None:
    event = rest_event("getCall", {"CallId": "c1"}, role="User", groups=["Admin", "Beta"])
    request = identity.normalize(event)
    assert request.role == "User" and request.identity["groups"] == ["User", "Beta"]
    assert request.identity["claims"]["cognito:groups"] == ["User", "Beta"]


def test_a_token_past_its_expiry_is_refused_even_when_the_gateway_reused_its_authorization() -> (
    None
):
    event = rest_event("getCall", {"CallId": "c1"})
    exp = int(event["requestContext"]["authorizer"]["exp"])
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(event, clock=lambda: exp + identity.EXPIRY_LEEWAY_SECONDS + 1)
    assert raised.value.status == 401
    assert raised.value.body() == {
        "errors": [{"message": "Token has expired.", "errorType": "UnauthorizedException"}]
    }
    # Within the allowance it is still served.
    assert identity.normalize(event, clock=lambda: exp + 1).identity["claims"]["exp"] == exp


def test_a_user_pool_request_without_a_verified_expiry_is_refused() -> None:
    event = rest_event("getCall", {"CallId": "c1"})
    del event["requestContext"]["authorizer"]["exp"]
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(event)
    assert raised.value.status == 401


def test_an_iam_caller_has_the_identity_appsync_gave_it() -> None:
    request = identity.normalize(iam_event("getCall", {"CallId": "c1"}))
    assert request.identity["userArn"].endswith(":assumed-role/LambdaRole/session")
    assert request.identity["username"] == "AROAEXAMPLE:session"
    assert request.identity["accountId"] == "123456789012"
    assert request.is_iam and request.role is None


def test_a_body_naming_an_identity_is_refused() -> None:
    event = rest_event(
        "getCall", body={"arguments": {"CallId": "c1"}, "identity": {"username": "x"}}
    )
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(event)
    assert raised.value.status == 403 and raised.value.error_type == "Unauthorized"


@pytest.mark.parametrize(
    "change",
    [
        lambda e: e["requestContext"].pop("authorizer"),
        lambda e: e["requestContext"]["authorizer"].update(role="Owner"),
        lambda e: e["requestContext"]["authorizer"].update(username=""),
    ],
)
def test_a_user_pool_route_without_a_verified_caller_is_refused(change) -> None:
    event = rest_event("getCall", {"CallId": "c1"})
    change(event)
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(event)
    assert raised.value.status == 403


def test_an_iam_route_without_a_signed_caller_is_refused() -> None:
    event = iam_event("getCall")
    event["requestContext"]["identity"].pop("userArn")
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(event)
    assert raised.value.status == 403


def test_an_unknown_route_or_body_key_is_refused() -> None:
    event = rest_event("getCall")
    event["resource"] = "/other/{field}"
    event["requestContext"]["resourcePath"] = "/other/{field}"
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(event)
    assert raised.value.status == 404
    with pytest.raises(errors.ApiError) as raised:
        identity.normalize(rest_event("getCall", body={"arguments": {}, "query": "{ x }"}))
    assert raised.value.status == 400


# ── the group floor ─────────────────────────────────────────────────────────


def test_the_floor_admits_the_roles_the_schema_names() -> None:
    assert authz.enforce(identity.normalize(rest_event("getCall", {"CallId": "c1"}))) == "Query"
    assert authz.enforce(identity.normalize(iam_event("getCall", {"CallId": "c1"}))) == "Query"


def test_the_floor_refuses_in_appsyncs_words() -> None:
    request = identity.normalize(rest_event("listUsers", role="User"))
    with pytest.raises(errors.ApiError) as raised:
        authz.enforce(request)
    body = raised.value.body()["errors"][0]
    assert body["message"] == "Not Authorized to access listUsers on type Query"
    assert body["errorType"] == "Unauthorized"
    assert body["authzControl"] == "api-group-floor"
    assert raised.value.status == 403


def test_a_backend_only_field_is_refused_to_every_signed_in_role() -> None:
    for role in identity.ROLES:
        with pytest.raises(errors.ApiError):
            authz.enforce(identity.normalize(rest_event("addTranscriptSegment", role=role)))
    assert authz.enforce(identity.normalize(iam_event("addTranscriptSegment"))) == "Mutation"


def test_an_unlisted_field_and_a_subscription_field_are_refused() -> None:
    for field in ("noSuchField", "onUpdateCall"):
        with pytest.raises(errors.ApiError) as raised:
            authz.enforce(identity.normalize(rest_event(field, role="Admin")))
        assert raised.value.status == 403


def test_an_unusable_manifest_refuses_everything(monkeypatch, caplog) -> None:
    authz.reset_cache()
    monkeypatch.setattr(
        specs, "rbac_manifest", lambda: {"version": 1, "fields": {"getCall": "Admin"}}
    )
    try:
        with pytest.raises(errors.ApiError):
            authz.enforce(identity.normalize(rest_event("getCall", {"CallId": "c1"}, role="Admin")))
        assert authz.DENY_ALL_MARKER in caplog.text
    finally:
        monkeypatch.undo()
        authz.reset_cache()


# ── validation ──────────────────────────────────────────────────────────────


def test_arguments_are_coerced_as_graphql_coerces_them() -> None:
    args = validation.validate_arguments("getCall", {"CallId": 42})
    assert args == {"CallId": "42"}


@pytest.mark.parametrize(
    "arguments,message",
    [
        ({}, "argument 'CallId' is required"),
        ({"CallId": None}, "argument 'CallId' must not be null"),
        ({"CallId": "c1", "Other": 1}, "argument 'Other' is not declared"),
        ({"CallId": True}, "argument 'CallId' must be a string or an integer"),
    ],
)
def test_invalid_arguments_are_refused(arguments: dict, message: str) -> None:
    with pytest.raises(errors.ApiError) as raised:
        validation.validate_arguments("getCall", arguments)
    assert message in raised.value.message
    assert raised.value.error_type == "ValidationError" and raised.value.status == 400


def test_input_objects_are_checked_field_by_field() -> None:
    good = {
        "input": {
            "CallId": "c1",
            "Status": "STARTED",
            "SegmentId": "s1",
            "StartTime": 1,
            "EndTime": 2.5,
            "Transcript": "hi",
            "IsPartial": False,
            "Channel": "CALLER",
        }
    }
    spec = specs.validation_spec()["inputs"]["AddTranscriptSegmentInput"]
    required = {f["name"] for f in spec if f["type"].endswith("!")}
    good["input"] = {k: v for k, v in good["input"].items() if k in {f["name"] for f in spec}}
    for name in required - set(good["input"]):
        good["input"][name] = "x"
    validation.validate_arguments("addTranscriptSegment", good)
    bad = {"input": {**good["input"], "Unexpected": 1}}
    with pytest.raises(errors.ApiError) as raised:
        validation.validate_arguments("addTranscriptSegment", bad)
    assert "input.Unexpected" in raised.value.message


def test_an_enum_value_must_be_declared() -> None:
    enum_inputs = specs.validation_spec()["enums"]
    name, values = next(iter(enum_inputs.items()))
    assert values
    with pytest.raises(validation._Invalid):
        validation._coerce_named("NOT_A_VALUE", name, "x", specs.validation_spec())


def test_a_list_argument_given_one_value_becomes_a_list() -> None:
    spec = specs.validation_spec()
    assert validation._coerce("a", specs.parse_type_ref("[String]"), "x", spec) == ["a"]


def test_awsjson_accepts_json_text_and_parsed_values() -> None:
    spec = specs.validation_spec()
    assert validation._coerce_named('{"a": 1}', "AWSJSON", "x", spec) == '{"a": 1}'
    assert validation._coerce_named({"a": 1}, "AWSJSON", "x", spec) == {"a": 1}
    with pytest.raises(validation._Invalid):
        validation._coerce_named("{not json", "AWSJSON", "x", spec)


# ── projection ──────────────────────────────────────────────────────────────


def test_a_result_keeps_only_its_types_fields() -> None:
    stored = {
        "PK": "c#c1",
        "SK": "c#c1",
        "CallId": "c1",
        "Owner": OWNER,
        "Internal": "x",
        "CreatedAt": "2026-01-01T00:00:00Z",
        "UpdatedAt": "2026-01-01T00:00:00Z",
        "TotalConversationDurationMillis": Decimal("12.5"),
    }
    out = projection.project_field(stored, "getCall", auth_mode=identity.COGNITO, role="User").value
    assert "Internal" not in out
    assert out["CallId"] == "c1" and out["TotalConversationDurationMillis"] == 12.5


def test_awsjson_values_are_carried_as_json_text() -> None:
    projector = projection.Projector()
    assert projector._scalar({"a": Decimal("1")}, "AWSJSON") == '{"a":1}'
    assert projector._scalar('{"a":1}', "AWSJSON") == '{"a":1}'
    assert projector._scalar(Decimal("3"), "Int") == 3
    assert projector._scalar(7, "ID") == "7"


def test_a_type_that_does_not_admit_the_caller_is_null() -> None:
    result = projection.project(
        {"CallId": "c1"}, "CreateCallOutput", auth_mode=identity.COGNITO, role="Admin"
    )
    assert result.value is None and result.errors[0]["errorType"] == "Unauthorized"
    allowed = projection.project({"CallId": "c1"}, "CreateCallOutput", auth_mode=identity.IAM)
    assert allowed.value == {"CallId": "c1"}


def test_a_missing_non_null_field_is_left_out_and_strict_mode_nulls_the_parent() -> None:
    lenient = projection.project({"Owner": OWNER}, "CreateCallOutput!", auth_mode=identity.IAM)
    assert lenient.value == {"Owner": OWNER} and not lenient.errors
    strict = projection.project(
        {"CallId": None}, "CreateCallOutput!", auth_mode=identity.IAM, strict=True
    )
    assert strict.value is None and strict.errors


# ── errors ──────────────────────────────────────────────────────────────────


def test_messages_passed_through_lose_arns_and_account_ids() -> None:
    error = errors.ApiError(
        "User: arn:aws:sts::123456789012:assumed-role/R/s is not authorized in account 210987654321",
        "AccessDenied",
    )
    message = error.body()["errors"][0]["message"]
    assert "123456789012" not in message and "210987654321" not in message
    assert message.endswith("in account <account>")
    assert error.status == 403


def test_other_twelve_digit_numbers_are_kept() -> None:
    message = errors.ApiError("No participant answers +441234567890 or 123456789012", "NotFound")
    assert (
        message.body()["errors"][0]["message"]
        == "No participant answers +441234567890 or 123456789012"
    )


@pytest.mark.parametrize(
    "error_type,status",
    [
        ("ValidationError", 400),
        ("BadRequest", 400),
        ("AuthorizationError", 403),
        ("NotFound", 404),
        ("DynamoDB:ConditionalCheckFailedException", 409),
        ("Timeout", 504),
        ("SomethingElse", 500),
        ("InvalidPaginationTokenError", 400),
        # An AWS service's own Invalid* error escaping a resolver is the API's fault.
        ("InvalidParameterValueException", 500),
        # The classes the resolvers raise for the caller's request, by name.
        ("BadRequestError", 400),
        ("ConflictError", 409),
        ("NotFoundError", 404),
        ("Refused", 403),
        ("UnauthorizedError", 403),
        ("InvalidNames", 400),
        ("InvalidProfileName", 400),
        ("MeetingNotFound", 404),
        (None, 400),
    ],
)
def test_the_status_follows_the_error_type(error_type, status) -> None:
    assert errors.status_for(error_type) == status


@pytest.mark.parametrize(
    "message, status",
    [
        ("Invalid nextToken", 400),
        (
            "One or more parameter values were invalid: Size of hashkey has exceeded the "
            "maximum size limit of2048 bytes",
            400,
        ),
        ('Invalid UpdateExpression: Syntax error; token: "x"', 500),
        (None, 500),
    ],
)
def test_a_dynamodb_validation_error_from_the_callers_input_is_a_bad_request(
    message, status
) -> None:
    assert errors.status_for("DynamoDB:ValidationException", message) == status


# ── payloads and shapes ─────────────────────────────────────────────────────


def test_every_lambda_route_has_a_payload_and_shape_this_module_builds() -> None:
    for field, route in specs.routes()["fields"].items():
        if route["route"] != "lambda":
            continue
        payloads.build(
            route["payload"], field=field, parent_type=route["type"], arguments={}, identity={}
        )
        assert route["response"] in payloads.SHAPES, field


# ── dispatch ────────────────────────────────────────────────────────────────


def _dynamodb():
    client = boto3.client("dynamodb", region_name="us-east-1")
    return client, Stubber(client)


def _dispatcher(dynamodb=None, functions=None) -> Dispatcher:
    runtime = ops.Runtime(
        dynamodb=dynamodb, tables={"EventSourcingTable": "events", "VirtualParticipantTable": "vps"}
    )
    return Dispatcher(invoker=CallableInvoker(functions or {}), runtime=runtime)


def test_a_ported_field_reads_dynamodb_and_answers_the_projected_item() -> None:
    client, stub = _dynamodb()
    stub.add_response(
        "get_item",
        {
            "Item": {
                "PK": {"S": "c#c1"},
                "SK": {"S": "c#c1"},
                "CallId": {"S": "c1"},
                "Owner": {"S": OWNER},
                "SharedWith": {"L": [{"S": LISTED}]},
                "Secret": {"S": "x"},
            }
        },
        {"TableName": "events", "Key": {"PK": {"S": "c#c1"}, "SK": {"S": "c#c1"}}},
    )
    with stub:
        answer = _dispatcher(client).handle(
            rest_event("getCall", {"CallId": "c1"}, username=LISTED)
        )
    assert answer["statusCode"] == 200, answer
    body = json.loads(answer["body"])
    assert body["CallId"] == "c1" and "Secret" not in body and "PK" in body
    assert answer["headers"]["X-Content-Type-Options"] == "nosniff"


def test_a_ported_fields_refusal_keeps_its_message_and_type() -> None:
    client, stub = _dynamodb()
    stub.add_response(
        "get_item",
        {"Item": {"PK": {"S": "c#c1"}, "SK": {"S": "c#c1"}, "Owner": {"S": OWNER}}},
        {"TableName": "events", "Key": {"PK": {"S": "c#c1"}, "SK": {"S": "c#c1"}}},
    )
    with stub:
        answer = _dispatcher(client).handle(
            rest_event("getCall", {"CallId": "c1"}, username="carol@example.com")
        )
    assert answer["statusCode"] == 403
    assert json.loads(answer["body"])["errors"][0] == {
        "message": "User carol@example.com is not authorized",
        "errorType": "AuthorizationError",
    }


def test_a_lambda_field_receives_its_profiles_payload() -> None:
    seen = {}

    def handler(event, context):
        seen.update(event)
        return [{"UserId": "u1", "Email": "a@example.com"}]

    route = specs.routes()["fields"]["listUsers"]
    answer = _dispatcher(functions={route["function"]: handler}).handle(
        rest_event("listUsers", role="Admin")
    )
    assert answer["statusCode"] == 200, answer
    assert seen["info"] == {"fieldName": "listUsers"}
    assert seen["identity"]["username"] == OWNER and seen["identity"]["groups"] == ["Admin"]


def _chat(seen):
    def handler(event, context):
        seen.update(event)
        return {"MessageId": "chat-1", "Status": "PROCESSING", "CallId": "c1", "Requester": OWNER}

    return {specs.routes()["fields"]["sendChatMessage"]["function"]: handler}


def _with_token(event, value):
    event["headers"]["Authorization"] = value
    return event


@pytest.mark.parametrize("header", ["header.payload.signature", "Bearer header.payload.signature"])
def test_a_field_named_for_it_is_given_the_callers_id_token(monkeypatch, header) -> None:
    monkeypatch.setenv("LMA_API_ID_TOKEN_FIELDS", "sendChatMessage")
    seen = {}
    event = _with_token(
        rest_event("sendChatMessage", {"input": {"CallId": "c1", "Message": "hi"}}), header
    )
    answer = _dispatcher(functions=_chat(seen)).handle(event)
    assert answer["statusCode"] == 200, answer
    assert seen["lmaIdToken"] == "header.payload.signature"
    # Beside the payload AppSync's template built, which is unchanged.
    assert set(seen) == {"arguments", "identity", "lmaIdToken"}


def test_no_field_is_given_the_id_token_unless_named(monkeypatch) -> None:
    monkeypatch.delenv("LMA_API_ID_TOKEN_FIELDS", raising=False)
    seen = {}
    event = _with_token(
        rest_event("sendChatMessage", {"input": {"CallId": "c1", "Message": "hi"}}), "tok"
    )
    _dispatcher(functions=_chat(seen)).handle(event)
    assert "lmaIdToken" not in seen
    monkeypatch.setenv("LMA_API_ID_TOKEN_FIELDS", "sendChatMessage")
    seen.clear()
    _dispatcher(functions=_chat(seen)).handle(
        rest_event("sendChatMessage", {"input": {"CallId": "c1", "Message": "hi"}})
    )
    assert "lmaIdToken" not in seen


def test_a_lambda_error_is_answered_as_appsync_types_it_with_the_status_of_its_class() -> None:
    """AppSync reports every error a resolver Lambda raises as Lambda:Unhandled
    (measured against AppSync before it was removed); the class still decides
    the HTTP status."""

    def handler(event, context):
        raise PermissionError("Only Admins may list users")

    route = specs.routes()["fields"]["listUsers"]
    answer = _dispatcher(functions={route["function"]: handler}).handle(
        rest_event("listUsers", role="Admin")
    )
    assert answer["statusCode"] == 403
    error = json.loads(answer["body"])["errors"][0]
    assert error == {"message": "Only Admins may list users", "errorType": "Lambda:Unhandled"}


def test_a_field_whose_function_is_not_deployed_answers_null_as_appsync_does() -> None:
    answer = _dispatcher().handle(rest_event("listUsers", role="Admin"))
    assert answer["statusCode"] == 200
    assert json.loads(answer["body"]) is None


def test_a_templates_unauthorized_is_worded_for_the_field() -> None:
    from lma_api.appsync import AppSyncError  # noqa: PLC0415

    dispatcher = _dispatcher()

    def refuse(*_args, **_kwargs):
        raise AppSyncError("Unauthorized", "Unauthorized")

    dispatcher._port = refuse
    answer = dispatcher.handle(rest_event("getCall", role="User", arguments={"CallId": "c1"}))
    assert answer["statusCode"] == 403
    error = json.loads(answer["body"])["errors"][0]
    assert error["errorType"] == "Unauthorized"
    assert error["message"] == "Not Authorized to access getCall on type Query"


def test_a_next_token_this_api_did_not_issue_is_refused(monkeypatch) -> None:
    import base64

    from lma_api.dynamodb import DataSourceError, _start_key, _token

    monkeypatch.setenv("LMA_API_TOKEN_SECRET", "s3cret")
    good = _token({"PK": {"S": "a"}})
    assert _start_key(good) == {"PK": {"S": "a"}}
    for token in (
        "not base64 !",
        base64.urlsafe_b64encode(b"5").decode(),
        base64.urlsafe_b64encode(b'{"PK": {"S": "a"}}').decode(),
        good.split(".")[0] + ".forged",
    ):
        with pytest.raises(DataSourceError):
            _start_key(token)


def test_no_next_token_is_issued_or_accepted_without_the_secret(monkeypatch) -> None:
    from lma_api.dynamodb import DataSourceError, _start_key, _token

    monkeypatch.setenv("LMA_API_TOKEN_SECRET", "s3cret")
    token = _token({"PK": {"S": "a"}})
    monkeypatch.delenv("LMA_API_TOKEN_SECRET")
    with pytest.raises(DataSourceError):
        _token({"PK": {"S": "a"}})
    with pytest.raises(DataSourceError):
        _start_key(token)


def test_the_lambda_invoker_does_not_retry_a_failure_that_may_have_run_the_resolver() -> None:
    client = boto3.client("lambda", region_name="us-east-1")
    stub = Stubber(client)
    stub.add_client_error("invoke", "ServiceException", http_status_code=500)
    invoker = LambdaInvoker(
        {"F": "arn:aws:lambda:us-east-1:123456789012:function:F"}, client=client
    )
    with stub, pytest.raises(errors.ApiError) as raised:
        invoker.invoke("F", {})
    assert raised.value.status == 500
    stub.assert_no_pending_responses()


def test_a_spec_that_is_not_an_object_is_unavailable(tmp_path, monkeypatch) -> None:
    (tmp_path / "broken.json").write_text("[]")
    monkeypatch.setattr(specs, "SPECS_DIR", tmp_path)
    with pytest.raises(specs.SpecUnavailable):
        specs.load.__wrapped__("broken")


class _Payload(io.BytesIO):
    pass


def test_the_lambda_invoker_reports_a_function_error_by_class() -> None:
    client = boto3.client("lambda", region_name="us-east-1")
    stub = Stubber(client)
    stub.add_response(
        "invoke",
        {
            "StatusCode": 200,
            "FunctionError": "Unhandled",
            "Payload": _Payload(
                json.dumps({"errorType": "ValidationError", "errorMessage": "bad"}).encode()
            ),
        },
    )
    invoker = LambdaInvoker(
        {"F": "arn:aws:lambda:us-east-1:123456789012:function:F"}, client=client
    )
    with stub, pytest.raises(ops.LambdaError) as raised:
        invoker.invoke("F", {"a": 1})
    assert raised.value.error_type == "ValidationError" and raised.value.message == "bad"


def test_a_mutation_that_feeds_subscriptions_is_published_and_failures_are_contained() -> None:
    published = []

    class Publisher:
        def publish(self, field, value):
            published.append((field, value))
            raise RuntimeError("the realtime table is unavailable")

        def revoke_meetings(self, meetings):
            raise AssertionError("not a sharing change")

        def count_failures(self, failures=1):
            published.append(("failures", failures))

    route = specs.routes()["fields"]["updateCallMeetingContext"]

    def handler(event, context):
        return {"CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}

    dispatcher = _dispatcher(functions={route["function"]: handler})
    dispatcher.publisher = Publisher()
    answer = dispatcher.handle(
        rest_event("updateCallMeetingContext", {"input": {"CallId": "c1", "MeetingContext": "x"}})
    )
    assert answer["statusCode"] == 200, answer
    assert published == [
        ("updateCallMeetingContext", {"CallId": "c1", "Owner": OWNER, "SharedWith": f"[{LISTED}]"}),
        ("failures", 1),
    ]


def test_a_deletion_closes_subscriptions_only_for_meetings_that_are_gone() -> None:
    revoked = []

    class Publisher:
        def publish(self, field, value):
            pass

        def revoke_meetings(self, meetings):
            revoked.extend(meetings)

        def count_failures(self, failures=1):
            raise AssertionError("nothing failed")

    client, stub = _dynamodb()
    for call_id, item in (
        ("c1", None),
        ("c2", {"PK": {"S": "c#c2"}, "SK": {"S": "c#c2"}, "Owner": {"S": OWNER}}),
    ):
        stub.add_response(
            "get_item",
            {"Item": item} if item else {},
            {
                "TableName": "events",
                "Key": {"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
                "ConsistentRead": True,
            },
        )
    route = specs.routes()["fields"]["deleteMeetings"]
    dispatcher = _dispatcher(
        client, functions={route["function"]: lambda event, context: {"Result": "1 of 2 deleted"}}
    )
    dispatcher.publisher = Publisher()
    calls = [{"CallId": c, "ListPK": "cls#x", "ListSK": f"ts#x#id#{c}"} for c in ("c1", "c2")]
    with stub:
        answer = dispatcher.handle(rest_event("deleteMeetings", {"input": {"Calls": calls}}))
    assert answer["statusCode"] == 200, answer
    assert [(c, m is None) for c, m in revoked] == [("c1", True), ("c2", False)]


def test_the_allowed_origin_is_answered_when_configured(monkeypatch) -> None:
    from lma_api.dispatcher import response

    assert response(200, {}, "https://any.example")["headers"]["Access-Control-Allow-Origin"] == "*"
    monkeypatch.setenv("LMA_API_ALLOWED_ORIGINS", "https://ui.example")
    assert (
        response(200, {}, "https://ui.example")["headers"]["Access-Control-Allow-Origin"]
        == "https://ui.example"
    )
    assert (
        "Access-Control-Allow-Origin" not in response(200, {}, "https://other.example")["headers"]
    )


# ── AWS scalar formats ──────────────────────────────────────────────────────

ACCEPTED_FORMATS = {
    "AWSDateTime": [
        "2000-01-01T00:00:00.000Z",
        "2026-12-24T03:41:49.066391+00:00",
        "2026-12-24T03:41Z",
    ],
    "AWSDate": ["2000-01-01", "2000-01-01+05:30"],
    "AWSTime": ["00:00:00.000Z", "12:30", "23:59:59.999999999-08:00"],
    "AWSEmail": ["nobody@example.invalid"],
    "AWSURL": ["https://example.invalid/", "mailto:nobody@example.invalid"],
    "AWSPhone": ["+10000000000", "+1 (206) 555-0100", "555-0100"],
    "AWSIPAddress": ["127.0.0.1", "10.0.0.0/16", "::1", "2001:db8::/32"],
}
REFUSED_FORMATS = {
    "AWSDateTime": ["yesterday", "2000-01-01T00:00:00", "2000-13-01T00:00:00Z", "2000-01-01"],
    "AWSDate": ["2000-02-30", "01/01/2000"],
    "AWSTime": ["25:00", "noon"],
    "AWSEmail": ["nobody", "a@b@c"],
    "AWSURL": ["example.invalid", ""],
    "AWSPhone": ["call me", ""],
    "AWSIPAddress": ["300.1.1.1", "localhost"],
}


@pytest.mark.parametrize(
    ("scalar", "value"), [(s, v) for s, values in ACCEPTED_FORMATS.items() for v in values]
)
def test_a_value_in_its_aws_scalar_format_is_accepted(scalar, value) -> None:
    assert validation.FORMATS[scalar](value)


@pytest.mark.parametrize(
    ("scalar", "value"), [(s, v) for s, values in REFUSED_FORMATS.items() for v in values]
)
def test_a_value_not_in_its_aws_scalar_format_is_refused(scalar, value) -> None:
    assert not validation.FORMATS[scalar](value)


def test_an_argument_not_in_its_scalar_format_is_refused_before_the_resolver() -> None:
    with pytest.raises(errors.ApiError) as refused:
        validation.validate_arguments(
            "listCallsDateRange",
            {"startDateTime": "yesterday", "endDateTime": "2000-01-01T00:00:00Z"},
        )
    assert refused.value.status == 400 and refused.value.error_type == "ValidationError"
    assert "startDateTime" in refused.value.message and "AWSDateTime" in refused.value.message


def test_a_list_in_a_string_field_is_written_as_appsync_writes_it() -> None:
    """Measured on a deployed stack: getCall's SharedWith (a String) of a stored
    list reads "[a, b]" from AppSync."""
    item = {"CallId": "c1", "SharedWith": ["a@example.com", "b@example.com"], "Status": "STARTED"}
    value = projection.project_field({**item}, "getCall", auth_mode="iam").value
    assert value["SharedWith"] == "[a@example.com, b@example.com]"
    assert projection._text({"k": True, "n": [1, None]}) == "{k=true, n=[1, null]}"


# ── changesSince (a field only the REST API serves) ─────────────────────────


def _journal_dispatcher(meeting: dict | None):
    from lma_realtime.publisher import Publisher as RealtimePublisher
    from lma_realtime.sender import RecordingSender
    from lma_realtime.store import MemoryStore

    store = MemoryStore()
    dispatcher = _dispatcher()
    dispatcher.publisher = RealtimePublisher(store, RecordingSender())
    dispatcher._meeting = lambda call_id: meeting if call_id == "c1" else None
    rows: dict = {}
    dispatcher._read_items = lambda table, item_keys: [
        rows[(table, k["PK"], k["SK"])] for k in item_keys if (table, k["PK"], k["SK"]) in rows
    ]
    store.rows = rows  # the source tables, (table, PK, SK) -> item
    return dispatcher, store


def _written(store, item: dict) -> dict:
    """``item`` stored in the EventSourcingTable the journal's references name."""
    store.rows[("EventSourcingTable", item["PK"], item["SK"])] = item
    return item


def _segment(**extra) -> dict:
    return {
        "PK": "trs#c1",
        "SK": "s#s1",
        "CallId": "c1",
        "SegmentId": "s1",
        "Channel": "CALLER",
        "Transcript": "hello",
        "IsPartial": False,
        "Owner": OWNER,
        "SharedWith": [LISTED],
        **extra,
    }


def test_changes_since_is_routed_natively_and_has_no_appsync_resolver() -> None:
    route = specs.routes()["fields"]["changesSince"]
    assert route == {"type": "Query", "route": "native", "handler": "realtime.changes_since"}
    entry = specs.rbac_manifest()["fields"]["changesSince"]
    assert set(entry["cognito"]) == {"Admin", "User", "Participant"} and not entry["iam"]


def test_changes_since_answers_the_head_then_what_was_published_after_it() -> None:
    meeting = {"CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}
    dispatcher, store = _journal_dispatcher(meeting)
    head = dispatcher.handle(rest_event("changesSince", {"CallId": "c1"}, username=LISTED))
    assert head["statusCode"] == 200, head
    first = json.loads(head["body"])
    assert first["items"] == [] and first["more"] is False and first["cursor"]

    dispatcher.publisher.publish("addTranscriptSegment", _written(store, _segment()))
    answer = dispatcher.handle(
        rest_event(
            "changesSince",
            {"CallId": "c1", "Since": first["cursor"], "Fields": ["onAddTranscriptSegment"]},
            username=LISTED,
        )
    )
    assert answer["statusCode"] == 200, answer
    page = json.loads(answer["body"])
    assert [item["field"] for item in page["items"]] == ["onAddTranscriptSegment"]
    data = json.loads(page["items"][0]["data"])  # AWSJSON: JSON text
    assert data["SegmentId"] == "s1" and data["Transcript"] == "hello"
    assert page["cursor"] == page["items"][0]["seq"]


def test_changes_since_refuses_a_meeting_the_caller_may_not_read() -> None:
    meeting = {"CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}
    dispatcher, _ = _journal_dispatcher(meeting)
    for username, call_id in (("carol@example.com", "c1"), (OWNER, "missing")):
        answer = dispatcher.handle(
            rest_event("changesSince", {"CallId": call_id}, username=username)
        )
        assert answer["statusCode"] == 401 or answer["statusCode"] == 403, answer
        assert json.loads(answer["body"])["errors"][0]["errorType"] == "Unauthorized"


def test_changes_since_gives_a_participant_only_their_own_view() -> None:
    meeting = {"CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}
    dispatcher, store = _journal_dispatcher(meeting)
    head = json.loads(
        dispatcher.handle(
            rest_event("changesSince", {"CallId": "c1"}, username=LISTED, role="Participant")
        )["body"]
    )["cursor"]
    dispatcher.publisher.publish("addTranscriptSegment", _written(store, _segment()))
    page = json.loads(
        dispatcher.handle(
            rest_event(
                "changesSince",
                {"CallId": "c1", "Since": head},
                username=LISTED,
                role="Participant",
            )
        )["body"]
    )
    assert {item["field"] for item in page["items"]} == {"onAddParticipantTranscriptSegment"}
    # The owner of a meeting is not a Participant entry: refused.
    refused = dispatcher.handle(
        rest_event("changesSince", {"CallId": "c1"}, username=OWNER, role="Participant")
    )
    assert json.loads(refused["body"])["errors"][0]["errorType"] == "Unauthorized"


def test_changes_since_needs_a_meeting_or_the_list_scope() -> None:
    meeting = {"CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}
    dispatcher, _ = _journal_dispatcher(meeting)
    bad = dispatcher.handle(rest_event("changesSince", {}))
    assert bad["statusCode"] == 400, bad
    listed = dispatcher.handle(rest_event("changesSince", {"Scope": "list"}))
    assert listed["statusCode"] == 200, listed


def test_changes_since_without_the_realtime_table_is_not_served() -> None:
    answer = _dispatcher().handle(rest_event("changesSince", {"Scope": "list"}))
    assert answer["statusCode"] == 404, answer


def test_an_untyped_template_error_is_a_refused_request_not_a_server_failure() -> None:
    assert errors.ApiError("The meeting has already ended").status == 400
    assert errors.status_for(None) == 400
    assert errors.internal().status == 500


def test_changes_since_answers_nothing_of_a_segment_deleted_since() -> None:
    meeting = {"CallId": "c1", "Owner": OWNER, "SharedWith": [LISTED]}
    dispatcher, store = _journal_dispatcher(meeting)
    since = f"{int(time.time() * 1000) - 1000:013d}-"
    dispatcher.publisher.publish("addTranscriptSegment", _written(store, _segment()))
    store.rows.clear()  # the transcript deleted (deleteTranscriptSegment, transcript deletion)
    page = json.loads(
        dispatcher.handle(
            rest_event("changesSince", {"CallId": "c1", "Since": since}, username=LISTED)
        )["body"]
    )
    assert page["items"] == [] and page["cursor"] > since
    assert "hello" not in json.dumps(list(store.items.values()))


def test_the_referenced_items_are_read_consistently_in_batches_and_unprocessed_keys_again() -> None:
    client, stub = _dynamodb()
    dispatcher = _dispatcher(client)
    keys = [{"PK": "trs#c1", "SK": f"s#{i}"} for i in range(150)]
    wire = [{"PK": {"S": k["PK"]}, "SK": {"S": k["SK"]}} for k in keys]
    found = {"PK": {"S": "trs#c1"}, "SK": {"S": "s#0"}, "Transcript": {"S": "hi"}}
    stub.add_response(
        "batch_get_item",
        {"Responses": {"events": [found]}, "UnprocessedKeys": {"events": {"Keys": wire[1:2]}}},
        {"RequestItems": {"events": {"Keys": wire[:100], "ConsistentRead": True}}},
    )
    stub.add_response(
        "batch_get_item",
        {"Responses": {"events": []}},
        {"RequestItems": {"events": {"Keys": wire[1:2], "ConsistentRead": True}}},
    )
    stub.add_response(
        "batch_get_item",
        {"Responses": {"events": []}},
        {"RequestItems": {"events": {"Keys": wire[100:], "ConsistentRead": True}}},
    )
    with stub:
        items = dispatcher._read_items("EventSourcingTable", keys)
    assert items == [{"PK": "trs#c1", "SK": "s#0", "Transcript": "hi"}]


def test_items_still_unread_after_every_attempt_fail_the_read(monkeypatch) -> None:
    client, stub = _dynamodb()
    dispatcher = _dispatcher(client)
    slept: list = []
    monkeypatch.setattr(time, "sleep", slept.append)
    wire = [{"PK": {"S": "trs#c1"}, "SK": {"S": "s#0"}}]
    for _ in range(Dispatcher.BATCH_ATTEMPTS):
        stub.add_response(
            "batch_get_item",
            {"Responses": {"events": []}, "UnprocessedKeys": {"events": {"Keys": wire}}},
        )
    with stub, pytest.raises(errors.ApiError) as raised:
        dispatcher._read_items("EventSourcingTable", [{"PK": "trs#c1", "SK": "s#0"}])
    assert raised.value.status == 503
    assert len(slept) == Dispatcher.BATCH_ATTEMPTS - 1  # none after the last attempt


@pytest.mark.parametrize(
    "code, status", [(404, 404), (403, 403), (400, 400), (500, None), (None, None)]
)
def test_a_backends_own_4xx_status_is_the_answers_status(code, status) -> None:
    from lma_api import payloads
    from lma_api.appsync import AppSyncError

    result = {"statusCode": code, "body": {"error": "Virtual Participant x not found"}}
    with pytest.raises(AppSyncError) as raised:
        payloads.vp_status_body(result, None)
    assert raised.value.status == status
    assert raised.value.error_type == "InternalError"  # unchanged, as AppSync reported it


def test_an_id_argument_over_the_key_bound_is_refused_as_invalid() -> None:
    from lma_api.validation import MAX_ID_BYTES, validate_arguments

    assert validate_arguments("getCall", {"CallId": "é" * (MAX_ID_BYTES // 2)})["CallId"]
    with pytest.raises(errors.ApiError) as raised:
        validate_arguments("getCall", {"CallId": "x" * (MAX_ID_BYTES + 1)})
    assert raised.value.status == 400


def test_a_key_field_may_hold_a_full_length_id_and_its_prefix() -> None:
    from lma_api.validation import MAX_ID_BYTES, MAX_KEY_BYTES, validate_arguments

    long_id = "x" * MAX_ID_BYTES
    call = {
        "CallId": long_id,
        "ListPK": "cls#2026-01-01#s#00",
        "ListSK": f"ts#2026-01-01T00:00:00.000Z#id#{long_id}",
        "ExpectedSharedWith": [],
    }
    args = validate_arguments(
        "shareMeetings", {"input": {"Calls": [call], "MeetingRecipients": "a@example.com"}}
    )
    assert args["input"]["Calls"][0]["ListSK"].endswith(long_id)
    with pytest.raises(errors.ApiError):
        validate_arguments(
            "shareMeetings",
            {
                "input": {
                    "Calls": [{**call, "ListSK": "x" * (MAX_KEY_BYTES + 1)}],
                    "MeetingRecipients": "a",
                }
            },
        )
