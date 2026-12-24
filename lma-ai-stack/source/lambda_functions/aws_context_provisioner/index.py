#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The custom resources that set up AWS Context for an LMA deployment.

Created only when the stack is deployed with ``EnableAwsContext`` (see
docs/aws-context.md). CloudFormation has no resource types for AWS Context,
for Managed Knowledge Bases, or for the trusted identity propagation settings
of an IAM OIDC provider, so these three resources are made through the SDK:

``Custom::AwsContextIdentityProvider``
    The user pool as an IAM OIDC provider whose sessions carry the user
    (trusted identity propagation): Subject ``sub``, Subject type ``user``, and
    the ``email`` claim as the ``email`` runtime claim, which the knowledge
    base's document access control lists are matched against. The web UI's app
    client is its one audience.
``Custom::AwsContextKnowledgeBase``
    A Managed Knowledge Base that holds only what LMA publishes, in
    ``IDENTITY_ENHANCED_SESSION`` mode (retrieval is filtered by the caller's
    session identity alone), with one custom data source that takes an access
    control list with each document.
``Custom::AwsContextAgentContext``
    A ``BEDROCK_KNOWLEDGE_BASE`` connection to that knowledge base and an Agent
    Context over it, extracted with the built-in Enterprise ontology.

Each one is deleted with the stack. Every response is sent to CloudFormation,
also when the handler fails, so a failure never leaves the stack waiting.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import boto3
from botocore.exceptions import ClientError

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

#: Kept for the response: a failure must still reach CloudFormation before the
#: function's own timeout.
RESERVE_MS = 45_000
POLL_SECONDS = 10


class ProvisionError(RuntimeError):
    """A resource did not reach the state it was created or deleted for."""


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code") or "")


def _tags_map(props: Mapping[str, Any]) -> Dict[str, str]:
    tags = props.get("Tags") or {}
    return {str(k): str(v) for k, v in tags.items()} if isinstance(tags, dict) else {}


def wait_for(
    describe: Callable[[], Optional[str]],
    done: Tuple[str, ...],
    failed: Tuple[str, ...],
    remaining_ms: Callable[[], int],
    what: str,
    sleep: Callable[[float], None] = time.sleep,
    settle_for: Tuple[str, ...] = (),
) -> Optional[str]:
    """Poll ``describe`` (a status, or None once the resource is gone) until it is in ``done``.

    When the function's time is nearly spent, a status in ``settle_for`` is
    accepted as done; any other is a failure.
    """
    while True:
        status = describe()
        if status in done:
            return status
        if status in failed:
            raise ProvisionError(f"{what} is {status}")
        if remaining_ms() < RESERVE_MS + POLL_SECONDS * 1000:
            if status in settle_for:
                LOGGER.warning("%s is still %s; not waiting longer", what, status)
                return status
            raise ProvisionError(f"{what} is still {status}")
        sleep(POLL_SECONDS)


def role_not_usable_yet(error: ClientError) -> bool:
    """Whether ``error`` is a service refusing a role it was just given.

    A role IAM has just created can be refused for a few seconds by the service
    it is passed to (IAM is eventually consistent). The caller's own missing
    permission ("... is not authorized to perform ...") is not that, and fails
    at once.
    """
    message = str(error).lower()
    if "is not authorized to perform" in message:
        return False
    code = _code(error)
    return code in ("ValidationException", "AccessDeniedException") and (
        "assume" in message or "trust" in message
    )


