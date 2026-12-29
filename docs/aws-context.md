---
title: "AWS Context Integration"
deployment: [cloud]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# AWS Context Integration

[AWS Context](https://aws.amazon.com/data/context/) builds a governed context
graph over an organization's data where it lives, and answers questions from it
with citations. Every request is scoped to the identity that signs it, and
filtered by the access control lists of the sources.

With the integration turned on, LMA works with AWS Context in two directions:

- **Meetings as a source.** Each meeting summary is published to an AWS Context
  Agent Context, readable only by the people LMA lets read the meeting. Other
  applications that query AWS Context with their users' own identities (AWS
  Quick, Kiro, Amazon Bedrock AgentCore agents, other MCP clients, and other LMA
  deployments) can then answer from those summaries, and each user sees only the
  meetings they may read in LMA.
- **The `business_context` tool.** The meeting assistant can answer questions
  from the organization's data through AWS Context: this deployment's own
  meeting summaries, and any other Agent Context the deployment names. It asks
  as the signed-in user, so the answer holds only what that user may read.

The integration is off by default. With it off, none of the resources below
exist and nothing is published.

## Table of Contents

- [Turning it on](#turning-it-on)
- [What is created](#what-is-created)
- [Who may read a published summary](#who-may-read-a-published-summary)
- [When a summary is published, changed and removed](#when-a-summary-is-published-changed-and-removed)
- [The business_context tool](#the-businesscontext-tool)
- [Querying LMA meetings from other applications](#querying-lma-meetings-from-other-applications)
- [Cost](#cost)
- [Limits and known behaviour](#limits-and-known-behaviour)
- [Turning it off](#turning-it-off)

## Turning it on

Deploy or update the stack with these parameters (see
[CloudFormation Parameters](cloudformation-parameters.md)):

| Parameter | Default | Meaning |
|---|---|---|
| `EnableAwsContext` | `false` | Creates the integration. Only in the Regions AWS Context is offered in (us-east-1, us-west-2, eu-west-1). Elsewhere, and in AWS GovCloud (US), the setting has no effect. |
| `AwsContextIncludeParticipants` | `false` | Whether a published summary is also readable by the Participant (guest) accounts its meeting is shared with. |
| `AwsContextAgentContextArns` | empty | Other Agent Contexts the `business_context` tool may query, as comma-separated ARNs. |

```bash
lma deploy --stack-name <stack> --from-code . -p EnableAwsContext=true
```

Turning it on takes a few minutes of the stack update: the knowledge base, the
connection and the Agent Context each wait to become active.

Meetings are published from the moment the integration exists. A meeting that
already had a summary is published the next time its record changes (it is
shared or unshared, or its summary is generated again); nothing is published
retroactively on its own.

## What is created

All of it is in one nested stack of the AI stack, `lma-ai-aws-context.yaml`:

| Resource | Purpose |
|---|---|
| An IAM OpenID Connect provider for the LMA user pool, with trusted identity propagation | Lets a user's Cognito ID token be exchanged for an AWS session that carries the user's identity. The subject is the token's `sub`, and its verified `email` claim becomes the session's `email` claim. Its one audience is the web UI's app client. |
| `AwsContextUserRole` | The role a signed-in user's ID token is exchanged into. It trusts only the provider above, and only tokens issued to the web UI's app client, and it may only run the four AWS Context retrieval actions on this deployment's Agent Context and on those named in `AwsContextAgentContextArns`. LMA requests 15-minute sessions; the role allows up to one hour, IAM's minimum. |
| An Amazon Bedrock Managed Knowledge Base, `<stack>-meetings-context`, with one custom data source | Holds only what LMA publishes; the transcript knowledge base is unchanged. Each document carries an access control list, and retrieval is filtered by the caller's session identity. |
| An AWS Context connection and Agent Context, `<stack>-meetings` | Builds the context graph over the knowledge base with the built-in Enterprise ontology, and answers from it. |
| Three service roles | Bedrock's role for the knowledge base, and AWS Context's roles for reading the knowledge base to build the graph and for reading it as the requesting user. |
| The publisher function and a small table | Publishes summaries from the meeting table's stream, and records what each published document is so that an unchanged meeting is not published again. |
| The provisioner function | A CloudFormation custom resource handler that creates and deletes the provider, the knowledge base and the Agent Context, which have no CloudFormation resource types. |

The stack's `AwsContextAgentContextArn` output is this deployment's Agent
Context.

## Who may read a published summary

A published summary is readable through AWS Context by:

- the meeting's owner, when the owner is an Admin or User account; and
- each account the meeting is shared with, when the sharing entry is exactly
  that account's username (as LMA compares it) and the account is an Admin or a
  User, or also a Participant when `AwsContextIncludeParticipants` is `true`.

Each reader is named in the document's access control list by the account's
verified email address. Nobody else may read it. The readers are worked out
each time the summary is published, from the meeting's owner and sharing list
and from each account as it is then (see
[when a summary is published](#when-a-summary-is-published-changed-and-removed)).

- **The Admin group's standing to read every meeting is not exported.** An
  Admin reads a meeting through AWS Context only if they own it or it is shared
  with them.
- **Participants are not readers by default.** LMA gives a Participant a
  read-only view of the meetings shared with them inside LMA; outside it they
  read nothing unless the setting above is turned on.
- **A meeting without an owner account is not published.** That includes
  meetings whose start named no one (owned by `system@lma.aws`), and meetings
  whose owner account was deleted.
- **A meeting with more than 100 readers is not published.**
- Readers are matched by email address. An address AWS Context does not take
  as one, such as an address on the reserved `.invalid` domain, matches no
  session, so its account reads nothing through AWS Context (measured).
- Sharing entries are read with the same rule as everywhere else in LMA
  (separators and invisible characters at either end removed, whole entries
  compared). An entry that names no account, names it in another letter case,
  or names a disabled account, or an account without a verified email, is not a
  reader.

## When a summary is published, changed and removed

The publisher reads the meeting table's stream. A live meeting's record, which
is written many times a minute, has no summary yet, so it does not invoke the
publisher at all. The publisher acts when:

- a meeting record holds a summary (the summary was written, regenerated or
  edited, or the meeting was shared or unshared): the summary is published, or
  published again if its readers or its text changed since it was last
  published;
- a meeting record is removed (the meeting was deleted, or its record reached
  `MeetingRecordExpirationInDays`): its summary is removed;
- an ended meeting's record no longer holds a summary: its summary is removed.

Measured on a live account: a newly published summary appeared in AWS Context
answers after about 75 seconds, a reader added after about 15 seconds, and a
reader removed after about 40 seconds. A removed document disappeared at once.
So for up to about a minute after a meeting is unshared, the person it was
unshared from can still find it through AWS Context.

The published text is the summary's sections under their headings, after a line
naming the meeting and when it started. Each document also carries the
meeting's `CallId`, its start time, the deployment name and a link to the
meeting's page in the web UI (`MeetingUrl`), so other applications can cite
back into LMA.

## The business_context tool

The meeting assistant is offered `business_context` for a question asked in the
meeting page's own chat by an Admin or a User. It is never offered for a
request made in the meeting (the meeting chat, the voice assistant, the wake
phrase), for a Participant's question, or for requests that come from the MCP
server or a scheduled job.

How a question is answered as the user who asked:

1. The web UI sends the question to the REST API with the user's ID token, as
   every request. With the integration on, the API gives that token, which its
   authorizer has verified, to the function that receives chat questions
   (`sendChatMessage`), and to no other.
2. That function exchanges the token with AWS STS
   (`AssumeRoleWithWebIdentity`) for 15-minute credentials of
   `AwsContextUserRole`. The token goes no further.
3. The credentials go with the question to the meeting assistant, which uses
   them only to sign AWS Context requests. They are not written to the meeting
   or to any log.
4. The tool calls `AgenticRetrieve` on the Agent Context the assistant chose,
   and returns the answer with its sources, each named by its meeting link when
   it is an LMA meeting.

The tool's description lists each Agent Context by its name and description,
which the assistant reads to choose between them. The meeting assistant's own
role may only read those names and descriptions; it cannot retrieve from them.

When AWS Context needs the user to sign in to a source first (a data source
that uses its own sign-in), the tool returns the sign-in link and the assistant
relays it. Each call is recorded on the meeting's cost estimate as one request
of `context/agentic-retrieve`.

### Querying other Agent Contexts

Name them in `AwsContextAgentContextArns`. `AwsContextUserRole` is then allowed
to query them, and the tool offers them. Each still answers only with what the
signed-in user may read, by the user's verified email. An Agent Context in
another account must grant the deployment's `AwsContextUserRole` the retrieval
actions in its resource policy and trust this deployment's identity provider;
see the AWS Context documentation for cross-account access.

## Querying LMA meetings from other applications

Any application that signs AWS Context requests with a session carrying a
user's identity can query the deployment's Agent Context (the
`AwsContextAgentContextArn` output), and is answered only from the meetings that
user may read in LMA, matched by their email address.

- **Another LMA deployment in the same account** can name this deployment's
  Agent Context in its own `AwsContextAgentContextArns`. Its users then find the
  meetings of this deployment they own or that are shared with them here, by
  their verified email.
- **Other applications and accounts** need the Agent Context to trust their
  identity source and, from another account, a resource policy that grants
  them the retrieval actions. These are AWS Context settings of the Agent
  Context and are not managed by the stack.

Trusting an identity source means accepting the email addresses its user
directory asserts. Only add identity sources of directories your organization
administers, whose email addresses are verified and cannot be changed by their
users.

## Cost

With the integration off, it costs nothing: none of its resources exist.

With it on, you pay for what AWS Context and the knowledge base store and
answer, at their published prices: storage of the context graph built from the
knowledge base, and the agent units of each `business_context` answer. The
publisher and provisioner functions, the table and the stream reads cost little
next to that, and nothing while no meeting is summarised, shared or deleted.

## Limits and known behaviour

- Only meeting summaries are published, not transcripts.
- A change to an account alone (an Admin moving a User to the Participant
  group, or disabling or deleting an account) does not republish that account's
  meetings: their access lists change when each meeting's record next changes.
  A deleted or disabled account cannot sign in, so it cannot get a session to
  query with in the meantime; an account moved to the Participant group can.
- IAM allows one OIDC provider per issuer. If the account already has a
  provider for the stack's user pool (one made by hand), turning the integration
  on fails with a message that names it; delete that provider first.
- Meetings summarised before the integration was turned on are published only
  when their record next changes.
- A meeting whose publishing keeps failing (the knowledge base refuses it) is
  retried for about five minutes. Each failure is in the publisher function's
  log, and the stream records still failing after that are described, for 14
  days, by a message in the AWS Context nested stack's failure queue (its
  `PublishFailuresQueueName` output). Such a meeting is published when its
  record next changes; saving its sharing again is enough.
- An entity AWS Context finds in several documents with different access lists
  keeps the first document's list. AWS Context confirms with the knowledge base,
  for each result, that the user may read the document it came from.
- The `business_context` tool is offered only on the REST API path the web UI
  uses. A question that reaches the meeting assistant without the asker's ID
  token is answered without it.

## Turning it off

Update the stack with `EnableAwsContext=false`. The nested stack is deleted
with everything in it: the Agent Context and the graph built from LMA's
summaries, the connection, the knowledge base and its documents, the identity
provider and the roles. Deleting the knowledge base takes several minutes
(about 13 on one stack, against the provisioner's 15-minute limit). If it is
still under way when the provisioner's time runs out, the stack update goes on
without waiting, and the provisioner's log says the knowledge base deletion is
"still DELETING; not waiting longer". In that case check for the knowledge base
named `<stack name>-meetings-context` (`aws bedrock-agent list-knowledge-bases`),
wait until it is gone before turning the integration on again, and delete it
yourself if it is left in `DELETE_UNSUCCESSFUL`. Turning
it on again starts empty; summaries are published again as their meetings'
records change.
