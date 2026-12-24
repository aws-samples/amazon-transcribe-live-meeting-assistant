# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting assistant's gql client.

A mutation reaches the REST API's IAM route through lma_api_client and its
answer comes back as gql gives it. No AWS: the HTTP send is replaced,
credentials are static.
"""

from __future__ import annotations

import json
import sys

import pytest

try:
    from gql import gql
except ModuleNotFoundError as exc:  # pragma: no cover - depends on the environment
    pytest.skip(f"needs gql; {exc.name} is not installed.", allow_module_level=True)

import lma_api_client
from lma_api_client.gql_transport import LmaApiSyncTransport

sys.modules.pop("asst_gql_client", None)
import asst_gql_client  # noqa: E402

API_URL = "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod"


def test_default_transport_is_rest(monkeypatch):
    monkeypatch.delenv("LMA_API_TRANSPORT", raising=False)
    monkeypatch.setenv("LMA_API_URL", API_URL)
    client = asst_gql_client.AppsyncRequestsGqlClient(fetch_schema_from_transport=False)
    assert isinstance(client.transport, LmaApiSyncTransport)
    assert client.lma_api_transport == "rest"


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
    client = asst_gql_client.AppsyncRequestsGqlClient(fetch_schema_from_transport=False)
    result = client.execute(
        gql("mutation ($input: ToggleVNCPreviewInput!) { toggleVNCPreview(input: $input) { CallId Success } }"),
        variable_values={"input": {"CallId": "c1", "Show": True}},
    )
    assert result == {"toggleVNCPreview": {"CallId": "c1", "Success": True}}
    assert sent[0]["url"] == f"{API_URL}/iam/op/toggleVNCPreview"
    assert sent[0]["body"] == {"arguments": {"input": {"CallId": "c1", "Show": True}}}
    assert "/execute-api/aws4_request" in sent[0]["auth"]


def test_the_appsync_transport_is_refused(monkeypatch):
    monkeypatch.setenv("LMA_API_TRANSPORT", "appsync")
    with pytest.raises(ValueError):
        asst_gql_client.AppsyncRequestsGqlClient()


def test_without_the_configuration_layer_there_is_no_client_and_it_says_so(monkeypatch, caplog):
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    monkeypatch.setitem(sys.modules, "lma_api_client", None)  # import fails
    with caplog.at_level("WARNING"), pytest.raises(RuntimeError):
        asst_gql_client.AppsyncRequestsGqlClient()
    assert "needs the configuration layer" in caplog.text