def retry_while_role_propagates(
    call: Callable[[], Any],
    remaining_ms: Callable[[], int],
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """``call``, tried again while a new IAM role cannot be used yet."""
    while True:
        try:
            return call()
        except ClientError as error:
            if not role_not_usable_yet(error) or remaining_ms() < RESERVE_MS + 20_000:
                raise
            LOGGER.info("Waiting for a new role to be usable: %s", error)
            sleep(10)


def _best_effort(call: Callable[[], Any]) -> None:
    try:
        call()
    except Exception:  # pylint: disable=broad-except
        LOGGER.exception("Cleaning up after a failed create also failed")


# ── Custom::AwsContextIdentityProvider ─────────────────────────────────────


def issuer_host(props: Mapping[str, Any]) -> str:
    """The user pool's issuer host, as the template builds it (``IssuerHost``)."""
    given = props.get("IssuerHost")
    if not isinstance(given, str) or not given:
        raise ProvisionError("IssuerHost is required")
    return given


def identity_provider_request(props: Mapping[str, Any]) -> Dict[str, Any]:
    """The CreateOpenIDConnectProvider parameters for the user pool, with trusted identity propagation."""
    return {
        "Url": f"https://{issuer_host(props)}",
        "ClientIDList": [props["ClientId"]],
        "ContextProvider": {
            "SubjectSourceKey": "sub",
            "SubjectTypeValue": "user",
            "KeyDefinitionList": [{"SourceKey": "email", "TargetKey": "email"}],
        },
        "Tags": [{"Key": k, "Value": v} for k, v in sorted(_tags_map(props).items())],
    }


def create_identity_provider(iam: Any, props: Mapping[str, Any]) -> Tuple[str, Dict[str, str]]:
    try:
        arn = iam.create_open_id_connect_provider(**identity_provider_request(props))[
            "OpenIDConnectProviderArn"
        ]
    except ClientError as error:
        if _code(error) == "EntityAlreadyExists":
            # IAM allows one provider per issuer, and this one is not the stack's.
            raise ProvisionError(
                f"this account already has an IAM OIDC provider for {issuer_host(props)}; "
                "delete it, or turn the AWS Context integration off (docs/aws-context.md)"
            ) from error
        raise
    return arn, {"Arn": arn}


def update_identity_provider(
    iam: Any, physical_id: str, props: Mapping[str, Any], old: Mapping[str, Any]
) -> Tuple[str, Dict[str, str]]:
    if props.get("UserPoolId") != old.get("UserPoolId") or props.get("Region") != old.get("Region"):
        # Another issuer: a new provider; CloudFormation then deletes the old one.
        return create_identity_provider(iam, props)
    if props.get("ClientId") != old.get("ClientId"):
        iam.add_client_id_to_open_id_connect_provider(
            OpenIDConnectProviderArn=physical_id, ClientID=props["ClientId"]
        )
        if old.get("ClientId"):
            iam.remove_client_id_from_open_id_connect_provider(
                OpenIDConnectProviderArn=physical_id, ClientID=old["ClientId"]
            )
    return physical_id, {"Arn": physical_id}


def delete_identity_provider(iam: Any, physical_id: str) -> None:
    if not physical_id.startswith("arn:"):
        return  # A create that failed before the provider existed.
    try:
        iam.delete_open_id_connect_provider(OpenIDConnectProviderArn=physical_id)
    except ClientError as error:
        if _code(error) != "NoSuchEntity":
            raise


# ── Custom::AwsContextKnowledgeBase ────────────────────────────────────────


def knowledge_base_request(props: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "name": props["Name"],
        "description": "Meeting summaries LMA publishes to AWS Context, each readable by its meeting's readers.",
        "roleArn": props["RoleArn"],
        "knowledgeBaseConfiguration": {
            "type": "MANAGED",
            "managedKnowledgeBaseConfiguration": {"embeddingModelType": "MANAGED"},
        },
        # Retrieval filtered by the caller's session identity only; a userContext
        # in a request is ignored (measured, issue #1431).
        "userContextModeForRetrieval": "IDENTITY_ENHANCED_SESSION",
        "tags": _tags_map(props),
    }


DATA_SOURCE_NAME = "lma-meetings"


def data_source_request(knowledge_base_id: str) -> Dict[str, Any]:
    return {
        "knowledgeBaseId": knowledge_base_id,
        "name": DATA_SOURCE_NAME,
        "description": "LMA meeting summaries, each ingested with its access control list.",
        "dataSourceConfiguration": {
            "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
            "managedKnowledgeBaseConnectorConfiguration": {
                "connectorParameters": {"type": "CUSTOM", "version": "1", "aclEnabled": True}
            },
        },
    }


def _kb_status(bedrock: Any, kb_id: str) -> Optional[str]:
    try:
        return bedrock.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]["status"]
    except ClientError as error:
        if _code(error) == "ResourceNotFoundException":
            return None
        raise


