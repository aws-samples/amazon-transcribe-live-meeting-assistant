#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The AWS Context custom resources: each request is one the SDK's model accepts, and each
create and delete runs to the state it waits for."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import botocore.session
import pytest
from botocore.stub import Stubber

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("aws_context_provisioner_index", HERE / "index.py")
index = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = index
_spec.loader.exec_module(index)

REGION = "us-east-1"
ACCOUNT = "123456789012"
POOL = "us-east-1_EXAMPLE"
KB_ID = "KB12345678"
KB_ARN = f"arn:aws:bedrock:{REGION}:{ACCOUNT}:knowledge-base/{KB_ID}"
DS_ID = "DS12345678"
TAGS = {"lma:stack-name": "LMA-Test"}


def _client(name):
    return botocore.session.get_session().create_client(
        name, region_name=REGION, aws_access_key_id="x", aws_secret_access_key="x"
    )


def _forever():
    return 900_000


def _no_sleep(_seconds):
    return None


def _event(kind, props, request="Create", physical_id="", old=None):
    return {
        "ResourceType": kind,
        "RequestType": request,
        "ResourceProperties": props,
        "OldResourceProperties": old or {},
        "PhysicalResourceId": physical_id,
    }


def test_the_identity_provider_carries_the_users_identity() -> None:
    iam = _client("iam")
    props = {
        "Region": REGION,
        "UserPoolId": POOL,
        "ClientId": "webclient",
        "Tags": TAGS,
        "IssuerHost": f"cognito-idp.{REGION}.amazonaws.com/{POOL}",
    }
    arn = f"arn:aws:iam::{ACCOUNT}:oidc-provider/cognito-idp.{REGION}.amazonaws.com/{POOL}"
    with Stubber(iam) as stub:
        stub.add_response(
            "create_open_id_connect_provider",
            {"OpenIDConnectProviderArn": arn},
            {
                "Url": f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}",
                "ClientIDList": ["webclient"],
                "ContextProvider": {
                    "SubjectSourceKey": "sub",
                    "SubjectTypeValue": "user",
                    "KeyDefinitionList": [{"SourceKey": "email", "TargetKey": "email"}],
                },
                "Tags": [{"Key": "lma:stack-name", "Value": "LMA-Test"}],
            },
        )
        physical_id, data = index.dispatch(
            _event("Custom::AwsContextIdentityProvider", props), {"iam": iam}, _forever
        )
    assert physical_id == arn and data == {"Arn": arn}


def test_a_new_app_client_replaces_the_old_audience() -> None:
    iam = _client("iam")
    arn = f"arn:aws:iam::{ACCOUNT}:oidc-provider/x"
    props = {"Region": REGION, "UserPoolId": POOL, "ClientId": "new"}
    with Stubber(iam) as stub:
        stub.add_response(
            "add_client_id_to_open_id_connect_provider",
            {},
            {"OpenIDConnectProviderArn": arn, "ClientID": "new"},
        )
        stub.add_response(
            "remove_client_id_from_open_id_connect_provider",
            {},
            {"OpenIDConnectProviderArn": arn, "ClientID": "old"},
        )
        physical_id, _ = index.dispatch(
            _event(
                "Custom::AwsContextIdentityProvider",
                props,
                "Update",
                arn,
                {**props, "ClientId": "old"},
            ),
            {"iam": iam},
            _forever,
        )
    assert physical_id == arn


def test_a_failed_create_leaves_nothing_to_delete() -> None:
    iam = _client("iam")
    with Stubber(iam):  # no call expected
        index.dispatch(
            _event("Custom::AwsContextIdentityProvider", {}, "Delete", "IdentityProvider"),
            {"iam": iam},
            _forever,
        )
    bedrock = _client("bedrock-agent")
    with Stubber(bedrock):
        index.dispatch(
            _event("Custom::AwsContextKnowledgeBase", {}, "Delete", "KnowledgeBase"),
            {"bedrock-agent": bedrock},
            _forever,
        )
    context = _client("context")
    with Stubber(context):
        index.dispatch(
            _event("Custom::AwsContextAgentContext", {}, "Delete", "AgentContext"),
            {"context": context},
            _forever,
        )


def _kb(status):
    return {
        "knowledgeBase": {
            "knowledgeBaseId": KB_ID,
            "name": "n",
            "knowledgeBaseArn": KB_ARN,
            "roleArn": "arn:aws:iam::123456789012:role/r",
            "status": status,
            "knowledgeBaseConfiguration": {"type": "MANAGED"},
            "createdAt": "2026-12-24T00:00:00Z",
            "updatedAt": "2026-12-24T00:00:00Z",
        }
    }


