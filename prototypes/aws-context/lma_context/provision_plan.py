"""The API calls that set up AWS Context for an LMA deployment, as a dry-run plan.

Nothing here calls AWS. ``build_plan`` returns the ordered calls a custom
resource (or an Admin action on the Configuration page) would make, and the
tests validate every call's parameters against the SDK's own service models.
``${step.field}`` marks a value taken from an earlier step's response.

Two roles a deployment can take, independently:

* **Publisher**: its meetings become a source. Steps: Managed Knowledge Base with
  an ACL-enabled custom data source, an AWS Context connection to it, and an
  Agent Context that trusts this deployment's user pool (and any peer
  deployment's) as identity sources. A peer in another account is also granted
  the retrieval actions in the Agent Context's resource policy.
* **Consumer**: its meeting assistant queries Agent Contexts. Steps: the user
  pool as an IAM OIDC provider with TIP, and the role users federate into,
  allowed the retrieval actions on the registered Agent Context ARNs.

Usage:
    python -m lma_context.provision_plan --region us-east-1 --account 111122223333 \
        --stack LMA --user-pool-id us-east-1_EXAMPLE --client-id exampleclientid \
        [--publish --ontology-id <id>] [--consume <agent-context-arn> ...] \
        [--peer-idp-arn <arn> ...] [--peer-role-arn <arn> ...]
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field

RETRIEVAL_ACTIONS = [
    "context:SearchAgentContext",
    "context:TraverseAgentContext",
    "context:AgenticRetrieve",
    "context:AgenticRetrieveStream",
]


@dataclass
class Step:
    name: str
    service: str
    operation: str  # boto3 method name
    params: dict = field(default_factory=dict)
    why: str = ""


@dataclass
class Deployment:
    region: str
    account: str
    stack: str
    user_pool_id: str
    client_id: str

    @property
    def issuer_host(self) -> str:
        return f"cognito-idp.{self.region}.amazonaws.com/{self.user_pool_id}"

    @property
    def oidc_provider_arn(self) -> str:
        return f"arn:aws:iam::{self.account}:oidc-provider/{self.issuer_host}"


def _consumer_steps(d: Deployment, agent_context_arns: list[str]) -> list[Step]:
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Federated": d.oidc_provider_arn},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {"StringEquals": {f"{d.issuer_host}:aud": d.client_id}},
            }
        ],
    }
    permissions = {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": RETRIEVAL_ACTIONS, "Resource": agent_context_arns}],
    }
    role = f"{d.stack}-ContextUserRole"
    return [
        Step(
            "oidc",
            "iam",
            "create_open_id_connect_provider",
            {
                "Url": f"https://{d.issuer_host}",
                "ClientIDList": [d.client_id],
                "ContextProvider": {
                    "SubjectSourceKey": "sub",
                    "SubjectTypeValue": "user",
                    "KeyDefinitionList": [{"SourceKey": "email", "TargetKey": "email"}],
                },
            },
            "The user pool as an IAM OIDC provider whose sessions carry the user (TIP).",
        ),
        Step(
            "user_role",
            "iam",
            "create_role",
            {"RoleName": role, "AssumeRolePolicyDocument": json.dumps(trust), "MaxSessionDuration": 3600},
            "The role the meeting assistant federates each user's ID token into.",
        ),
        Step(
            "user_role_policy",
            "iam",
            "put_role_policy",
            {"RoleName": role, "PolicyName": "ContextRetrieval", "PolicyDocument": json.dumps(permissions)},
            "Retrieval only, on the registered Agent Contexts only. Rewritten when an Admin registers one.",
        ),
    ]


def _publisher_steps(
    d: Deployment, ontology_id: str, peer_idp_arns: list[str], peer_role_arns: list[str]
) -> list[Step]:
    kb_role = f"arn:aws:iam::{d.account}:role/{d.stack}-ContextKnowledgeBaseRole"
    ingest_role = f"arn:aws:iam::{d.account}:role/{d.stack}-ContextIngestionRole"
    read_role = f"arn:aws:iam::{d.account}:role/{d.stack}-ContextDataAccessRole"
    steps = [
        Step(
            "kb",
            "bedrock-agent",
            "create_knowledge_base",
            {
                "name": f"{d.stack}-meetings-context",
                "roleArn": kb_role,
                "knowledgeBaseConfiguration": {"type": "MANAGED"},
            },
            "A Managed Knowledge Base holding only what LMA publishes; the existing transcript KB is untouched.",
        ),
        Step(
            "ds",
            "bedrock-agent",
            "create_data_source",
            {
                "knowledgeBaseId": "${kb.knowledgeBase.knowledgeBaseId}",
                "name": "lma-meetings",
                "dataSourceConfiguration": {
                    "type": "MANAGED_KNOWLEDGE_BASE_CONNECTOR",
                    "managedKnowledgeBaseConnectorConfiguration": {
                        "connectorParameters": {"type": "CUSTOM", "version": "1", "aclEnabled": True}
                    },
                },
            },
            "Custom connector with ACLs: LMA pushes each summary with its reader list; no sync.",
        ),
        Step(
            "connection",
            "context",
            "create_connection",
            {
                "name": f"{d.stack}-meetings",
                "dataSource": {
                    "type": "BEDROCK_KNOWLEDGE_BASE",
                    "location": {"arn": "${kb.knowledgeBase.knowledgeBaseArn}"},
                },
                "ingestionConfig": {"roleArn": ingest_role},
                "accessConfig": {"iamRole": {"roleArn": read_role}},
            },
            "The data access role's trust policy allows sts:SetContext, so the user's identity reaches the KB.",
        ),
        Step(
            "agent_context",
            "context",
            "create_agent_context",
            {
                "name": f"{d.stack}-meetings",
                "description": f"Meeting summaries, decisions and action items from LMA deployment {d.stack}.",
                "connectionMappings": [
                    {
                        "connectionId": "${connection.connectionId}",
                        "type": "BEDROCK_KNOWLEDGE_BASE",
                        "ontologyMappings": [{"ontologyId": ontology_id}],
                    }
                ],
                "trustedIdentitySources": [
                    {"identityProviderArn": arn} for arn in [d.oidc_provider_arn, *peer_idp_arns]
                ],
            },
            "Trusted identity sources: this deployment's user pool, plus each peer deployment's.",
        ),
    ]
    if peer_role_arns:
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": peer_role_arns},
                    "Action": RETRIEVAL_ACTIONS,
                    "Resource": "${agent_context.agentContextArn}",
                }
            ],
        }
        steps.append(
            Step(
                "peer_policy",
                "context",
                "put_resource_policy",
                {"resourceArn": "${agent_context.agentContextArn}", "policy": json.dumps(policy)},
                "Peer deployments' user roles in other accounts may retrieve; nothing else.",
            )
        )
    return steps


def build_plan(
    d: Deployment,
    *,
    publish: bool,
    ontology_id: str = "",
    consume: list[str] | None = None,
    peer_idp_arns: list[str] | None = None,
    peer_role_arns: list[str] | None = None,
) -> list[Step]:
    consume = list(consume or [])
    steps: list[Step] = []
    if publish:
        if not ontology_id:
            raise ValueError("publishing needs an ontology id for extraction")
        steps += _publisher_steps(d, ontology_id, peer_idp_arns or [], peer_role_arns or [])
        # A publisher's own users query its context too.
        consume.append("${agent_context.agentContextArn}")
    if consume:
        steps = _consumer_steps(d, consume) + steps
    return steps


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    for arg in ("--region", "--account", "--stack", "--user-pool-id", "--client-id"):
        p.add_argument(arg, required=True)
    p.add_argument("--publish", action="store_true")
    p.add_argument("--ontology-id", default="")
    p.add_argument("--consume", nargs="*", default=[])
    p.add_argument("--peer-idp-arn", nargs="*", default=[])
    p.add_argument("--peer-role-arn", nargs="*", default=[])
    a = p.parse_args()
    d = Deployment(a.region, a.account, a.stack, a.user_pool_id, a.client_id)
    plan = build_plan(
        d,
        publish=a.publish,
        ontology_id=a.ontology_id,
        consume=a.consume,
        peer_idp_arns=a.peer_idp_arn,
        peer_role_arns=a.peer_role_arn,
    )
    print(json.dumps([s.__dict__ for s in plan], indent=2))


if __name__ == "__main__":
    main()
