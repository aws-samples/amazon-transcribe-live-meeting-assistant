"""Tests for the AWS Context prototype. No AWS calls; request shapes are checked
against the installed SDK's service models (boto3 >= 1.44 has the ``context`` model)."""

import json

import boto3
import pytest
from botocore.stub import Stubber
from botocore.validate import ParamValidator
from lma_context import acl, publisher
from lma_context.business_context_tool import (
    RegisteredContext,
    format_answer,
    make_business_context_tool,
)
from lma_context.provision_plan import RETRIEVAL_ACTIONS, Deployment, build_plan
from lma_context.user_session import context_client_for_user, user_credentials

REGION = "us-east-1"
SESSION = boto3.session.Session(region_name=REGION)
HAS_CONTEXT_MODEL = "context" in SESSION.get_available_services()
needs_context = pytest.mark.skipif(not HAS_CONTEXT_MODEL, reason="boto3 without the AWS Context model")

ROLES = {"guest@partner.example": "Participant"}


def role_of(email):
    return ROLES.get(email, "User")


def assert_valid(service, operation, params):
    model = SESSION.client(service).meta.service_model
    op_name = next(o for o in model.operation_names if boto3_name(o) == operation)
    report = ParamValidator().validate(params, model.operation_model(op_name).input_shape)
    assert not report.has_errors(), report.generate_report()


def boto3_name(op):
    from botocore import xform_name

    return xform_name(op)


# --- ACL mapping -------------------------------------------------------------


def test_owner_and_shared_users_are_allowed_readers():
    record = {"Owner": "Owner@Example.com", "SharedWith": "a@example.com, b@example.com,owner@example.com"}
    assert acl.meeting_readers(record, role_of=role_of) == ["owner@example.com", "a@example.com", "b@example.com"]


def test_shared_with_list_and_published_forms_are_read():
    assert acl.shared_with_entries(["a@example.com", " B@example.com "]) == ["a@example.com", "b@example.com"]
    assert acl.shared_with_entries("[a@example.com, b@example.com]") == ["a@example.com", "b@example.com"]
    assert acl.shared_with_entries(None) == []


def test_participants_are_excluded_unless_included():
    record = {"Owner": "o@example.com", "SharedWith": "guest@partner.example,u@example.com"}
    assert acl.meeting_readers(record, role_of=role_of) == ["o@example.com", "u@example.com"]
    assert acl.meeting_readers(record, include_participants=True) == [
        "o@example.com",
        "guest@partner.example",
        "u@example.com",
    ]


def test_shared_entries_are_left_out_when_role_cannot_be_checked():
    record = {"Owner": "o@example.com", "SharedWith": "u@example.com"}
    assert acl.meeting_readers(record) == ["o@example.com"]


def test_meeting_without_valid_owner_has_no_readers():
    assert acl.meeting_readers({"Owner": "", "SharedWith": "u@example.com"}, role_of=role_of) == []
    assert acl.meeting_readers({"Owner": "not-an-email"}, role_of=role_of) == []


def test_acl_larger_than_limit_is_refused():
    shared = ",".join(f"u{i}@example.com" for i in range(acl.MAX_ACL_ENTRIES))
    with pytest.raises(acl.AclTooLarge):
        acl.meeting_readers({"Owner": "o@example.com", "SharedWith": shared}, role_of=role_of)


def test_acl_digest_ignores_order():
    assert acl.acl_digest(["a@x.io", "b@x.io"]) == acl.acl_digest(["b@x.io", "a@x.io"])


# --- publish plan --------------------------------------------------------------

RECORD = {"CallId": "Weekly sync - 2026-12-01 10:00", "CreatedAt": "2026-12-01T10:00:00Z", "Owner": "o@example.com"}


def test_new_meeting_with_summary_is_ingested():
    action = publisher.plan(RECORD, has_summary=True, role_of=role_of)
    assert action.kind == "ingest" and action.readers == ["o@example.com"]


def test_unchanged_readers_are_not_republished():
    first = publisher.plan(RECORD, has_summary=True, role_of=role_of)
    again = publisher.plan(RECORD, has_summary=True, published_digest=first.digest, role_of=role_of)
    assert again.kind == "none"


def test_sharing_change_republishes():
    first = publisher.plan(RECORD, has_summary=True, role_of=role_of)
    shared = {**RECORD, "SharedWith": "u@example.com"}
    again = publisher.plan(shared, has_summary=True, published_digest=first.digest, role_of=role_of)
    assert again.kind == "ingest" and again.reason == "readers changed"


def test_deleted_or_ownerless_meeting_is_removed_when_published():
    assert publisher.plan(None, has_summary=True, published_digest="d").kind == "delete"
    assert publisher.plan({**RECORD, "Owner": ""}, has_summary=True, published_digest="d").kind == "delete"
    assert publisher.plan(None, has_summary=True).kind == "none"


def test_document_id_is_stable_and_safe():
    doc_id = publisher.document_id(RECORD["CallId"])
    assert doc_id == publisher.document_id(RECORD["CallId"])
    assert doc_id.startswith("lma-summary-") and " " not in doc_id


def test_ingest_request_matches_bedrock_agent_model():
    params = publisher.ingest_request(
        knowledge_base_id="KB12345678",
        data_source_id="DS12345678",
        record=RECORD,
        summary_text="Decisions: ...",
        readers=["o@example.com", "u@example.com"],
        meeting_url="https://lma.example.com/#/calls/x",
        deployment="LMA",
    )
    assert_valid("bedrock-agent", "ingest_knowledge_base_documents", params)
    doc_acl = params["documents"][0]["metadata"]["accessControlList"]
    assert {e["name"] for e in doc_acl} == {"o@example.com", "u@example.com"}
    assert all(e["access"] == "ALLOW" and e["type"] == "USER" for e in doc_acl)