def _ds(status):
    return {
        "dataSource": {
            "knowledgeBaseId": KB_ID,
            "dataSourceId": DS_ID,
            "name": "lma-meetings",
            "status": status,
            "dataSourceConfiguration": {"type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR"},
            "createdAt": "2026-12-24T00:00:00Z",
            "updatedAt": "2026-12-24T00:00:00Z",
        }
    }


def test_the_knowledge_base_filters_by_session_identity_and_takes_access_lists() -> None:
    bedrock = _client("bedrock-agent")
    props = {
        "Name": "LMA-Test-meetings-context",
        "RoleArn": "arn:aws:iam::123456789012:role/kb",
        "Tags": TAGS,
    }
    with Stubber(bedrock) as stub:
        stub.add_response(
            "create_knowledge_base", _kb("CREATING"), index.knowledge_base_request(props)
        )
        stub.add_response("get_knowledge_base", _kb("CREATING"), {"knowledgeBaseId": KB_ID})
        stub.add_response("get_knowledge_base", _kb("ACTIVE"), {"knowledgeBaseId": KB_ID})
        stub.add_response("create_data_source", _ds("AVAILABLE"), index.data_source_request(KB_ID))
        stub.add_response(
            "get_data_source", _ds("AVAILABLE"), {"knowledgeBaseId": KB_ID, "dataSourceId": DS_ID}
        )
        physical_id, data = index.dispatch(
            _event("Custom::AwsContextKnowledgeBase", props),
            {"bedrock-agent": bedrock},
            _forever,
            _no_sleep,
        )
    assert physical_id == KB_ID
    assert data == {"KnowledgeBaseId": KB_ID, "KnowledgeBaseArn": KB_ARN, "DataSourceId": DS_ID}
    request = index.knowledge_base_request(props)
    assert request["userContextModeForRetrieval"] == "IDENTITY_ENHANCED_SESSION"
    params = index.data_source_request(KB_ID)["dataSourceConfiguration"]
    assert (
        params["managedKnowledgeBaseConnectorConfiguration"]["connectorParameters"]["aclEnabled"]
        is True
    )


def test_a_knowledge_base_that_fails_is_removed_and_reported() -> None:
    bedrock = _client("bedrock-agent")
    props = {"Name": "n", "RoleArn": "arn:aws:iam::123456789012:role/kb"}
    with Stubber(bedrock) as stub:
        stub.add_response("create_knowledge_base", _kb("CREATING"))
        stub.add_response("get_knowledge_base", _kb("FAILED"), {"knowledgeBaseId": KB_ID})
        # The cleanup.
        stub.add_response("get_knowledge_base", _kb("FAILED"), {"knowledgeBaseId": KB_ID})
        stub.add_response(
            "list_data_sources", {"dataSourceSummaries": []}, {"knowledgeBaseId": KB_ID}
        )
        stub.add_response(
            "delete_knowledge_base",
            {"knowledgeBaseId": KB_ID, "status": "DELETING"},
            {"knowledgeBaseId": KB_ID},
        )
        stub.add_client_error("get_knowledge_base", "ResourceNotFoundException")
        with pytest.raises(index.ProvisionError):
            index.dispatch(
                _event("Custom::AwsContextKnowledgeBase", props),
                {"bedrock-agent": bedrock},
                _forever,
                _no_sleep,
            )
        stub.assert_no_pending_responses()


STAMP = "2026-12-24T00:00:00Z"


def _connection(status):
    return {
        "id": "conn-1",
        "arn": f"arn:aws:context:{REGION}:{ACCOUNT}:connection/conn-1",
        "name": "conn",
        "status": status,
        "createdAt": STAMP,
        "updatedAt": STAMP,
        "dataSource": {"type": "BEDROCK_KNOWLEDGE_BASE", "location": {"arn": KB_ARN}},
    }


def _agent_context(status, arn=f"arn:aws:context:{REGION}:{ACCOUNT}:agent-context/ac-1"):
    return {
        "id": "ac-1",
        "arn": arn,
        "name": "context",
        "status": status,
        "createdAt": STAMP,
        "updatedAt": STAMP,
        "encryptionConfig": {"encryptionMode": "AWS_OWNED"},
    }


