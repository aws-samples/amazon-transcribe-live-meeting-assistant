# AWS Context integration: prototype

Design-clarifying prototype for the AWS Context enhancement issue. Nothing here
is wired into a stack or calls AWS; each module is the shape a production change
would take, and the tests check every request it builds against the SDK's
service models (`boto3>=1.44.17` is the first release seen with the `context`
model; the Lambda runtime's bundled boto3 is older, so a function that uses it
must bundle its own).

| Module | Shows |
|---|---|
| `lma_context/acl.py` | LMA's owner and sharing list as Managed Knowledge Base document ACLs (`USER`/`ALLOW` by email); Admin standing not exported; Participants left out unless chosen |
| `lma_context/publisher.py` | When to ingest, re-ingest (reader set changed) or delete a meeting's published summary, and the `IngestKnowledgeBaseDocuments` / `DeleteKnowledgeBaseDocuments` requests |
| `lma_context/user_session.py` | Signing AWS Context calls as the signed-in user: the Cognito ID token federated with `AssumeRoleWithWebIdentity` through an IAM OIDC provider with trusted identity propagation |
| `lma_context/business_context_tool.py` | The meeting assistant tool: `AgenticRetrieve` against an Admin-registered Agent Context, answer plus sources, sign-in-needed and no-identity cases |
| `lma_context/provision_plan.py` | The ordered API calls (dry run) that make a deployment a publisher, a consumer, or both, including trusting a peer LMA deployment's user pool |

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q tests
.venv/bin/python -m lma_context.provision_plan --region us-east-1 --account 111122223333 \
  --stack LMA --user-pool-id us-east-1_EXAMPLE --client-id exampleclientid \
  --publish --ontology-id <ontology-id>
```

Not yet verified against a live account: the Managed Knowledge Base ACL entry
limit, which system ontology id suits meeting summaries, whether AWS Context
accepts a Cognito-issued TIP session end to end, and retrieval latency.