def _ds_status(bedrock: Any, kb_id: str, ds_id: str) -> Optional[str]:
    try:
        return bedrock.get_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)["dataSource"][
            "status"
        ]
    except ClientError as error:
        if _code(error) == "ResourceNotFoundException":
            return None
        raise


def _kb_data(bedrock: Any, kb_id: str) -> Dict[str, str]:
    kb = bedrock.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]
    sources = bedrock.list_data_sources(knowledgeBaseId=kb_id).get("dataSourceSummaries") or []
    ds_id = next((s["dataSourceId"] for s in sources if s.get("name") == DATA_SOURCE_NAME), "")
    return {
        "KnowledgeBaseId": kb_id,
        "KnowledgeBaseArn": kb["knowledgeBaseArn"],
        "DataSourceId": ds_id,
    }


def create_knowledge_base(
    bedrock: Any, props: Mapping[str, Any], remaining_ms: Callable[[], int], sleep=time.sleep
) -> Tuple[str, Dict[str, str]]:
    kb = retry_while_role_propagates(
        lambda: bedrock.create_knowledge_base(**knowledge_base_request(props))["knowledgeBase"],
        remaining_ms,
        sleep,
    )
    kb_id = kb["knowledgeBaseId"]
    try:
        wait_for(
            lambda: _kb_status(bedrock, kb_id),
            ("ACTIVE",),
            ("FAILED", "DELETE_UNSUCCESSFUL", None),
            remaining_ms,
            "the knowledge base",
            sleep,
        )
        ds = bedrock.create_data_source(**data_source_request(kb_id))["dataSource"]
        wait_for(
            lambda: _ds_status(bedrock, kb_id, ds["dataSourceId"]),
            ("AVAILABLE",),
            ("DELETE_UNSUCCESSFUL", None),
            remaining_ms,
            "the data source",
            sleep,
        )
    except Exception:
        # CloudFormation learns no physical id from a failed create, so it
        # would never delete what was made: remove it here.
        _best_effort(lambda: delete_knowledge_base(bedrock, kb_id, remaining_ms, sleep))
        raise
    return kb_id, {
        "KnowledgeBaseId": kb_id,
        "KnowledgeBaseArn": kb["knowledgeBaseArn"],
        "DataSourceId": ds["dataSourceId"],
    }


KNOWLEDGE_BASE_ID = re.compile(r"^[0-9A-Z]{10}$")


def delete_knowledge_base(
    bedrock: Any, kb_id: str, remaining_ms: Callable[[], int], sleep=time.sleep
) -> None:
    # Not an id: a create that failed (and cleaned up after itself).
    if not KNOWLEDGE_BASE_ID.match(kb_id) or _kb_status(bedrock, kb_id) is None:
        return
    for source in bedrock.list_data_sources(knowledgeBaseId=kb_id).get("dataSourceSummaries") or []:
        ds_id = source["dataSourceId"]
        try:
            bedrock.delete_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)
        except ClientError as error:
            if _code(error) != "ResourceNotFoundException":
                raise
        wait_for(
            lambda: _ds_status(bedrock, kb_id, ds_id),
            (None,),
            ("DELETE_UNSUCCESSFUL",),
            remaining_ms,
            "the data source deletion",
            sleep,
        )
    try:
        bedrock.delete_knowledge_base(knowledgeBaseId=kb_id)
    except ClientError as error:
        if _code(error) != "ResourceNotFoundException":
            raise
    # Waited for until the knowledge base is gone, so that normally its role
    # (which CloudFormation deletes next) outlives it. When the function's time
    # is nearly spent and the deletion is still under way, the wait ends and
    # the stack goes on: the role may then be deleted first, and whether
    # Bedrock finishes the deletion without it is not known, so the function
    # logs it and docs/aws-context.md says how to check for a leftover.
    wait_for(
        lambda: _kb_status(bedrock, kb_id),
        (None,),
        ("DELETE_UNSUCCESSFUL",),
        remaining_ms,
        "the knowledge base deletion",
        sleep,
        settle_for=("DELETING",),
    )


# ── Custom::AwsContextAgentContext ─────────────────────────────────────────