def test_the_agent_context_uses_the_enterprise_ontology_over_the_connection() -> None:
    context = _client("context")
    props = {
        "Name": "LMA-Test-meetings",
        "Description": "Meeting summaries.",
        "KnowledgeBaseArn": KB_ARN,
        "IngestionRoleArn": "arn:aws:iam::123456789012:role/ingest",
        "DataAccessRoleArn": "arn:aws:iam::123456789012:role/read",
        "OntologyArn": f"arn:aws:context:{REGION}::ontology/enterprise",
        "Tags": TAGS,
    }
    ac_arn = f"arn:aws:context:{REGION}:{ACCOUNT}:agent-context/ac-1"
    with Stubber(context) as stub:
        stub.add_response(
            "create_connection", _connection("CREATING"), index.connection_request(props)
        )
        stub.add_response("get_connection", _connection("ACTIVE"), {"connectionId": "conn-1"})
        stub.add_response(
            "create_agent_context",
            _agent_context("CREATING", ac_arn),
            index.agent_context_request(props, "conn-1"),
        )
        stub.add_response(
            "get_agent_context", _agent_context("ACTIVE", ac_arn), {"agentContextId": "ac-1"}
        )
        physical_id, data = index.dispatch(
            _event("Custom::AwsContextAgentContext", props),
            {"context": context},
            _forever,
            _no_sleep,
        )
    assert physical_id == "ac-1/conn-1"
    assert data == {"AgentContextId": "ac-1", "AgentContextArn": ac_arn, "ConnectionId": "conn-1"}
    mapping = index.agent_context_request(props, "conn-1")["connectionMappings"][0]
    assert mapping["ontologyMappings"] == [
        {"ontologyId": f"arn:aws:context:{REGION}::ontology/enterprise"}
    ]


def test_deleting_the_agent_context_also_deletes_its_connection() -> None:
    context = _client("context")
    with Stubber(context) as stub:
        stub.add_response("get_agent_context", _agent_context("ACTIVE"), {"agentContextId": "ac-1"})
        stub.add_response("delete_agent_context", {}, {"agentContextId": "ac-1"})
        stub.add_client_error("get_agent_context", "ResourceNotFoundException")
        stub.add_response("get_connection", _connection("ACTIVE"), {"connectionId": "conn-1"})
        stub.add_response("delete_connection", {}, {"connectionId": "conn-1"})
        stub.add_client_error("get_connection", "ResourceNotFoundException")
        index.dispatch(
            _event("Custom::AwsContextAgentContext", {}, "Delete", "ac-1/conn-1"),
            {"context": context},
            _forever,
            _no_sleep,
        )
        stub.assert_no_pending_responses()


def test_a_wait_gives_up_before_the_function_times_out() -> None:
    with pytest.raises(index.ProvisionError, match="still CREATING"):
        index.wait_for(
            lambda: "CREATING", ("ACTIVE",), ("FAILED",), lambda: 10_000, "it", _no_sleep
        )