def test_delete_request_matches_bedrock_agent_model():
    params = publisher.delete_request(knowledge_base_id="KB12345678", data_source_id="DS12345678", call_ids=["a", "b"])
    assert_valid("bedrock-agent", "delete_knowledge_base_documents", params)


# --- user session --------------------------------------------------------------


def test_user_session_federates_the_id_token():
    sts = boto3.client("sts", region_name=REGION)
    creds = {
        "AccessKeyId": "ASIAEXAMPLEEXAMPLE",
        "SecretAccessKey": "x" * 40,
        "SessionToken": "t" * 20,
        "Expiration": "2026-12-01T11:00:00Z",
    }
    with Stubber(sts) as stub:
        stub.add_response(
            "assume_role_with_web_identity",
            {"Credentials": creds},
            {
                "RoleArn": "arn:aws:iam::111122223333:role/LMA-ContextUserRole",
                "RoleSessionName": "lma-0f1e2d3c-aaaa-bbbb-cccc-123456789abc",
                "WebIdentityToken": "id.token.value",
                "DurationSeconds": 900,
            },
        )
        got = user_credentials(
            "id.token.value",
            "arn:aws:iam::111122223333:role/LMA-ContextUserRole",
            label="0f1e2d3c-aaaa-bbbb-cccc-123456789abc",
            sts=sts,
        )
    assert got["AccessKeyId"] == "ASIAEXAMPLEEXAMPLE"


def test_missing_id_token_is_refused():
    with pytest.raises(PermissionError):
        context_client_for_user("", "arn:aws:iam::111122223333:role/r", REGION)


# --- business_context tool -------------------------------------------------------

CTX = RegisteredContext("sales", "arn:aws:context:us-east-1:111122223333:agent-context/ac-1", "CRM and pricing")


@needs_context
def test_tool_calls_agentic_retrieve_as_the_user():
    client = SESSION.client("context")
    response = {
        "answer": "Acme renews on 2027-03-31 at $1.2M ARR.",
        "citations": [{"startIndex": 0, "endIndex": 10, "references": [{"documentId": "doc-1"}]}],
        "retrievedContext": [{"documentId": "doc-1", "entityType": "DOCUMENT", "summary": "Acme renewal contract"}],
    }
    with Stubber(client) as stub:
        stub.add_response(
            "agentic_retrieve",
            response,
            {
                "agentContextId": CTX.agent_context_arn,
                "messages": [{"role": "USER", "content": "When does Acme renew?"}],
                "retrievalConfiguration": {"maxIterations": 6},
                "sessionId": "call-1",
            },
        )
        tool = make_business_context_tool([CTX], lambda: client, session_id="call-1")
        out = tool("When does Acme renew?")
    assert out.startswith("Acme renews") and "[1] Acme renewal contract" in out


def test_tool_reports_sign_in_needed_and_empty_answers():
    assert "sign in at https://idp" in format_answer({"authorizationRequired": {"authorizationUrl": "https://idp"}})
    assert "found nothing" in format_answer({"answer": ""})


def test_tool_without_user_identity_says_so():
    def no_user():
        raise PermissionError("no ID token")

    tool = make_business_context_tool([CTX], no_user)
    assert "no signed-in user identity" in tool("q")


# --- provisioning plan -----------------------------------------------------------

DEPLOY = Deployment(REGION, "111122223333", "LMA", "us-east-1_EXAMPLE", "exampleclientid")


@needs_context
def test_publish_and_consume_plan_matches_service_models():
    plan = build_plan(
        DEPLOY,
        publish=True,
        ontology_id="ont-meetings",
        consume=["arn:aws:context:us-east-1:444455556666:agent-context/ac-peer"],
        peer_idp_arns=["arn:aws:iam::444455556666:oidc-provider/cognito-idp.us-east-1.amazonaws.com/us-east-1_PEER"],
        peer_role_arns=["arn:aws:iam::444455556666:role/LMA2-ContextUserRole"],
    )
    names = [s.name for s in plan]
    assert names == ["oidc", "user_role", "user_role_policy", "kb", "ds", "connection", "agent_context", "peer_policy"]
    for step in plan:
        assert_valid(step.service, step.operation, step.params)


def test_user_role_trusts_only_this_user_pool_and_client():
    plan = build_plan(DEPLOY, publish=False, consume=["arn:aws:context:us-east-1:111122223333:agent-context/ac-1"])
    trust = json.loads(next(s for s in plan if s.name == "user_role").params["AssumeRolePolicyDocument"])
    stmt = trust["Statement"][0]
    assert stmt["Principal"]["Federated"] == DEPLOY.oidc_provider_arn
    assert stmt["Condition"]["StringEquals"] == {f"{DEPLOY.issuer_host}:aud": "exampleclientid"}
    perms = json.loads(next(s for s in plan if s.name == "user_role_policy").params["PolicyDocument"])
    assert perms["Statement"][0]["Action"] == RETRIEVAL_ACTIONS
    assert perms["Statement"][0]["Resource"] == ["arn:aws:context:us-east-1:111122223333:agent-context/ac-1"]


def test_publishing_requires_an_ontology():
    with pytest.raises(ValueError):
        build_plan(DEPLOY, publish=True)