def connection_request(props: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "name": props["Name"],
        "dataSource": {
            "type": "BEDROCK_KNOWLEDGE_BASE",
            "location": {"arn": props["KnowledgeBaseArn"]},
        },
        "ingestionConfig": {"roleArn": props["IngestionRoleArn"]},
        "accessConfig": {"iamRole": {"roleArn": props["DataAccessRoleArn"]}},
        "tags": _tags_map(props),
    }


def agent_context_request(props: Mapping[str, Any], connection_id: str) -> Dict[str, Any]:
    return {
        "name": props["Name"],
        "description": props["Description"],
        "connectionMappings": [
            {
                "connectionId": connection_id,
                "type": "BEDROCK_KNOWLEDGE_BASE",
                "ontologyMappings": [{"ontologyId": props["OntologyArn"]}],
            }
        ],
        "tags": _tags_map(props),
    }


def _connection_status(context: Any, connection_id: str) -> Optional[str]:
    try:
        return context.get_connection(connectionId=connection_id)["status"]
    except ClientError as error:
        if _code(error) == "ResourceNotFoundException":
            return None
        raise


def _agent_context_status(context: Any, agent_context_id: str) -> Optional[str]:
    try:
        return context.get_agent_context(agentContextId=agent_context_id)["status"]
    except ClientError as error:
        if _code(error) == "ResourceNotFoundException":
            return None
        raise


def split_agent_context_id(physical_id: str) -> Tuple[str, str]:
    """The Agent Context id and the connection id this resource's physical id holds."""
    agent_context_id, _, connection_id = physical_id.partition("/")
    return agent_context_id, connection_id


def create_agent_context(
    context: Any, props: Mapping[str, Any], remaining_ms: Callable[[], int], sleep=time.sleep
) -> Tuple[str, Dict[str, str]]:
    connection = retry_while_role_propagates(
        lambda: context.create_connection(**connection_request(props)), remaining_ms, sleep
    )
    connection_id = connection.get("id") or connection.get("connectionId")
    agent_context_id = ""
    try:
        wait_for(
            lambda: _connection_status(context, connection_id),
            ("ACTIVE",),
            ("FAILED", None),
            remaining_ms,
            "the connection",
            sleep,
        )
        created = context.create_agent_context(**agent_context_request(props, connection_id))
        agent_context_id = created.get("id") or created.get("agentContextId")
        wait_for(
            lambda: _agent_context_status(context, agent_context_id),
            ("ACTIVE",),
            ("FAILED", None),
            remaining_ms,
            "the Agent Context",
            sleep,
        )
    except Exception:
        # As for the knowledge base: a failed create leaves nothing behind.
        _best_effort(
            lambda: delete_agent_context(
                context, f"{agent_context_id}/{connection_id}", remaining_ms, sleep
            )
        )
        raise
    return f"{agent_context_id}/{connection_id}", {
        "AgentContextId": agent_context_id,
        "AgentContextArn": created.get("arn") or created.get("agentContextArn"),
        "ConnectionId": connection_id,
    }


def agent_context_data(context: Any, physical_id: str) -> Dict[str, str]:
    agent_context_id, connection_id = split_agent_context_id(physical_id)
    current = context.get_agent_context(agentContextId=agent_context_id)
    return {
        "AgentContextId": agent_context_id,
        "AgentContextArn": current["arn"],
        "ConnectionId": connection_id,
    }


def delete_agent_context(
    context: Any, physical_id: str, remaining_ms: Callable[[], int], sleep=time.sleep
) -> None:
    agent_context_id, connection_id = split_agent_context_id(physical_id)
    if (
        agent_context_id.startswith("ac-")
        and _agent_context_status(context, agent_context_id) is not None
    ):
        try:
            context.delete_agent_context(agentContextId=agent_context_id)
        except ClientError as error:
            if _code(error) != "ResourceNotFoundException":
                raise
        wait_for(
            lambda: _agent_context_status(context, agent_context_id),
            (None,),
            ("FAILED",),
            remaining_ms,
            "the Agent Context deletion",
            sleep,
        )
    if connection_id.startswith("conn-") and _connection_status(context, connection_id) is not None:
        try:
            context.delete_connection(connectionId=connection_id)
        except ClientError as error:
            if _code(error) != "ResourceNotFoundException":
                raise
        wait_for(
            lambda: _connection_status(context, connection_id),
            (None,),
            ("FAILED",),
            remaining_ms,
            "the connection deletion",
            sleep,
        )