def test_every_request_is_answered(monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(
        index, "send", lambda event, status, pid, data, reason="": sent.append((status, reason))
    )
    monkeypatch.setattr(index.boto3, "client", lambda name: object())

    class Context:
        @staticmethod
        def get_remaining_time_in_millis():
            return 900_000

    index.handler(
        {"ResourceType": "Custom::Unknown", "RequestType": "Create", "LogicalResourceId": "X"},
        Context(),
    )
    assert sent and sent[0][0] == "FAILED" and "unknown resource type" in sent[0][1]


def test_the_response_body_is_what_cloudformation_reads(monkeypatch) -> None:
    captured = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(request, timeout):
        captured["body"] = json.loads(request.data)
        captured["method"] = request.get_method()
        return Response()

    monkeypatch.setattr(index.urllib.request, "urlopen", urlopen)
    event = {
        "ResponseURL": "https://example.com/r",
        "StackId": "s",
        "RequestId": "r",
        "LogicalResourceId": "L",
    }
    index.send(event, "SUCCESS", "pid", {"Arn": "a"})
    assert captured["method"] == "PUT"
    assert captured["body"]["PhysicalResourceId"] == "pid" and captured["body"]["Data"] == {
        "Arn": "a"
    }


def test_a_client_that_cannot_be_made_is_still_answered(monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(
        index, "send", lambda event, status, pid, data, reason="": sent.append((status, reason))
    )

    def no_client(name):
        raise RuntimeError(f"Unknown service: {name}")

    monkeypatch.setattr(index.boto3, "client", no_client)

    class Context:
        @staticmethod
        def get_remaining_time_in_millis():
            return 900_000

    index.handler(
        {
            "ResourceType": "Custom::AwsContextKnowledgeBase",
            "RequestType": "Delete",
            "LogicalResourceId": "X",
        },
        Context(),
    )
    assert sent == [("FAILED", "RuntimeError: Unknown service: iam")]


def _error(code, message):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, "Create")


@pytest.mark.parametrize(
    "code,message,expected",
    [
        (
            "ValidationException",
            "The role arn:aws:iam::123456789012:role/kb cannot be assumed",
            True,
        ),
        ("AccessDeniedException", "Unable to assume the given role", True),
        (
            "AccessDeniedException",
            "User: arn:aws:sts::123456789012:assumed-role/p/x is not authorized to perform: iam:PassRole",
            False,
        ),
        ("ValidationException", "name is too long", False),
        ("ThrottlingException", "role", False),
    ],
)
def test_only_a_new_role_not_yet_usable_is_waited_for(code, message, expected) -> None:
    assert index.role_not_usable_yet(_error(code, message)) is expected


def test_an_identity_provider_that_already_exists_is_reported_plainly() -> None:
    iam = _client("iam")
    props = {
        "Region": REGION,
        "UserPoolId": POOL,
        "ClientId": "c",
        "IssuerHost": f"cognito-idp.{REGION}.amazonaws.com/{POOL}",
    }
    with Stubber(iam) as stub:
        stub.add_client_error("create_open_id_connect_provider", "EntityAlreadyExists")
        with pytest.raises(index.ProvisionError, match="already has an IAM OIDC provider"):
            index.dispatch(
                _event("Custom::AwsContextIdentityProvider", props), {"iam": iam}, _forever
            )


def test_the_issuer_host_is_the_templates() -> None:
    assert index.issuer_host({"IssuerHost": "cognito-idp.cn-north-1.amazonaws.com.cn/p"}) == (
        "cognito-idp.cn-north-1.amazonaws.com.cn/p"
    )
    with pytest.raises(index.ProvisionError, match="IssuerHost is required"):
        index.issuer_host({"Region": REGION, "UserPoolId": POOL})


def test_a_knowledge_base_role_that_changes_is_refused() -> None:
    bedrock = _client("bedrock-agent")
    with Stubber(bedrock):
        with pytest.raises(index.ProvisionError, match="role cannot change"):
            index.dispatch(
                _event(
                    "Custom::AwsContextKnowledgeBase",
                    {"RoleArn": "new"},
                    "Update",
                    KB_ID,
                    {"RoleArn": "old"},
                ),
                {"bedrock-agent": bedrock},
                _forever,
            )


def _deleting_kb_stub(bedrock, polls):
    stub = Stubber(bedrock)
    stub.add_response("get_knowledge_base", _kb("ACTIVE"), {"knowledgeBaseId": KB_ID})
    stub.add_response("list_data_sources", {"dataSourceSummaries": []}, {"knowledgeBaseId": KB_ID})
    stub.add_response(
        "delete_knowledge_base",
        {"knowledgeBaseId": KB_ID, "status": "DELETING"},
        {"knowledgeBaseId": KB_ID},
    )
    for status in polls:
        if status is None:
            stub.add_client_error("get_knowledge_base", "ResourceNotFoundException")
        else:
            stub.add_response("get_knowledge_base", _kb(status), {"knowledgeBaseId": KB_ID})
    return stub


def test_a_knowledge_base_deletion_is_waited_for_until_it_is_gone() -> None:
    bedrock = _client("bedrock-agent")
    with _deleting_kb_stub(bedrock, ["ACTIVE", "DELETING", None]) as stub:
        index.dispatch(
            _event("Custom::AwsContextKnowledgeBase", {}, "Delete", KB_ID),
            {"bedrock-agent": bedrock},
            _forever,
            _no_sleep,
        )
        stub.assert_no_pending_responses()


def test_a_knowledge_base_still_deleting_at_the_deadline_is_accepted() -> None:
    bedrock = _client("bedrock-agent")
    with _deleting_kb_stub(bedrock, ["DELETING"]) as stub:
        index.dispatch(
            _event("Custom::AwsContextKnowledgeBase", {}, "Delete", KB_ID),
            {"bedrock-agent": bedrock},
            lambda: 10_000,
            _no_sleep,
        )
        stub.assert_no_pending_responses()


def test_a_knowledge_base_not_yet_deleting_at_the_deadline_fails() -> None:
    with pytest.raises(index.ProvisionError, match="still ACTIVE"):
        index.wait_for(
            lambda: "ACTIVE", (None,), (), lambda: 10_000, "it", _no_sleep, settle_for=("DELETING",)
        )
