---
title: "Infrastructure & Security"
deployment: [cloud]
---

# Infrastructure & Security

## Table of Contents

- [Overview](#overview)
- [Architecture Diagram](#architecture-diagram)
- [Processing Flow](#processing-flow)
- [Nested Stack Structure](#nested-stack-structure)
- [Authentication](#authentication)
- [Encryption](#encryption)
- [Integration Credentials](#integration-credentials)
- [Networking](#networking)
- [WAF (Web Application Firewall)](#waf-web-application-firewall)
- [CloudFront CDN](#cloudfront-cdn)
- [IAM](#iam)
- [Observability](#observability)
- [Data Retention](#data-retention)
- [Where meeting content is processed](#where-meeting-content-is-processed)
- [Related Documentation](#related-documentation)

## Overview

LMA is deployed as a set of 11 nested CloudFormation stacks providing a fully serverless, event-driven architecture. This document describes the infrastructure components, security controls, and operational characteristics of the system.

## Architecture Diagram

![LMA Architecture](../images/lma-architecture.png)

## Processing Flow

1. **User starts meeting** via the Stream Audio/Video tab or by launching a Virtual Participant.
2. A **secure WebSocket connection** is established to the Fargate-based WebSocket server.
3. **Two-channel audio** is streamed to Amazon Transcribe.
4. **Transcription results** are written to a Kinesis Data Stream in real time.
5. The **Call Event Processor Lambda** consumes from Kinesis, processes transcript segments, and integrates with the Strands agent for meeting assistance.
6. **Results are persisted** to DynamoDB through the LMA API (in the processor itself, or through the REST API).
7. **Real-time updates** are pushed to the UI over the realtime WebSocket API (API Gateway).
8. **End-to-end latency** is typically a few seconds.
9. **Meeting lifecycle events** (Meeting Started, Meeting Ended, Summary Ready, Virtual Participant Status Changed) are published to the stack's own EventBridge bus, `<stack name>-meeting-events`, for other systems to subscribe to with a rule. They carry identifiers and states only. See [Meeting Lifecycle Events](meeting-events.md).

## Nested Stack Structure

| Stack | Purpose |
|-------|---------|
| lma-ai-stack | Core stack: Lambda functions, DynamoDB, Cognito, CloudFront UI. Nests the LMA API stacks (`lma-ai-realtime`: the realtime WebSocket API, its authorizer and the REST API resource; `lma-ai-api`: the REST API's routes and dispatcher), `lma-ai-lambda-resolvers` (the resolver Lambda functions of the API's Lambda-served fields) and, when `EnableMeetingEvents` is `true`, `lma-ai-meeting-events` (the Virtual Participant status event publisher) |
| lma-websocket-transcriber-stack | WebSocket server on ECS Fargate with Application Load Balancer |
| lma-virtual-participant-stack | VP ECS tasks and Step Functions scheduler |
| lma-vpc-stack | VPC, public/private subnets (2 AZs), NAT gateway, security groups |
| lma-cognito-stack | Cognito User Pool and Identity Pool |
| lma-meetingassist-setup-stack | Strands agent configuration |
| lma-bedrockkb-stack | Bedrock Knowledge Base setup |
| lma-llm-template-setup-stack | LLM prompt templates (DynamoDB) |
| lma-chat-button-config-stack | Chat button configuration (DynamoDB) |
| lma-nova-sonic-config-stack | Nova Sonic voice assistant configuration |

## Authentication

LMA uses **Amazon Cognito User Pool** for authentication with the following features:

- Optional multi-factor authentication (MFA)
- JWT token verification with signature validation
- Admin group for elevated access privileges
- Self-registration with configurable email domain restrictions

## Encryption

### At Rest

- **Customer-managed KMS key** encrypts DynamoDB tables, S3 buckets, and CloudWatch Log groups
- All sensitive data is encrypted using AES-256 via KMS

#### Recordings bucket and call data stream

The recordings bucket (audio and video recordings, batch transcripts, key
frames, consent evidence and pending uploads) uses SSE-KMS with the stack's
customer-managed key, with an S3 Bucket Key to keep the number of KMS requests
low. Amazon Transcribe batch jobs for uploaded meetings name the same key as
their output encryption key. The Kinesis call data stream is encrypted with the
same key.

Each role that reads or writes the bucket or the stream is granted the key only
through that service (`kms:ViaService` for Amazon S3 or Kinesis). The web UI's
Cognito identity-pool roles are granted neither the key nor the bucket: the web
UI plays and downloads recordings through links the server issues after checking
that the user can open the meeting (see
[Recording Playback](user-based-access-control.md#recording-playback)). The
transcript knowledge base's service role is granted `kms:Decrypt` through Amazon
S3.

When you update an existing stack:

- **Existing objects keep the encryption they were written with** (SSE-S3)
  until they are rewritten or expire under the bucket's lifecycle rules. New
  objects are written with the customer-managed key. To re-encrypt existing
  objects, copy them onto themselves (for example with S3 Batch Operations or
  `aws s3 cp --recursive` with `--sse aws:kms --sse-kms-key-id <key-arn>`).
- **The stream's key is changed in place.** The stream is not replaced and keeps
  its shards and consumers; records written before the change stay encrypted
  with the previous key until they age out of the 24-hour retention period.
- If you read the recordings bucket from outside the stack (for example the
  Amazon QuickSight manifest in the stack outputs, Amazon Athena, or your own
  tooling), the reading principal needs `kms:Decrypt` on the stack's key, whose
  alias is `alias/<stack-name>-encryption-key`.

### In Transit

- **HTTPS/TLS** for all connections including WebSocket, the REST API, and CloudFront
- All API communications are encrypted end-to-end

## Integration Credentials

LMA talks to five optional third-party services, and the credential for each is
supplied by you as a CloudFormation parameter. Every one of those values is
held in **AWS Secrets Manager**, in a secret created by the stack and encrypted
with the deployment's customer-managed KMS key. The parameter is still where
you type the key; the stack decides where it is kept.

Each secret is named under the prefix `<stack-name>/integrations/`, alongside
the per-user Zoom sign-in credentials the deployment already keeps at
`<stack-name>/zoom-credentials/<cognito-sub>`:

| Credential | CloudFormation parameter | Secret name | Read by |
|---|---|---|---|
| Tavily API key (web search tool) | `TavilyApiKey` | `<stack-name>/integrations/tavily-api-key` | The meeting assist Lambda, on the first web search of each execution environment |
| ElevenLabs API key (voice assistant) | `ElevenLabsApiKey` | `<stack-name>/integrations/elevenlabs-api-key` | The Virtual Participant container, at task start |
| Simli API key (avatar) | `SimliApiKey` | `<stack-name>/integrations/simli-api-key` | The Virtual Participant container, at task start |
| Zoom Meeting SDK client secret | `ZoomMeetingSdkClientSecret` | `<stack-name>/integrations/zoom-meeting-sdk-client-secret` | The Virtual Participant container, at task start |
| Azure Communication Services connection string | `AcsConnectionString` | `<stack-name>/integrations/acs-connection-string` | The Virtual Participant container, at task start |

A secret is created only when its parameter has a value, so a deployment that
uses none of these features creates none of them.

These secrets are deleted with the stack, regardless of
`EnableDataRetentionOnDelete` — that parameter protects the meeting data a
deployment produced, and these values also exist at the provider and in the
stack parameter.

**How each consumer reads its credential.** The Virtual Participant's ECS task
definition lists the secret's ARN under `Secrets` rather than a value under
`Environment`. The ECS agent resolves it with the **task execution role** and
sets the environment variable in the container when the task starts, so the
value is not part of the task definition and does not appear in
`DescribeTaskDefinition` or the ECS console. The meeting assist Lambda is given
the secret's ARN in `TAVILY_API_KEY_SECRET_ARN` and fetches the value itself,
caching it for the life of the execution environment.

Under `VPLaunchType=MICROVM`, the default, there is no ECS agent, so the MicroVM
launcher Lambda performs the same resolution — on every launch, so that a
rotated credential reaches the next meeting. The delivery route differs from the
ECS one and is worth knowing: a MicroVM takes its configuration from the
Virtual Participant task registry (the `…-VPTaskRegistry` DynamoDB table the AI
stack creates) rather than from an injected environment, so the launcher writes
the resolved values into the `vpConfig` attribute of that participant's item and
the container reads them from there and applies them to its environment before
starting. That table is encrypted with the deployment's customer-managed key and
has point-in-time recovery as `MeetingDataPointInTimeRecoveryDays` sets it, each item expires by TTL on `expiresAt`
roughly nine hours after the launch, and the Virtual Participant's own task role
can read items in it.

Every grant is scoped to the specific secret ARNs a deployment was given — no
wildcards — together with `kms:Decrypt` restricted to requests made through
Secrets Manager.

The Virtual Participant redacts these four from its own log output. Its logs go
to `/aws/lambda-microvms/<stack-name>-vp-logs` under `VPLaunchType=MICROVM` and
to the Virtual Participant stack's `.../fargate/VirtualParticipant` group on the
ECS launch types. Both groups are declared by the stack, encrypted with the
customer-managed key, and kept for `CloudWatchLogsExpirationInDays` — so that
one parameter is where to set how long Virtual Participant logs live.

### The 30-day recovery window

Each secret carries a fixed name, which is what makes the rotation procedures
below usable: you address the secret by a name you can predict. The cost is
that Secrets Manager does not remove a deleted secret immediately. It schedules
it for deletion and holds the name for a 30-day recovery window, and creating a
secret of a held name fails. `AWS::SecretsManager::Secret` exposes no way to
shorten that window, so there are two cases to know about.

**Clearing a credential and setting it again inside 30 days.** Blanking
`SimliApiKey` (say) deletes `<stack-name>/integrations/simli-api-key`; putting a
value back within the window fails the stack update on `CreateSecret`, because
the name is still held. This is the likelier of the two cases — no stack
deletion is involved, only two ordinary parameter changes — so if you are
turning a feature off and expect to turn it back on soon, clear the name as
below rather than waiting.

**Deleting a stack and recreating it under the same name inside 30 days.** The
same thing, for every configured credential at once, on the first one
CloudFormation reaches.

Either way, recover by removing the held name outright and retrying:

```bash
aws secretsmanager delete-secret \
  --secret-id <stack-name>/integrations/simli-api-key \
  --force-delete-without-recovery
```

### Bringing your own secret

Each of the five also accepts the ARN of a secret you have already provisioned,
via a companion parameter (`TavilyApiKeySecretArn`,
`ElevenLabsApiKeySecretArn`, `SimliApiKeySecretArn`,
`ZoomMeetingSdkClientSecretArn`, `AcsConnectionStringSecretArn`). Supply the
value or the ARN, not both — the stack refuses a deployment that sets both
forms of the same credential.

A secret you provide must:

- **Live in the same account and the same region as the stack.** The parameters
  accept any well-formed Secrets Manager ARN, because a CloudFormation
  `AllowedPattern` cannot interpolate the stack's own region or account to check
  it, but only a same-account, same-region secret works. The `kms:Decrypt`
  grants are conditioned on `kms:ViaService = secretsmanager.<stack
  region>.<url suffix>`, so a secret in another region is not decryptable;
  and a secret in another account additionally needs a resource policy on the
  secret itself granting the reader, which this stack neither creates nor
  checks for. Either mistake shows up when the credential is first used — a VP
  task that cannot start, or a web search that reports itself unavailable — not
  at deploy time.
- **Hold the credential as its entire `SecretString`**, not as a field of a JSON
  document.
- **Grant `kms:Decrypt` to the reader in its key policy**, if it is encrypted
  with your own KMS key rather than the AWS managed `aws/secretsmanager` key.
  Which role is the reader depends on the credential and, for the four
  container ones, on the launch type — see below.

#### Which role reads which secret

Getting this wrong is not caught at deploy time: the key policy is yours, the
stack cannot inspect it, and the first sign of a missing grant is the feature
failing when it is next used.

| Secret | Reader |
|---|---|
| Tavily API key | The meeting assist function's role |
| The four Virtual Participant credentials, under `VPLaunchType=MICROVM` (the **default**) | The MicroVM launcher function's role |
| The four Virtual Participant credentials, under `FARGATE` or `EC2` | The Virtual Participant **task execution** role (not the task role) |

Neither Virtual Participant role has a fixed name, so look the ARN up rather
than constructing it. Under the default launch type:

```bash
aws lambda get-function-configuration \
  --function-name <stack-name>-VPMicrovmLauncher \
  --query Role --output text
```

Under `FARGATE` or `EC2`, read it off the task definition the stack created:

```bash
VP_STACK=$(aws cloudformation describe-stack-resources \
  --stack-name <stack-name> --logical-resource-id VIRTUALPARTICIPANTSTACK \
  --query 'StackResources[0].PhysicalResourceId' --output text)
aws ecs describe-task-definition \
  --task-definition "$(aws cloudformation describe-stacks --stack-name "$VP_STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='TaskDefinitionArn'].OutputValue" \
    --output text)" \
  --query 'taskDefinition.executionRoleArn' --output text
```

The meeting assist function's role, for the Tavily key:

```bash
aws lambda get-function-configuration \
  --function-name STRANDS-<stack-name>-MeetingAssist \
  --query Role --output text
```

Then add a statement of this shape to your key's policy. The `kms:ViaService`
condition is the same whichever reader applies, because both of the stack's own
grants carry it — only the principal differs:

```json
{
  "Sid": "AllowLMAToDecryptThisSecret",
  "Effect": "Allow",
  "Principal": { "AWS": "<the role ARN from above>" },
  "Action": "kms:Decrypt",
  "Resource": "*",
  "Condition": {
    "StringEquals": { "kms:ViaService": "secretsmanager.<region>.amazonaws.com" }
  }
}
```

`Resource: "*"` in a key policy means "this key", not every key. If you change
`VPLaunchType` later, the reader changes with it, so revisit the key policy at
the same time.

### Rotating a credential

Rotating a third-party credential from time to time is ordinary practice, and
each of these providers issues replacements from its own console. Doing it once
for each credential you have configured also means every value the deployment
uses is one held as described above — the mechanics are the same either way.

**Storing the new value.** Either update the CloudFormation parameter and apply
the stack update, which stores a new version of the secret for you, or store
the new version yourself in the Secrets Manager console or with
`aws secretsmanager put-secret-value --secret-id <stack-name>/integrations/<name>`.

> If you store it yourself, also set the CloudFormation parameter to the new
> value (or move to the matching `...SecretArn` parameter and manage the secret
> entirely yourself). Otherwise the next stack update writes the parameter's
> older value back over the rotated one.

**When it takes effect** differs between the four Virtual Participant
credentials and the Tavily key, because they are read at different times. It is
worth knowing which is which before you rotate.

*The four Virtual Participant credentials* — ElevenLabs, Simli, the Zoom
Meeting SDK client secret and the ACS connection string — are read at the start
of each meeting's task, and a Virtual Participant task runs one meeting. So the
**next meeting to start uses the new value**, with no new task definition
revision and no forced ECS deployment. That holds on every launch type: under
`VPLaunchType=MICROVM` the launcher resolves the secrets per launch for exactly
this reason. A meeting already in progress finishes on the value it started
with.

*The Tavily key* is read by the meeting assist Lambda on the first web search
each execution environment performs and cached there for that environment's
life, so it **takes effect as execution environments recycle**. How long that
takes is up to Lambda and depends on the deployment's traffic — under steady
use an environment can stay warm for hours.

A stack update does not hasten it. The function is configured with the secret's
ARN, which does not change when the value does, so updating `TavilyApiKey`
leaves the function's configuration identical and Lambda has no reason to
replace anything. If you need the new key in use immediately, change the
function's configuration directly, which is what makes Lambda start new
execution environments:

```bash
aws lambda update-function-configuration \
  --function-name STRANDS-<stack-name>-MeetingAssist \
  --description "Tavily key rotated $(date -u +%FT%TZ)"
```

That edits a stack-managed resource out of band, so CloudFormation will report
drift on the description until a later stack update resets it. Nothing else
about the function changes.

## Networking

- **VPC** with public and private subnets across 2 Availability Zones for high availability
- **NAT gateway** for outbound internet access from private subnets
- **Application Load Balancer** for the WebSocket server endpoint, in the public
  subnets. Its only caller is the WebSocket CloudFront distribution: its
  security group admits the CloudFront origin-facing managed prefix list
  (`com.amazonaws.global.cloudfront.origin-facing`), and its listener forwards
  only requests that carry the distribution's origin header. The Virtual
  Participant live view's load balancer (EC2 and Fargate launch types) is set
  up the same way.
- **Security groups** for network-level access control between components
- **Optional**: Use an existing VPC and subnets instead of the auto-created network infrastructure.
  The private subnets must reach the AWS service APIs the tasks call, through
  a NAT gateway or interface VPC endpoints. The AWS Lambda API is one of them:
  the WebSocket transcriber and the Virtual Participant invoke their LMA API
  functions directly instead of calling the REST API, so an `execute-api`
  interface endpoint with private DNS in the VPC does not affect them (see
  [Backends that run inside the VPC](api-and-realtime.md#backends-that-run-inside-the-vpc)).

### VPC Block Public Access

[VPC Block Public Access](https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa.html)
(BPA) is an account-level, per-Region setting that drops traffic between
internet gateways and every VPC and subnet that is not excluded from it. In
*ingress-only* mode (`block-ingress`) it drops inbound internet traffic; in
*bidirectional* mode (`block-bidirectional`) it also drops outbound traffic,
including traffic through NAT gateways. Some organizations turn it on for
every account.

LMA's capture path enters the VPC from the internet. The Chrome extension, the
Desktop Capture App and the Stream Audio page connect to the WebSocket
CloudFront distribution, which calls the transcriber's internet-facing
Application Load Balancer in the public subnets. With the `FARGATE` and `EC2`
Virtual Participant launch types, the live view takes the same route to a load
balancer of its own; the default `MICROVM` launch type has no such load
balancer. Under BPA that hop is
dropped, so the web UI (served from Amazon S3) works but capture never starts:
the WebSocket handshake waits about 20 seconds and CloudFront answers
`502 Bad Gateway`, while every stack is complete, the ECS service is running
and the load balancer's targets are healthy.

**When LMA creates the VPC** (`UseExistingVPC` is `false`), the VPC stack
excludes its two public subnets from BPA in `allow-bidirectional` mode
(`CreateVpcBlockPublicAccessExclusions`, default `true`). The public subnets
hold only the NAT gateways, the transcriber's load balancer and, with the
`FARGATE` or `EC2` launch type, the live view's load balancer. The
private subnets, where the transcriber and Virtual Participant tasks run, and
the VPC as a whole are not excluded and stay under the account's BPA mode. AWS
allows exclusions to be created while BPA is off, so an account that turns BPA
on later keeps working. Set the parameter to `false` if:

- an AWS Organizations declarative policy for BPA does not allow exclusions in
  the account. Creating the exclusions is then expected to fail and roll the
  deployment back, though this has not been tested. Capture cannot work there
  while BPA blocks ingress until the organization's administrator allows
  exclusions for these subnets;
- you prefer to create and manage the exclusions yourself.

Each exclusion counts against the account's quota of VPC BPA exclusions per
Region (50 by default), so every LMA stack that creates its VPC uses two.

**When you bring your own VPC** (`UseExistingVPC` is `true`), LMA does not
change your subnets' BPA posture, and the parameter has no effect. If BPA is on,
exclude the two public subnets you passed as `PublicSubnet1` and
`PublicSubnet2`, and no others:

```bash
aws ec2 describe-vpc-block-public-access-options --region <region>
aws ec2 create-vpc-block-public-access-exclusion --region <region> \
  --subnet-id <public-subnet-id> --internet-gateway-exclusion-mode allow-bidirectional
aws ec2 describe-vpc-block-public-access-exclusions --region <region>
```

Repeat the second command for the other public subnet, and wait until both
exclusions are `create-complete` (a few minutes). In bidirectional mode, the
subnets holding the NAT gateways your private subnets use need an exclusion
too, as AWS describes NAT gateway traffic as blocked otherwise; with LMA's own
VPC those are the same two public subnets.

**Why not CloudFront VPC origins.** A
[VPC origin](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-vpc-origins.html)
would let CloudFront reach an internal load balancer in a private subnet, but
the BPA documentation
([AWS service impact and support](https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa-basics.html#security-vpc-bpa-service-support))
lists CloudFront VPC origins among the traffic BPA blocks,
and CloudFront requires the VPC to have an internet gateway for them. A VPC
origin would therefore still need an exclusion, and would add a stack-update
replacement of the load balancer, without removing the need for one.

**Updating a stack that already runs.** The update creates the two exclusions
in the stack's VPC and changes the transcriber load balancer's security group
in place; the load balancer, the WebSocket endpoint and the clients'
configuration are unchanged. If you worked around BPA by creating exclusions
for these subnets by hand, delete them before the update, or set
`CreateVpcBlockPublicAccessExclusions` to `false` to keep yours; whether AWS
accepts a second exclusion for the same subnet has not been verified.

## WAF (Web Application Firewall)

LMA includes an **optional** AWS WAFv2 Web Application Firewall that can restrict access to regional resources by IP address. WAF is **disabled by default** (zero additional cost) and can be enabled by customers who need IP-based access control.

### Configuration

Set the `ApiAllowedIPv4Ranges` parameter to a comma-separated list of IPv4 CIDR ranges to enable WAF:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `ApiAllowedIPv4Ranges` | `0.0.0.0/0` | Allowed IPv4 CIDR ranges. Default disables WAF. Example: `192.168.1.0/24, 10.0.0.0/16` |

### How it works

- **Disabled (default)**: When set to `0.0.0.0/0`, no WAF resources are created. All IPs can access the API.
- **Enabled**: When set to specific CIDR ranges, a REGIONAL WAFv2 WebACL is created with an IP-based allow-list rule. The default action is **Block**, meaning only traffic from the specified IP ranges is allowed.

### Protected resources

When WAF is enabled, the WebACL is automatically associated with:

- **The LMA REST API** (`ApiBaseUrl`), which the web UI, the capture clients and the backends call. The realtime WebSocket API (`RealtimeUrl`) cannot be associated with AWS WAF.

The WAF WebACL uses `REGIONAL` scope, making it compatible with API Gateway REST APIs and Application Load Balancers in the same region. Future resources can be associated with the same WebACL by adding additional `AWS::WAFv2::WebACLAssociation` resources.

### Cost

- **WAF disabled (default)**: $0/month
- **WAF enabled**: ~$7/month base (WebACL + rules) + $0.60 per million requests

### API Gateway security

The MCP API Gateway includes the following security controls regardless of WAF enablement:

| Control | Description |
|---------|-------------|
| **Custom Lambda Authorizer** | Validates API keys via SHA-256 hash lookup in DynamoDB |
| **Request Validation** | API Gateway validates request parameters before forwarding |
| **Access Logging** | Structured JSON access logs with per-request details sent to CloudWatch |
| **Execution Logging** | API Gateway execution logs (authorizer decisions, integration telemetry) at INFO level |
| **Throttling** | Rate limiting at 100 req/sec with burst limit of 50 |
| **Metrics** | CloudWatch metrics enabled for monitoring |
| **Response headers** | Every response, from the MCP function or from API Gateway itself (a refused key, throttling), carries `Strict-Transport-Security: max-age=31536000; includeSubDomains`, `X-Content-Type-Options: nosniff` and `Cross-Origin-Resource-Policy: same-origin` |

### LMA REST and realtime WebSocket APIs

The stack deploys a REST API (`ApiBaseUrl`) and a realtime WebSocket API (`RealtimeUrl`) which the web UI, the browser extension, the Desktop Capture App and the backends use. Their controls:

| Control | Description |
|---------|-------------|
| **Lambda authorizer** | `POST /op/{field}` and the WebSocket API's `$connect` admit only an ID token of the LMA user pool issued to the web UI's app client, checked for its signature, issuer, audience, token use, expiry and role. On the WebSocket API the token is offered as a `Sec-WebSocket-Protocol` value, never in the URL, and the handshake is answered with `lma-realtime` alone |
| **IAM route** | `POST /iam/op/{field}` admits only SigV4-signed requests whose credentials are granted `execute-api:Invoke` on that field's path |
| **Backend API functions** | The WebSocket transcriber's and the Virtual Participant's task roles are each granted `lambda:InvokeFunction` on their own function (`TranscriberBackendApiFunction`, `VirtualParticipantBackendApiFunction`) and on no IAM route field. Each function serves the fields listed in its configuration, as an IAM caller, and takes no identity from the request |
| **Field roles** | Each field admits the roles the GraphQL schema names for it, and every subscription checks the meeting's owner and sharing list when it is opened and again for each message |
| **Other paths** | Every other method and path is refused by API Gateway; the CORS preflight (`OPTIONS`) is answered by API Gateway with headers only, and names the web UI's origin only |
| **Endpoint type** | `ApiEndpointVisibility`: `REGIONAL`, or `PRIVATE`, reachable only through the interface VPC endpoints in `ApiVpcEndpointIds` |
| **WAF** | `ApiAllowedIPv4Ranges`, above (REST API only) |
| **Throttling** | REST: 1,000 requests a second with a burst of 2,000; WebSocket: 1,000 messages a second with a burst of 500 |
| **Logging** | The dispatcher logs one line per request (field, auth mode, caller's sub or role session ARN, status, duration) and never a header, token or argument. The authorizer logs one line per decision (allow or refuse, a reason code, the route, the source IP where API Gateway gives one, and the caller's sub once the token has verified), never the token or a header, and counts each refusal in the `ApiAuthorizerDenials` metric. API Gateway access logs, with no header, when `EnableApiGatewayAccessLogs` is `true`, which needs the Region's API Gateway account setting to name a CloudWatch Logs role |
| **Response headers** | `Cache-Control: no-store`, `Strict-Transport-Security: max-age=63072000; includeSubDomains` and `X-Content-Type-Options: nosniff` on every answer: the dispatcher's, the preflight's and API Gateway's own |

#### API Gateway access logs

API Gateway access logs for the two APIs are off by default (`EnableApiGatewayAccessLogs` is `false`). Requests are recorded without them: the dispatcher writes one line for each request and the WebSocket handler one for each connection, and the authorizer writes one line for each decision it makes, including every refusal before a request reaches the dispatcher, and counts refusals in the `ApiAuthorizerDenials` metric (shown on the stack's dashboard).

To turn access logs on:

1. Make sure the Region's API Gateway account setting names a CloudWatch Logs role. This setting is shared by every API in the account and Region, and LMA neither creates nor changes it. If a role is already set there, by you or by another stack, it is used as it is and there is nothing to do. Otherwise, create a role that API Gateway (`apigateway.amazonaws.com`) can assume, with the AWS managed policy `AmazonAPIGatewayPushToCloudWatchLogs`, and set it in the API Gateway console under **Settings**, or with `aws apigateway update-account --patch-operations op=replace,path=/cloudwatchRoleArn,value=<role ARN>`.
2. Update the stack with `EnableApiGatewayAccessLogs` set to `true`. The update fails if no role is set.

The access log lines name the request, the route, the status, the caller's source IP, and the authorizer's principal or the IAM caller's ARN, and never a header or a token. Removing the account's role later stops log delivery for every API in the Region that writes access logs, not only LMA's.

## CloudFront CDN

- Configurable **price class**: PriceClass_100 (North America and Europe), PriceClass_200 (adds Asia, Africa, Middle East), or PriceClass_All (all edge locations)
- Optional **geographic restrictions** via ISO 3166-1 alpha-2 country codes to limit access by region
- **Origin access control** for the web UI's S3 bucket: the distribution signs
  its requests to the bucket with a CloudFront origin access control
  (`WebAppOriginAccessControl` in `lma-main.yaml`), and the bucket policy
  (`WebAppBucketPolicy` in `lma-ai-stack/deployment/lma-ai-stack.yaml`) allows
  the CloudFront service principal, on behalf of the stack's own web UI
  distribution only, to read objects and list the bucket. Listing lets S3
  answer 404 for a file that does not exist; the distribution answers both 403
  and 404 with the web UI's `index.html`, which routes the request in the browser. The bucket is
  otherwise private, with every public access block setting on, and refuses
  requests that do not use TLS. The origin access identity (OAI) the
  distribution used in releases up to 0.4.1 is no longer created, and the
  bucket policy no longer grants it access.

### Response headers

The web UI's distribution adds these headers to every response, through the
response headers policy `SecurityHeadersPolicy` in
`lma-ai-stack/deployment/lma-ai-stack.yaml`:

| Header | Value |
|--------|-------|
| `Content-Security-Policy` | The sources the web UI uses, by name (below) |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` |
| `X-Content-Type-Options` | `nosniff` |
| `X-Frame-Options` | `DENY`, when `AllowedEmbedOrigins` is empty (the default); not sent when it lists origins |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `Permissions-Policy` | `camera`, `microphone` and `display-capture` for the web UI's own origin, for Stream Audio/Video; `geolocation`, `payment`, `usb`, `serial`, `hid`, `bluetooth` and `midi` for no origin |
| `Cross-Origin-Resource-Policy` | `same-origin` |
| `Server` | `CloudFront` (the policy removes the origin's own `Server` header, and CloudFront sends its own) |

The Content-Security-Policy allows:

| Directive | Sources |
|-----------|---------|
| `default-src`, `frame-src`, `form-action` | `'self'` |
| `frame-ancestors` | `'self'`, followed by the origins in the stack parameter `AllowedEmbedOrigins`, if any |
| `script-src` | `'self'`. Every script is a file on the distribution, and none needs `eval`. |
| `style-src` | `'self' 'unsafe-inline'`. The stylesheets are files on the distribution; the diagram, math and PDF libraries add style elements and attributes as they render. |
| `img-src` | `'self'`, `data:`, `blob:`, and the recordings bucket in both URL forms its presigned links use, `https://<bucket>.s3.<region>.<suffix>` and `https://s3.<region>.<suffix>/<bucket>/`: every picture the app shows (key frames, chat attachment previews, consent evidence) is in that bucket, so pictures load from no other bucket or host |
| `media-src` | `'self'`, `blob:`, and the deployment's regional S3 endpoint in both URL forms, `https://*.s3.<region>.<suffix>` and `https://s3.<region>.<suffix>`, for presigned links to recordings and video |
| `font-src` | `'self' data:` |
| `worker-src` | `'self' blob:` |
| `connect-src` | `'self'`; the stack's REST API host (`https://<id>.execute-api...`) and realtime WebSocket API host (`wss://<id>.execute-api...`); `cognito-idp`, `cognito-identity`, `ssm` and `translate` in the stack's Region (a Virtual Participant is launched through the LMA API, so no Step Functions host is named); the regional S3 endpoint as above; `https://registry.modelcontextprotocol.io` for the MCP Servers page; `wss://*.cloudfront.net` for the WebSocket transcriber, which has its own CloudFront distribution; and `wss://*.lambda-microvm.<region>.on.aws` for the Virtual Participant's live view when `VPLaunchType=MICROVM` |
| `object-src`, `base-uri` | `'none'` |

`frame-ancestors` names the origins whose pages may show the web UI in a frame.
With the stack parameter `AllowedEmbedOrigins` empty, the default, it is
`frame-ancestors 'self'` and the distribution also sends `X-Frame-Options: DENY`,
so only the web UI's own origin may frame its pages. To show the
[embeddable components](embeddable-components.md#allowing-your-application-to-frame-lma)
in your own application, set `AllowedEmbedOrigins` to a comma-separated list of
`https://` origins (a host, an optional port, no path; a host may start with `*.`
to match its subdomains; prefer exact hosts where other sites are served under
the same domain). The directive then becomes `frame-ancestors 'self'`
followed by those origins, and `X-Frame-Options` is not sent, because it cannot
name a list of origins and a browser that understands `frame-ancestors` ignores
it. The parameter is limited to 560 characters, which keeps the whole policy
within CloudFront's limit on the header's length. The web UI is built with the
same list: besides the web UI's own origin, they are the only origins its
embeddable components exchange `postMessage` messages with.

`Permissions-Policy` is the same whatever `AllowedEmbedOrigins` says. Its
allowlist names the origins of the web UI's page and of the frames the web UI
embeds; inside another origin's iframe the web UI's page is still `self`, and
the embedding page grants the microphone, camera and screen capture through the
iframe's `allow` attribute.

`Cross-Origin-Opener-Policy` is not sent. The MCP server OAuth sign-in and an
embedded component opened as a popup (see
[Embeddable Components](embeddable-components.md)) post their result to the
window that opened them, and a browser removes that link when the popup loads a
page that sends the header. Every page of the web UI is the same document, so
the header cannot be sent on the other pages alone.

If you customise the web UI to load a script, style, font, picture or media
file from another origin, or to call another service from the browser, add the
origin to the matching directive in `SecurityHeadersPolicy`. The browser
refuses anything the policy does not allow, and the refusal appears only in the
browser's developer console, not in any log in your account. For the same
reason the policy names the AWS services the browser calls; a change to the UI
that constructs another AWS SDK client fails
`lma-ai-stack/test/test_web_ui_response_headers.py` until its service is added.

## IAM

- **Least-privilege policies** for all IAM roles created by the stack
- Of the roles the stack creates, only the call event processor's, the summary regenerator's and the Virtual Participant status publisher's are granted `events:PutEvents` on the meeting event bus: on that bus alone, with the `events:source` condition key set to `lma` (see [Meeting Lifecycle Events](meeting-events.md#the-event-bus))
- Optional **permissions boundary** via the `InstallationPermissionsBoundaryArn` parameter, applied to all roles created during installation
- The Virtual Participant's task role, which is also its MicroVM execution role, may read one thing from the VirtualParticipant table: a `GetItem` of a record's `id` and `meetingPassword`, limited with the `dynamodb:Attributes` and `dynamodb:Select` condition keys. The Virtual Participant reads its meeting password that way when it starts, and no launch request carries the password (see [How the VP gets the meeting password](virtual-participant.md#how-the-vp-gets-the-meeting-password))

## Observability

- **AWS X-Ray tracing** for distributed request tracing across Lambda functions and API calls
- **CloudWatch Logs** with configurable retention (1 to 3653 days)
- **CloudWatch metrics** for Lambda, ECS, and API Gateway

## Data Retention

[What LMA stores, and for how long](privacy-and-data-handling.md#what-lma-stores-and-for-how-long)
on the Privacy and Data Handling Controls page is the inventory of meeting data:
each kind of data, where it is stored, how long it is kept by default, what
controls that, and what deleting a meeting or the stack does to it. These stack
parameters set the retention periods; each is described in the
[CloudFormation Parameters Reference](cloudformation-parameters.md):

| Parameter | Default | What it sets |
|-----------|---------|--------------|
| `MeetingRecordExpirationInDays` | 90 | The DynamoDB time to live of meeting records (with their summaries and consent records), usage records and Virtual Participant records. Consent evidence images are deleted with their meeting record, and the backstop lifecycle rule on them is this value rounded up to whole days plus 14. An Admin can shorten it, and not lengthen it, for meeting and usage records on the Configuration page ([Retention](configuration-guide.md#retention-settings-the-stack-limits)) |
| `TranscriptionExpirationInDays` | 90 | The DynamoDB time to live of transcript segments and key-frame items, shortened the same way, and the S3 lifecycle rules on transcript and summary files and key-frame images |
| `AudioRecordingExpirationInDays` | 90 | The S3 lifecycle rules on audio and video recordings. **Retention › Delete the recordings after the summary** deletes a meeting's recordings sooner ([Transcript and Recording Deletion After the Summary](transcript-deletion.md)) |
| `CloudWatchLogsExpirationInDays` | 90 | The retention of the stack's CloudWatch log groups |
| `MeetingDataPointInTimeRecoveryDays` | 35 | The point-in-time recovery window of the DynamoDB tables that hold meeting content or personal data about accounts; 0 turns it off. See [Point-in-time recovery of the DynamoDB tables](privacy-and-data-handling.md#point-in-time-recovery-of-the-dynamodb-tables) |
| `VPSchedulerStateMachineLogsExpirationInDays` | 7 | The retention of the scheduled Virtual Participant state machine's log group |
| `EnableDataRetentionOnDelete` | `true` | Whether the DynamoDB tables, S3 buckets and KMS key are kept when the stack is deleted; see [Cleanup](cleanup.md#retained-resources) |

The recordings bucket is versioned, and removes noncurrent object versions one
day after they stop being current; see
[Earlier versions in the recordings bucket](privacy-and-data-handling.md#earlier-versions-in-the-recordings-bucket).

## Where meeting content is processed

Meeting content here means a meeting's audio, its transcript, the text and images
of its shared screen, its chat, and anything derived from them, such as summaries
and assistant answers. This section lists every place LMA sends it, so that a
deployment with a data-residency requirement can check each one.

### The AWS Region of the stack

LMA's own resources all run in the AWS Region the stack is deployed to: the
WebSocket transcriber, the Virtual Participant tasks, the Lambda functions, the
ASR MicroVM speech engine where it is deployed (see [MicroVM ASR](microvm-asr.md)), and the
DynamoDB tables, S3 buckets, Kinesis stream and the REST and WebSocket APIs that store and carry
meeting content. The web UI is served through CloudFront, whose edge locations
cache the UI's static files only; meeting content reaches the browser from the
Region's REST and WebSocket APIs.

### Amazon Transcribe

Streaming transcription, from the WebSocket transcriber and from the Virtual
Participant, and the transcription of uploaded recordings, call Amazon Transcribe
in the stack's Region. Live translation on the meeting page calls Amazon Translate
in the same Region from the browser.

### Amazon Bedrock

Every Amazon Bedrock model LMA calls runs where the **Model inference geography**
setting allows. The setting is in the **Amazon Bedrock Models** section of
**Configuration ▸ Configuration** and applies to the summaries and meeting insights
(summaries, invitation parsing, speaker naming, the agenda, and the transcript
search tools), the meeting assistant and the troubleshooting agent, the meeting
assistant's knowledge bases, key frame text, the Meeting Consent section's
evidence check model, and the Virtual Participant's page-automation model.

| Value | Where inference runs |
|-------|----------------------|
| **Global** (default) | Each model id is used as chosen. The shipped defaults are `global.` cross-Region inference profiles, which Amazon Bedrock may serve from any commercial AWS Region. |
| **Same geography as this deployment** | Within the geography of the stack's Region. A model whose id routes outside it (a `global.` profile, or another geography's) is run as the same model through the geography's inference profile, or as the in-Region model. |
| **In-region only** | In the stack's Region only, using the plain model id. Amazon Bedrock offers most Claude models in a Region only through inference profiles, so this value usually needs an Amazon Nova model. |

The geography of each Region, narrowest first:

| Stack Region | Inference profiles used under **Same geography** |
|--------------|-------------------------------------------------|
| `us-*` | `us.` (Regions in the United States) |
| `us-gov-*` | `us-gov.` (AWS GovCloud (US) Regions) |
| `ca-*` | `ca.` (Regions in Canada) |
| `eu-*` | `eu.` (Regions in Europe) |
| `ap-northeast-1`, `ap-northeast-3` | `jp.` (Japan), then `apac.` |
| `ap-southeast-2`, `ap-southeast-4` | `au.` (Australia), then `apac.` |
| `ap-south-1`, `ap-south-2` | `in.` (India), then `apac.` |
| other `ap-*` | `apac.` (Regions in Asia Pacific) |
| any other Region | none: the in-Region model id |

A model id that is already within the geography, such as a `us.` profile in a
`us-east-1` deployment, is used as chosen. The setting decides where a model runs
and never which model: a model chosen on the page is only ever addressed through a
different profile of the same model.

**When the geography has no id for a model, the feature reports an error instead
of calling Amazon Bedrock outside it.** Which profiles exist depends on the model
and on the Region. For example, at the time of writing there is no Japan or APAC
profile for Claude Sonnet 5.5, so a Tokyo deployment under **Same geography** needs
another summary model. The section shows, before a change is saved, the id each
feature will run as and which features have no id in the selected geography. It
also marks an id that the shipped catalogue does not list for the Region, such as
a plain model id the Region does not offer on demand, because a call with that id
may fail.

A feature that cannot read the setting from the configuration table (for example
because the table read is throttled or denied) also reports an error rather than
running as **Global**, and the call is not made. This includes deployments that
have never changed the setting: the read fails before the feature knows what the
setting holds. A deployment with no configuration table, or one whose table is
read successfully and has never had the setting saved, runs as **Global**.

Which ids exist is read from a catalogue shipped with LMA
(`lma_config/bedrock_inference_catalog.json`), built from the Amazon Bedrock
`ListInferenceProfiles` and `ListFoundationModels` APIs by
`scripts/bedrock_inference_catalog.py`. For a Region the catalogue does not list,
the geography's profile id is built by rule and used unchecked, with a warning in
the function's log.

The setting does not apply to the following, which have their own controls:

- **Amazon Nova Sonic**, the voice assistant, runs in the Region the
  `AmazonNovaSonicRegion` stack parameter names (this stack's Region when blank).
- **Amazon Titan Text Embeddings**, which indexes knowledge-base documents and
  meeting transcripts, runs in the knowledge base's Region.
- A Bedrock Knowledge Base or Guardrail you supply runs where that resource is.

Deploy-time model validation (the `ModelValidation` parameter) calls the shipped
`global.` defaults once, with a fixed question and no meeting content.

The meeting cost estimate prices an id the setting produces that the price table
does not list at the same model's listed price; see
[Meeting Cost Estimate](meeting-cost-estimate.md#how-a-line-is-priced).

### Optional integrations outside AWS

Each of these receives meeting content only when it is configured, and from then on
for every meeting that uses it:

| Integration | Enabled by | What it receives |
|-------------|-----------|------------------|
| Tavily web search | The `TavilyApiKey` stack parameter | The search queries the meeting assistant writes, which can quote the meeting. See [Meeting Assistant](meeting-assistant.md#tavily-web-search). |
| ElevenLabs voice assistant | **Voice assistant** set to ElevenLabs in the Virtual Participant section, with the `ElevenLabsApiKey` (or `ElevenLabsApiKeySecretArn`) stack parameter | The meeting audio the voice assistant listens to, and its conversation. See [ElevenLabs Setup](elevenlabs-setup.md). |
| Simli avatar | The `SimliApiKey` (or `SimliApiKeySecretArn`) stack parameter and a Simli face ID | The voice assistant's spoken replies, which it renders as the avatar's video. See [Simli Avatar Setup](simli-avatar-setup.md). |
| Azure Communication Services | An ACS connection string (`AcsConnectionString` or `AcsConnectionStringSecretArn`) | The Teams meeting's audio, video and chat, which a Virtual Participant joins through ACS instead of the Teams web client. See [Teams ACS SDK](teams-acs-sdk.md). |
| MCP servers | An MCP server added on the MCP Servers page | The tool calls the meeting assistant makes to it, which can quote the meeting. See [MCP Servers](mcp-servers.md). |
| Lambda hook functions | The `TranscriptLambdaHookFunctionArn`, `StartOfCallLambdaHookFunctionArn`, `EndOfCallLambdaHookFunctionArn` and `PostCallSummaryLambdaHookFunctionArn` stack parameters | Transcript segments, meeting events or the summary, in your own Lambda functions, which may send them on. See [Lambda Hook Functions](lambda-hook-functions.md). |

The meeting platform itself (Zoom, Microsoft Teams, Google Meet, Amazon Chime or
Webex) hosts the meeting a Virtual Participant joins, under that platform's own
terms.

## Related Documentation

- [CloudFormation Parameters Reference](cloudformation-parameters.md)
- [Troubleshooting](troubleshooting.md)
