# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests of lma_api_client: the document reader and each transport.

No AWS: requests go to a recording sender, credentials are static, and the
in-process dispatcher is a stand-in (the dispatcher itself is tested in
lma_api/test_lma_api.py).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from botocore.credentials import Credentials

import lma_api_client as client_module
from lma_api_client import Client, DocumentError, LmaApiError, transport_name
from lma_api_client.document import parse_root_field, select

REPO = Path(__file__).resolve().parents[5]
APPSYNC_URL = "https://abc123.appsync-api.us-west-2.amazonaws.com/graphql"
API_URL = "https://r3st4p1.execute-api.us-west-2.amazonaws.com/prod/"
#: An assumed-role ARN, assembled so that no account id appears as one literal.
ACCOUNT = "1" * 12
ROLE_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/Fn-role/fn"


class _Session:
    def get_credentials(self):
        return Credentials("AKIDEXAMPLE", "secret", "token")


class Recorder:
    """An HttpSender answering with queued (status, body) pairs."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, method, url, body, headers, timeout):
        self.requests.append(
            {
                "method": method,
                "url": url,
                "body": json.loads(body),
                "headers": headers,
                "timeout": timeout,
            }
        )
        status, answer = self.answers.pop(0)
        raw = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return status, raw


def _client(transport, send, **kwargs):
    if transport == "inprocess":
        kwargs.setdefault("allowed_fields", "*")
    return Client(
        transport, appsync_url=APPSYNC_URL, api_url=API_URL, session=_Session(), send=send, **kwargs
    )


# ── the document reader ─────────────────────────────────────────────────────


def test_reads_root_field_arguments_from_variables_and_literals():
    root = parse_root_field(
        """
        # a comment
        mutation Update($input: UpdateCallAggregationInput!, $n: Int = 3, $unused: String) {
          updateCallAggregation(input: $input, limit: $n, mode: FAST, tags: ["a", $missing], flag: true) {
            CallId
            total: TotalConversationDurationMillis
            Agent { Name }
          }
        }
        """,
        {"input": {"CallId": "c1"}},
    )
    assert root.operation == "mutation"
    assert root.name == "updateCallAggregation"
    assert root.arguments == {
        "input": {"CallId": "c1"},
        "limit": 3,
        "mode": "FAST",
        "tags": ["a", None],
        "flag": True,
    }
    assert [f.key for f in root.selections] == ["CallId", "total", "Agent"]


def test_variable_not_given_is_left_out_and_explicit_null_kept():
    root = parse_root_field(
        "query ($a: ID, $b: ID) { getCall(CallId: $a, Other: $b, In: {x: $a, y: $b, z: 1}) { CallId } }",
        {"b": None},
    )
    assert root.arguments == {"Other": None, "In": {"y": None, "z": 1}}


def test_strings_escapes_and_block_strings():
    root = parse_root_field(
        'mutation { addChatToken(a: "q\\"\\u00e9\\ud83d\\ude00\\n", b: """\n    line one\n      two\n    """, c: -1.5e2) { CallId } }'
    )
    assert root.arguments == {"a": 'q"é😀\n', "b": "line one\n  two", "c": -150.0}


def test_anonymous_query_shorthand():
    root = parse_root_field('{ getCall(CallId: "x") { CallId } }')
    assert (root.operation, root.name, root.arguments) == ("query", "getCall", {"CallId": "x"})


@pytest.mark.parametrize(
    "document",
    [
        "query { a { x } b { y } }",
        'query { other: getCall(CallId: "x") { CallId } }',
        "query { ...F } fragment F on Query { getCall { CallId } }",
        "query { getCall { ...F } } fragment F on Call { CallId }",
        "query A { a } query B { b }",
        "",
        "query { getCall(CallId: ) }",
    ],
)
def test_refuses_documents_the_rest_api_cannot_serve(document):
    with pytest.raises(DocumentError):
        parse_root_field(document)


def test_inline_fragments_merge_into_the_selection():
    root = parse_root_field(
        "query { getCall { CallId ... on Call { Owner Agent { Name } } Agent { Id } } }"
    )
    keys = {f.key: f for f in root.selections}
    assert set(keys) == {"CallId", "Owner", "Agent"}
    assert [f.key for f in keys["Agent"].selections] == ["Name", "Id"]


def test_select_reduces_to_selection_under_aliases():
    root = parse_root_field(
        "query { getCall { CallId who: Owner Nested { a } Items { b } Missing __typename } }"
    )
    value = {
        "CallId": "c",
        "Owner": "o",
        "SharedWith": ["hidden"],
        "Nested": {"a": 1, "z": 2},
        "Items": [{"b": 1, "c": 2}, None],
    }
    assert select(value, root.selections) == {
        "CallId": "c",
        "who": "o",
        "Nested": {"a": 1},
        "Items": [{"b": 1}, None],
        "Missing": None,
    }
    assert select(None, root.selections) is None
    assert select([value], root.selections)[0]["CallId"] == "c"


def _repository_documents():
    sys.path.insert(0, str(REPO / "scripts" / "api"))
    try:
        import graphql_documents  # pylint: disable=import-outside-toplevel
    finally:
        sys.path.pop(0)
    backend = []
    for document in graphql_documents.documents():
        path = str(document.path)
        if any(part in path for part in ("/ui/", "browser-extension", "desktop", "integ-tests")):
            continue
        backend.append(document)
    return backend


def test_every_backend_document_reads_as_graphql_core_reads_it():
    graphql = pytest.importorskip("graphql")
    documents = _repository_documents()
    assert len(documents) > 50
    compared = 0
    for document in documents:
        text = document.text.replace("__interp__", "interp")
        try:
            parsed = graphql.parse(text)
        except graphql.GraphQLSyntaxError:
            continue  # an interpolation that is not a name (checked by test_graphql_documents)
        operation = parsed.definitions[0]
        if len(operation.selection_set.selections) != 1:
            continue  # an interpolated selection read as several fields
        root_node = operation.selection_set.selections[0]
        root = parse_root_field(text)
        assert root.name == root_node.name.value, f"{document.path}:{document.line}"
        assert root.operation == operation.operation.value
        expected = [
            s.alias.value if s.alias else s.name.value
            for s in (root_node.selection_set.selections if root_node.selection_set else [])
        ]
        assert [f.key for f in root.selections] == expected, f"{document.path}:{document.line}"
        compared += 1
    assert compared > 50


# ── the transport setting ───────────────────────────────────────────────────


def test_transport_defaults_to_appsync():
    assert transport_name({}) == "appsync"
    assert transport_name({"LMA_API_TRANSPORT": ""}) == "appsync"
    assert transport_name({"LMA_API_TRANSPORT": " REST "}) == "rest"
    assert transport_name({"LMA_API_TRANSPORT": "inprocess"}) == "inprocess"


def test_unknown_transport_is_refused():
    with pytest.raises(ValueError):
        transport_name({"LMA_API_TRANSPORT": "graphql"})


def test_default_client_follows_the_environment(monkeypatch):
    monkeypatch.delenv("LMA_API_TRANSPORT", raising=False)
    monkeypatch.setenv("APPSYNC_GRAPHQL_URL", APPSYNC_URL)
    assert client_module.default_client().transport_name == "appsync"
    assert client_module.default_client() is client_module.default_client()
    monkeypatch.setenv("LMA_API_TRANSPORT", "rest")
    monkeypatch.setenv("LMA_API_URL", API_URL)
    assert client_module.default_client().transport_name == "rest"


# ── appsync ─────────────────────────────────────────────────────────────────


def test_appsync_sends_the_document_unchanged_and_signed_for_appsync():
    send = Recorder((200, {"data": {"getCall": {"CallId": "c"}}}))
    query = "query ($CallId: ID!) { getCall(CallId: $CallId) { CallId } }"
    data = _client("appsync", send).graphql(query, {"CallId": "c"})
    assert data == {"getCall": {"CallId": "c"}}
    request = send.requests[0]
    assert request["url"] == APPSYNC_URL
    assert request["body"] == {"query": query, "variables": {"CallId": "c"}}
    assert "/us-west-2/appsync/aws4_request" in request["headers"]["Authorization"]


def test_appsync_answers_errors_as_given():
    errors = [
        {
            "message": "conditional request failed",
            "errorType": "DynamoDB:ConditionalCheckFailedException",
        }
    ]
    send = Recorder((200, {"data": {"updateCallAgenda": None}, "errors": errors}))
    answer = _client("appsync", send).execute("mutation { updateCallAgenda(input: {}) { CallId } }")
    assert answer["errors"] == errors
    with pytest.raises(LmaApiError) as raised:
        _client("appsync", Recorder((200, {"data": None, "errors": errors}))).graphql("query { a }")
    assert raised.value.error_type == "DynamoDB:ConditionalCheckFailedException"
    assert raised.value.message == "conditional request failed"


def test_appsync_body_that_is_not_json_is_an_error():
    answer = _client("appsync", Recorder((502, b"<html>bad gateway</html>"))).execute("query { a }")
    assert answer == {
        "data": None,
        "errors": [{"message": "HTTP 502 from the AppSync API", "errorType": "HttpError"}],
    }


def test_appsync_needs_its_url():
    with pytest.raises(LmaApiError):
        Client("appsync", appsync_url="", session=_Session(), send=Recorder())


# ── rest ────────────────────────────────────────────────────────────────────


def test_rest_posts_the_field_and_arguments_to_the_iam_route():
    send = Recorder((200, {"CallId": "c", "Owner": "o", "SharedWith": ["x"], "Status": "STARTED"}))
    data = _client("rest", send).graphql(
        "mutation ($input: UpdateCallStatusInput!) { updateCallStatus(input: $input) { CallId s: Status } }",
        {"input": {"CallId": "c", "Status": "STARTED"}},
    )
    assert data == {"updateCallStatus": {"CallId": "c", "s": "STARTED"}}
    request = send.requests[0]
    assert (
        request["url"]
        == "https://r3st4p1.execute-api.us-west-2.amazonaws.com/prod/iam/op/updateCallStatus"
    )
    assert request["body"] == {"arguments": {"input": {"CallId": "c", "Status": "STARTED"}}}
    assert "/us-west-2/execute-api/aws4_request" in request["headers"]["Authorization"]


def test_rest_null_value_is_null_data():
    data = _client("rest", Recorder((200, None))).graphql(
        'query { getCall(CallId: "c") { CallId } }'
    )
    assert data == {"getCall": None}


def test_rest_errors_are_answered_in_appsync_shape():
    refusal = {
        "errors": [
            {
                "message": "Not Authorized to access getCall on type Query",
                "errorType": "Unauthorized",
            }
        ]
    }
    answer = _client("rest", Recorder((403, refusal))).execute(
        'query { getCall(CallId: "c") { CallId } }'
    )
    assert answer["data"] is None
    assert answer["errors"][0]["errorType"] == "Unauthorized"
    assert answer["errors"][0]["path"] == ["getCall"]
    failure = {"errors": [{"message": "no meeting c", "errorType": "NotFound"}]}
    answer = _client("rest", Recorder((404, failure))).execute(
        'mutation { reopenMeeting(CallId: "c") { CallId } }'
    )
    assert answer["data"] == {"reopenMeeting": None}
    with pytest.raises(LmaApiError) as raised:
        _client("rest", Recorder((404, failure))).graphql(
            'mutation { reopenMeeting(CallId: "c") { CallId } }'
        )
    assert raised.value.error_type == "NotFound"


def test_rest_gateway_refusal_without_errors_body():
    answer = _client("rest", Recorder((403, {"message": "Missing Authentication Token"}))).execute(
        'query { getCall(CallId: "c") { CallId } }'
    )
    assert answer["errors"][0] == {
        "message": "Missing Authentication Token",
        "errorType": "Unauthorized",
        "path": ["getCall"],
    }


def test_rest_refuses_subscriptions_and_multi_field_documents():
    with pytest.raises(DocumentError):
        _client("rest", Recorder()).execute("subscription { onUpdateCall { CallId } }")
    with pytest.raises(DocumentError):
        _client("rest", Recorder()).execute("query { a b }")


def test_rest_needs_its_url():
    with pytest.raises(LmaApiError):
        Client("rest", api_url="", session=_Session(), send=Recorder())


# ── inprocess ───────────────────────────────────────────────────────────────


class FakeDispatcher:
    def __init__(self, value=None, error=None):
        self.value, self.error, self.requests = value, error, []

    def call(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return self.value


IDENTITY = {"userArn": ROLE_ARN, "accountId": ACCOUNT, "username": "AROAEXAMPLE:fn"}


def test_inprocess_runs_a_port_with_the_iam_identity():
    dispatcher = FakeDispatcher({"CallId": "c", "Owner": "o", "Status": "ENDED"})
    send = Recorder()
    data = _client("inprocess", send, dispatcher=dispatcher, identity=IDENTITY).graphql(
        'query { getCall(CallId: "c") { CallId Owner } }'
    )
    assert data == {"getCall": {"CallId": "c", "Owner": "o"}}
    request = dispatcher.requests[0]
    assert (request.field, request.arguments, request.auth_mode) == (
        "getCall",
        {"CallId": "c"},
        "iam",
    )
    assert request.identity["userArn"] == ROLE_ARN
    assert send.requests == []


def test_inprocess_applies_the_group_floor():
    dispatcher = FakeDispatcher({"ok": True})
    answer = _client("inprocess", Recorder(), dispatcher=dispatcher, identity=IDENTITY).execute(
        "mutation { acknowledgeVPFailure(input: {}) { CallId } }"
    )
    assert answer["data"] is None
    assert answer["errors"][0]["errorType"] == "Unauthorized"
    assert dispatcher.requests == []


def test_inprocess_sends_lambda_backed_fields_to_rest():
    dispatcher = FakeDispatcher()
    send = Recorder((200, {"CallId": "c", "Status": "STARTED"}))
    data = _client("inprocess", send, dispatcher=dispatcher, identity=IDENTITY).graphql(
        'mutation { reopenMeeting(CallId: "c") { CallId } }'
    )
    assert data == {"reopenMeeting": {"CallId": "c"}}
    assert send.requests[0]["url"].endswith("/iam/op/reopenMeeting")
    assert dispatcher.requests == []


def test_inprocess_without_rest_url_refuses_lambda_backed_fields():
    inprocess = Client(
        "inprocess",
        api_url="",
        session=_Session(),
        send=Recorder(),
        dispatcher=FakeDispatcher(),
        identity=IDENTITY,
        allowed_fields="*",
    )
    with pytest.raises(LmaApiError):
        inprocess.execute('mutation { reopenMeeting(CallId: "c") { CallId } }')


def test_inprocess_api_errors_are_answered_in_appsync_shape():
    from lma_api import errors  # pylint: disable=import-outside-toplevel

    dispatcher = FakeDispatcher(
        error=errors.ApiError(
            "The conditional request failed", "DynamoDB:ConditionalCheckFailedException"
        )
    )
    answer = _client("inprocess", Recorder(), dispatcher=dispatcher, identity=IDENTITY).execute(
        'mutation { updateCallAggregation(input: {CallId: "c"}) { CallId } }'
    )
    assert answer["data"] == {"updateCallAggregation": None}
    assert answer["errors"][0]["errorType"] == "DynamoDB:ConditionalCheckFailedException"
    assert answer["errors"][0]["path"] == ["updateCallAggregation"]


def test_inprocess_runs_no_field_the_function_does_not_name(monkeypatch):
    monkeypatch.delenv("LMA_API_INPROCESS_FIELDS", raising=False)
    dispatcher = FakeDispatcher({"CallId": "c"})
    send = Recorder()
    inprocess = Client(
        "inprocess",
        api_url=API_URL,
        session=_Session(),
        send=send,
        dispatcher=dispatcher,
        identity=IDENTITY,
    )
    for document in (
        'query { getCall(CallId: "c") { CallId } }',
        'mutation { reopenMeeting(CallId: "c") { CallId } }',
    ):
        answer = inprocess.execute(document)
        assert answer["data"] is None
        assert answer["errors"][0]["errorType"] == "Unauthorized"
    assert dispatcher.requests == [] and send.requests == []


def test_inprocess_runs_only_the_fields_it_names():
    dispatcher = FakeDispatcher({"CallId": "c"})
    named = _client(
        "inprocess",
        Recorder(),
        dispatcher=dispatcher,
        identity=IDENTITY,
        allowed_fields="getCall, updateCallStatus",
    )
    assert named.graphql('query { getCall(CallId: "c") { CallId } }') == {
        "getCall": {"CallId": "c"}
    }
    refused = named.execute('mutation { updateCallAggregation(input: {CallId: "c"}) { CallId } }')
    assert refused["errors"][0]["errorType"] == "Unauthorized"
    every_but = _client(
        "inprocess",
        Recorder(),
        dispatcher=dispatcher,
        identity=IDENTITY,
        allowed_fields="*,-getCall",
    )
    assert (
        every_but.execute('query { getCall(CallId: "c") { CallId } }')["errors"][0]["errorType"]
        == "Unauthorized"
    )
    assert every_but.graphql('mutation { updateCallAggregation(input: {CallId: "c"}) { CallId } }')
    assert len(dispatcher.requests) == 2


def test_inprocess_fields_reads_the_environment():
    from lma_api_client import inprocess_fields  # pylint: disable=import-outside-toplevel

    assert not inprocess_fields({})("getCall")
    assert inprocess_fields({"LMA_API_INPROCESS_FIELDS": "getCall"})("getCall")
    assert not inprocess_fields({"LMA_API_INPROCESS_FIELDS": "getCall"})("shareCall")
    assert not inprocess_fields({"LMA_API_INPROCESS_FIELDS": "*,-reopenMeeting"})("reopenMeeting")


def test_in_process_dispatcher_reads_the_meeting_table_under_either_name(monkeypatch):
    import lma_api_client as client_module

    for name in ("EVENT_SOURCING_TABLE", "REALTIME_TABLE", "REALTIME_MANAGEMENT_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LMA_API_TOKEN_SECRET", "test-secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("STATE_DYNAMODB_TABLE_NAME", "meetings-by-state-name")
    monkeypatch.setenv("VIRTUAL_PARTICIPANT_TABLE", "vps")
    dispatcher = client_module._dispatcher_from_environment()
    assert dispatcher.runtime.table("EventSourcingTable") == "meetings-by-state-name"
    assert dispatcher.runtime.table("VirtualParticipantTable") == "vps"
    # The dispatcher's own name wins when both are set.
    monkeypatch.setenv("EVENT_SOURCING_TABLE", "meetings")
    dispatcher = client_module._dispatcher_from_environment()
    assert dispatcher.runtime.table("EventSourcingTable") == "meetings"
