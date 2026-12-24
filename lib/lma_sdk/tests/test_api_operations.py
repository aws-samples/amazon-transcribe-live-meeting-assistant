# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""Unit tests for client.api (and client.appsync, the same object).

No AWS: botocore's HTTP send is replaced, the credentials are static and the
stack outputs are given.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from botocore.credentials import Credentials

from lma_sdk.exceptions import LMAApiError, LMAAppSyncError, LMAConfigurationError
from lma_sdk.models.stack import StackOutput
from lma_sdk.operations import api as api_module
from lma_sdk.operations.appsync import AppSyncOperations

APPSYNC_URL = "https://abc123.appsync-api.us-west-2.amazonaws.com/graphql"
API_URL = "https://r3st4p1.execute-api.us-west-2.amazonaws.com/prod"


@pytest.fixture
def stack(client, monkeypatch):
    client.session.get_credentials.return_value = Credentials("AKIDEXAMPLE", "secret", "token")
    outputs = {
        "LocalUITestingEnv": StackOutput(
            key="LocalUITestingEnv", value=f"VITE_X=1 VITE_APPSYNC_GRAPHQL_URL={APPSYNC_URL}"
        ),
        "ApiBaseUrl": StackOutput(key="ApiBaseUrl", value=API_URL + "/"),
    }
    stack_ops = MagicMock()
    stack_ops.outputs.return_value = outputs
    client._stack_ops = stack_ops
    monkeypatch.delenv("LMA_API_TRANSPORT", raising=False)
    monkeypatch.delenv("LMA_API_URL", raising=False)
    return outputs


@pytest.fixture
def sent(monkeypatch):
    """Requests sent, answered from ``sent.answers`` as (status, body)."""

    class Sent(list):
        answers: list = []

    record = Sent()

    def send(self, request):  # noqa: ARG001
        record.append(
            {
                "url": request.url,
                "body": json.loads(request.body),
                "auth": request.headers["Authorization"],
            }
        )
        status, body = record.answers.pop(0)
        response = MagicMock()
        response.status_code = status
        response.text = body if isinstance(body, str) else json.dumps(body)
        return response

    monkeypatch.setattr(api_module.botocore.httpsession.URLLib3Session, "send", send)
    return record


def test_appsync_is_the_same_object_as_api(client):
    assert client.appsync is client.api
    assert AppSyncOperations is api_module.ApiOperations


def test_default_transport_is_rest_on_a_stack_with_the_rest_api(client, stack, sent):
    sent.answers = [(200, {"CallId": "c", "Owner": "o"})]
    query = "query ($c: ID!) { getCall(CallId: $c) { CallId } }"
    assert client.api.transport == "rest"
    assert client.api.graphql(query, {"c": "c"}) == {"getCall": {"CallId": "c"}}
    assert sent[0]["url"] == f"{API_URL}/iam/op/getCall"


def test_default_transport_is_rest_when_the_rest_url_is_given(client, stack, sent, monkeypatch):
    del stack["ApiBaseUrl"]
    monkeypatch.setenv("LMA_API_URL", API_URL)
    assert client.api.transport == "rest"


def test_default_transport_posts_the_document_to_appsync_on_an_older_stack(client, stack, sent):
    del stack["ApiBaseUrl"]
    sent.answers = [(200, {"data": {"getCall": {"CallId": "c"}}})]
    query = "query ($c: ID!) { getCall(CallId: $c) { CallId } }"
    assert client.api.graphql(query, {"c": "c"}) == {"getCall": {"CallId": "c"}}
    assert sent[0]["url"] == APPSYNC_URL
    assert sent[0]["body"] == {"query": query, "variables": {"c": "c"}}
    assert "/us-west-2/appsync/aws4_request" in sent[0]["auth"]


def test_an_explicit_appsync_transport_wins(client, stack, sent, monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "appsync")
    sent.answers = [(200, {"data": {"getCall": None}})]
    client.api.graphql("query { getCall(CallId: \"c\") { CallId } }")
    assert sent[0]["url"] == APPSYNC_URL
    assert client._stack_ops.outputs.call_count == 1  # the URL lookup only


def test_appsync_errors_raise_with_their_type(client, stack, sent, monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "appsync")
    sent.answers = [(200, {"data": None, "errors": [{"message": "no", "errorType": "MeetingNotFound"}]})]
    with pytest.raises(LMAAppSyncError) as raised:
        client.appsync.graphql("query { getCall(CallId: \"c\") { CallId } }")
    assert isinstance(raised.value, LMAApiError)
    assert raised.value.error_type == "MeetingNotFound"


def test_rest_transport_posts_the_field_to_the_iam_route(client, stack, sent, monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    sent.answers = [(200, {"CallId": "c", "Owner": "o", "SharedWith": ["x"]})]
    data = client.api.graphql(
        "mutation ($input: ShareCallInput!) { shareCall(input: $input) { CallId Owner } }",
        {"input": {"CallId": "c"}},
    )
    assert data == {"shareCall": {"CallId": "c", "Owner": "o"}}
    assert sent[0]["url"] == f"{API_URL}/iam/op/shareCall"
    assert sent[0]["body"] == {"arguments": {"input": {"CallId": "c"}}}
    assert "/us-west-2/execute-api/aws4_request" in sent[0]["auth"]


def test_rest_errors_raise_with_their_type(client, stack, sent, monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    sent.answers = [(403, {"errors": [{"message": "Not Authorized to access x", "errorType": "Unauthorized"}]})]
    with pytest.raises(LMAApiError) as raised:
        client.api.graphql("query { getCall(CallId: \"c\") { CallId } }")
    assert raised.value.error_type == "Unauthorized"
    assert raised.value.details["status"] == 403


def test_call_answers_the_whole_value(client, stack, sent):
    sent.answers = [(200, {"CallId": "c", "Owner": "o"})]
    assert client.api.call("getCall", {"CallId": "c"}) == {"CallId": "c", "Owner": "o"}
    assert sent[0]["url"] == f"{API_URL}/iam/op/getCall"


def test_the_rest_url_can_come_from_the_environment(client, stack, sent, monkeypatch):
    monkeypatch.setenv("LMA_API_URL", "https://other.execute-api.eu-west-1.amazonaws.com/live")
    sent.answers = [(200, None)]
    assert client.api.call("getCall", {"CallId": "c"}) is None
    assert sent[0]["url"] == "https://other.execute-api.eu-west-1.amazonaws.com/live/iam/op/getCall"
    assert "/eu-west-1/execute-api/aws4_request" in sent[0]["auth"]


def test_a_stack_without_the_rest_api_says_so(client, stack, sent):
    del stack["ApiBaseUrl"]
    with pytest.raises(LMAConfigurationError):
        client.api.call("getCall", {"CallId": "c"})


def test_rest_refuses_a_document_it_cannot_serve(client, stack, sent, monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    with pytest.raises(LMAConfigurationError):
        client.api.graphql("query { a b }")
    with pytest.raises(LMAConfigurationError):
        client.api.graphql("subscription { onUpdateCall { CallId } }")


def test_an_unknown_transport_is_refused(client, stack, monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "inprocess")
    with pytest.raises(LMAConfigurationError):
        client.api.graphql("query { a }")


def test_the_signing_region_comes_from_the_host_in_any_partition():
    assert api_module._region_of("abc.execute-api.cn-north-1.amazonaws.com.cn", "us-east-1") == "cn-north-1"
    assert api_module._region_of("abc.appsync-api.us-gov-west-1.amazonaws.com", "us-east-1") == "us-gov-west-1"
    assert api_module._region_of("example.com", "eu-west-1") == "eu-west-1"
