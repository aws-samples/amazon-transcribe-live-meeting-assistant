# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting assistant's gql client on each LMA_API_TRANSPORT.

AppSync by default (gql's requests transport); with ``rest``, a mutation
reaches the REST API's IAM route through lma_api_client and its answer comes
back as gql gives it. No AWS: the HTTP send is replaced, credentials are static.
"""

from __future__ import annotations

import json
import sys
from unittest import mock

import pytest

try:
    from gql import gql
except ModuleNotFoundError as exc:  # pragma: no cover - depends on the environment
    pytest.skip(f"needs gql; {exc.name} is not installed.", allow_module_level=True)

import lma_api_client

# gql's requests transport needs requests_toolbelt, which the test environment
# does not install; with the default transport the client is built on this.
REQUESTS = mock.MagicMock(name="gql.transport.requests")
with mock.patch.dict(sys.modules, {"gql.transport.requests": REQUESTS}):
    sys.modules.pop("asst_gql_client", None)
    import asst_gql_client  # noqa: E402

APPSYNC_URL = "https://abc123.appsync-api.us-east-1.amazonaws.com/graphql"
API_URL = "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod"


def test_default_transport_is_appsync(monkeypatch):
    monkeypatch.delenv("LMA_API_TRANSPORT", raising=False)
    client = asst_gql_client.AppsyncRequestsGqlClient(url=APPSYNC_URL, fetch_schema_from_transport=False)
    assert client.transport is REQUESTS.RequestsHTTPTransport.return_value
    assert client.lma_api_transport == "appsync"


def test_rest_transport_sends_the_mutation_to_the_iam_route(monkeypatch):
    sent = []

    def send(method, url, body, headers, timeout):
        sent.append({"url": url, "body": json.loads(body), "auth": headers["Authorization"]})
        return 200, json.dumps({"CallId": "c1", "Action": "open", "Success": True, "Timestamp": "t"}).encode()

    monkeypatch.setattr(lma_api_client, "_urllib3_send", send)
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    monkeypatch.setenv("LMA_API_URL", API_URL)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    client = asst_gql_client.AppsyncRequestsGqlClient(url=APPSYNC_URL, fetch_schema_from_transport=False)
    result = client.execute(
        gql("mutation ($input: ToggleVNCPreviewInput!) { toggleVNCPreview(input: $input) { CallId Success } }"),
        variable_values={"input": {"CallId": "c1", "Show": True}},
    )
    assert result == {"toggleVNCPreview": {"CallId": "c1", "Success": True}}
    assert sent[0]["url"] == f"{API_URL}/iam/op/toggleVNCPreview"
    assert sent[0]["body"] == {"arguments": {"input": {"CallId": "c1", "Show": True}}}
    assert "/execute-api/aws4_request" in sent[0]["auth"]


def test_without_the_configuration_layer_it_is_appsync_and_says_so(monkeypatch, caplog):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    monkeypatch.setitem(sys.modules, "lma_api_client", None)  # import fails
    with caplog.at_level("WARNING"):
        client = asst_gql_client.AppsyncRequestsGqlClient(url=APPSYNC_URL)
    assert client.lma_api_transport == "appsync"
    assert "needs the configuration layer" in caplog.text
