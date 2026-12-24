# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The appsync_utils gql clients on each LMA_API_TRANSPORT.

Both are built on ``lma_api_client``'s transports. With ``rest`` (the default)
a gql DSL document built from
the bundled schema reaches the REST API's IAM route as one field with its
arguments, and its answer, or its error, comes back as gql gives it. No AWS:
the HTTP send is replaced and the credentials are static.
"""

from __future__ import annotations

import asyncio
import json

import lma_api_client
import pytest

try:
    from gql.dsl import DSLMutation, DSLQuery, DSLSchema, dsl_gql
    from gql.transport.exceptions import TransportQueryError
except ModuleNotFoundError as exc:  # pragma: no cover - depends on the environment
    pytest.skip(f"needs gql; {exc.name} is not installed.", allow_module_level=True)

from appsync_utils import AppsyncAioGqlClient, AppsyncRequestsGqlClient  # noqa: E402
from appsync_utils.lma_api_transport import (  # noqa: E402
    LmaApiAsyncTransport,
    LmaApiSyncTransport,
    schema_sdl,
)

API_URL = "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod"


@pytest.fixture(name="sent")
def _sent(monkeypatch):
    """Requests the REST transport sends, answered from ``sent.answers``."""

    class Sent(list):
        answers: list = []

    sent = Sent()

    def send(method, url, body, headers, timeout):
        sent.append(
            {"url": url, "body": json.loads(body), "auth": headers.get("Authorization", "")}
        )
        status, answer = sent.answers.pop(0)
        return status, json.dumps(answer).encode()

    monkeypatch.setattr(lma_api_client, "_urllib3_send", send)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("LMA_API_URL", API_URL)
    return sent


def test_default_transport_is_rest(monkeypatch, sent):
    monkeypatch.delenv("LMA_API_TRANSPORT", raising=False)
    aio = AppsyncAioGqlClient(fetch_schema_from_transport=True)
    assert isinstance(aio.transport, LmaApiAsyncTransport)
    sync = AppsyncRequestsGqlClient(fetch_schema_from_transport=True)
    assert isinstance(sync.transport, LmaApiSyncTransport)
    assert aio.lma_api_transport == sync.lma_api_transport == "rest"


def test_appsync_transport_is_refused(monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "appsync")
    with pytest.raises(ValueError):
        AppsyncRequestsGqlClient()


def test_bundled_schema_builds_with_gql():
    from gql import Client  # pylint: disable=import-outside-toplevel

    schema = Client(schema=schema_sdl()).schema
    assert "updateCallStatus" in schema.mutation_type.fields
    assert "getCall" in schema.query_type.fields
    assert schema.get_type("AWSJSON") is not None


def test_sync_client_sends_a_dsl_mutation_to_the_iam_route(monkeypatch, sent):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    client = AppsyncRequestsGqlClient(fetch_schema_from_transport=True)
    assert isinstance(client.transport, LmaApiSyncTransport)
    assert client.schema is not None and client.fetch_schema_from_transport is False
    sent.answers = [(200, {"CallId": "c1", "Status": "ENDED", "Owner": "o"})]
    with client as session:
        ds = DSLSchema(session.client.schema)
        mutation = dsl_gql(
            DSLMutation(
                ds.Mutation.updateCallStatus.args(input={"CallId": "c1", "Status": "ENDED"}).select(
                    ds.Call.CallId, ds.Call.Status
                )
            )
        )
        result = session.execute(mutation)
    assert result == {"updateCallStatus": {"CallId": "c1", "Status": "ENDED"}}
    assert sent[0]["url"] == f"{API_URL}/iam/op/updateCallStatus"
    assert sent[0]["body"] == {"arguments": {"input": {"CallId": "c1", "Status": "ENDED"}}}
    assert "/execute-api/aws4_request" in sent[0]["auth"]


def test_sync_client_raises_gql_error_for_an_api_error(monkeypatch, sent):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    client = AppsyncRequestsGqlClient(fetch_schema_from_transport=True)
    sent.answers = [
        (
            400,
            {
                "errors": [
                    {
                        "message": "The conditional request failed",
                        "errorType": "DynamoDB:ConditionalCheckFailedException",
                    }
                ]
            },
        )
    ]
    with client as session:
        ds = DSLSchema(session.client.schema)
        query = dsl_gql(DSLQuery(ds.Query.getCall.args(CallId="c1").select(ds.Call.CallId)))
        with pytest.raises(TransportQueryError) as raised:
            session.execute(query)
    assert raised.value.errors[0]["errorType"] == "DynamoDB:ConditionalCheckFailedException"
    assert "conditional request failed" in str(raised.value)


def test_async_client_sends_through_the_rest_api(monkeypatch, sent):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    client = AppsyncAioGqlClient(fetch_schema_from_transport=True)
    assert isinstance(client.transport, LmaApiAsyncTransport)
    sent.answers = [(200, {"CallId": "c1"}), (200, {"CallId": "c2"})]

    async def run():
        async with client as session:
            ds = DSLSchema(session.client.schema)
            queries = [
                dsl_gql(DSLQuery(ds.Query.getCall.args(CallId=call_id).select(ds.Call.CallId)))
                for call_id in ("c1", "c2")
            ]
            return await asyncio.gather(*(session.execute(q) for q in queries))

    results = asyncio.run(run())
    assert sorted(r["getCall"]["CallId"] for r in results) == ["c1", "c2"]
    assert sorted(s["body"]["arguments"]["CallId"] for s in sent) == ["c1", "c2"]


def test_explicit_transport_overrides_the_environment(monkeypatch, sent):
    monkeypatch.setenv("LMA_API_TRANSPORT", "inprocess")
    client = AppsyncRequestsGqlClient(api_transport="rest")
    assert isinstance(client.transport, LmaApiSyncTransport)