# ── dispatch and response ──────────────────────────────────────────────────


def dispatch(
    event: Mapping[str, Any],
    clients: Mapping[str, Any],
    remaining_ms: Callable[[], int],
    sleep=time.sleep,
) -> Tuple[str, Dict[str, str]]:
    """The physical id and the attributes for one custom resource request."""
    kind = event["ResourceType"]
    request = event["RequestType"]
    props = event.get("ResourceProperties") or {}
    old = event.get("OldResourceProperties") or {}
    physical_id = event.get("PhysicalResourceId") or ""
    if kind == "Custom::AwsContextIdentityProvider":
        iam = clients["iam"]
        if request == "Create":
            return create_identity_provider(iam, props)
        if request == "Update":
            return update_identity_provider(iam, physical_id, props, old)
        delete_identity_provider(iam, physical_id)
        return physical_id, {}
    if kind == "Custom::AwsContextKnowledgeBase":
        bedrock = clients["bedrock-agent"]
        if request == "Create":
            return create_knowledge_base(bedrock, props, remaining_ms, sleep)
        if request == "Update":
            # The name, role and tags are fixed at creation. The role is never
            # replaced (it has no name), but if it were the knowledge base would
            # name a deleted role: refused rather than accepted.
            if old.get("RoleArn") and props.get("RoleArn") != old.get("RoleArn"):
                raise ProvisionError("the knowledge base's role cannot change")
            return physical_id, _kb_data(bedrock, physical_id)
        delete_knowledge_base(bedrock, physical_id, remaining_ms, sleep)
        return physical_id, {}
    if kind == "Custom::AwsContextAgentContext":
        context = clients["context"]
        if request == "Create":
            return create_agent_context(context, props, remaining_ms, sleep)
        if request == "Update":
            if props.get("KnowledgeBaseArn") != old.get("KnowledgeBaseArn") or props.get(
                "OntologyArn"
            ) != old.get("OntologyArn"):
                # Another source or ontology: a new context; CloudFormation deletes the old one.
                # Its name and description are fixed at creation (the template
                # sets both from the stack name, which cannot change).
                return create_agent_context(context, props, remaining_ms, sleep)
            return physical_id, agent_context_data(context, physical_id)
        delete_agent_context(context, physical_id, remaining_ms, sleep)
        return physical_id, {}
    raise ProvisionError(f"unknown resource type {kind}")


def send(
    event: Mapping[str, Any],
    status: str,
    physical_id: str,
    data: Mapping[str, str],
    reason: str = "",
) -> None:
    body = json.dumps(
        {
            "Status": status,
            "Reason": reason[:900] or "See the function's log",
            "PhysicalResourceId": physical_id or event.get("LogicalResourceId") or "aws-context",
            "StackId": event["StackId"],
            "RequestId": event["RequestId"],
            "LogicalResourceId": event["LogicalResourceId"],
            "Data": dict(data),
        }
    ).encode()
    request = urllib.request.Request(  # noqa: S310 - CloudFormation's presigned https URL
        event["ResponseURL"], data=body, method="PUT", headers={"Content-Type": ""}
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 # nosec B310
        LOGGER.info("CloudFormation response sent: %s", response.status)


def handler(event: Mapping[str, Any], context: Any) -> None:
    LOGGER.info(
        "%s %s %s",
        event.get("RequestType"),
        event.get("ResourceType"),
        event.get("LogicalResourceId"),
    )
    physical_id = event.get("PhysicalResourceId") or ""
    try:
        clients = {
            "iam": boto3.client("iam"),
            "bedrock-agent": boto3.client("bedrock-agent"),
            "context": boto3.client("context"),
        }
        physical_id, data = dispatch(event, clients, context.get_remaining_time_in_millis)
    except Exception as error:  # pylint: disable=broad-except
        LOGGER.exception("AWS Context provisioning failed")
        send(event, "FAILED", physical_id, {}, f"{type(error).__name__}: {error}")
        return
    send(event, "SUCCESS", physical_id, data)
