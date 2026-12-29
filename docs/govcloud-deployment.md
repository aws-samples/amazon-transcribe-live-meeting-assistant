---
title: "Deploying LMA in AWS GovCloud (US)"
deployment: [cloud]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->

# Deploying LMA in AWS GovCloud (US)

LMA deploys in **AWS GovCloud (US-West), `us-gov-west-1`**, from templates that
the publish produces for it. This page explains how those templates are built,
what differs from a deployment in a commercial Region, the parameters a GovCloud
deployment needs, the services and third parties a GovCloud deployment talks to,
and how the maintainers test it.

`us-gov-east-1` is not supported: it does not offer Amazon Translate, Amazon
Comprehend, Amazon Transcribe language identification and redaction, or Amazon
Bedrock AgentCore, which LMA uses. The publish, the deploy and the template itself
refuse it.

> **Status.** The GovCloud templates are produced and checked offline on every
> change (the transform's own checks, and cfn-lint for `us-gov-west-1`), but no
> GovCloud deployment has yet been run from them. The first deployment through the
> manual GitLab jobs below is what will confirm them; until then treat a GovCloud
> deployment as a preview. The items that only a live deployment can settle are
> listed in [Not yet verified](#not-yet-verified).

## How the GovCloud templates are made

CloudFormation refuses a template that declares a resource type the Region does
not offer, even under a condition that is false. LMA's templates declare
CloudFront distributions, Lambda@Edge, S3 Vectors and Lambda MicroVM resources,
none of which GovCloud offers, so they cannot be deployed there as they are.
Instead, `lma publish --govcloud` publishes the ordinary templates and then
transforms each one for GovCloud, following the approach of the
[GenAI IDP accelerator](https://github.com/aws-solutions-library-samples/accelerated-intelligent-document-processing-on-aws):

1. The publish builds and uploads everything as usual.
2. It reads the uploaded tree back, from `<prefix>/lma-main.yaml` through every
   nested stack's `TemplateURL`, and transforms each template
   (`lib/lma_sdk/lma_sdk/_core/govcloud/`): it removes what GovCloud lacks, adds
   the replacements described below, and pins the parameters whose other values
   would need a missing service.
3. It checks the result: no resource of a type GovCloud lacks (including the
   Lambda MicroVM types, which cfn-lint has no schema for), no reference to
   anything the template does not declare, no policy with an empty statement
   list, and every nested stack passed exactly the parameters it declares and
   read only the outputs it has. Every IAM statement the transform drops or
   narrows is printed.
4. It runs `cfn-lint --region us-gov-west-1` over the transformed templates and
   fails on any error. cfn-lint must be installed (`pip install cfn-lint`); a
   GovCloud publish without it fails.
5. It uploads `<prefix>/lma-main-govcloud.yaml` and the nested templates under
   `<prefix>/<version>/govcloud/`, beside the commercial ones, which it does not
   change.

The commercial templates are unaffected: a publish without `--govcloud` in a
commercial Region runs none of this and uploads the same templates as before.

No GovCloud template is published by the LMA releases, so a GovCloud deployment
always builds from source.

## Deploying

You need, in the GovCloud account:

- the build tools of an ordinary publish (see [Deployment Artifacts](deployment-artifacts.md)),
  and cfn-lint;
- two DNS names you control, one for the WebSocket transcriber and one for the
  Virtual Participant live view, and an AWS Certificate Manager certificate in
  `us-gov-west-1` for each (one certificate may cover both; ACM in GovCloud
  validates by DNS only);
- credentials for the GovCloud account.

Build and deploy in one step:

```bash
lma deploy --from-code . --region us-gov-west-1 --stack-name LMA --wait \
  --admin-email admin@example.gov \
  -p TranscriberDomainName=transcriber.example.gov \
  -p TranscriberCertificateArn=<transcriber-certificate-arn> \
  -p VncDomainName=live-view.example.gov \
  -p VncCertificateArn=<live-view-certificate-arn>
```

Or publish first and deploy the GovCloud template:

```bash
./publish.sh <bucket-basename> <prefix> us-gov-west-1 govcloud
# or: lma publish --region us-gov-west-1 --govcloud ...
lma deploy --region us-gov-west-1 --template-url \
  https://s3.us-gov-west-1.amazonaws.com/<bucket-basename>-us-gov-west-1/<prefix>/lma-main-govcloud.yaml ...
```

`--govcloud` is switched on in every `us-gov-` Region and cannot be switched off
there. `lma deploy` in GovCloud refuses `--template-url` and `--template-file`
unless they name a GovCloud template, and refuses to deploy at all when the
publish produced none, rather than fall back to the commercial template.
`make publish ... GOVCLOUD=1` passes the flag through, and
`./publish.sh ... govcloud` takes it as a fifth (or fourth) word.

The publish can also run in a commercial account, with `--govcloud`, to build and
check the GovCloud templates there; they only deploy in GovCloud, where the
artifacts must be published again, because S3 buckets cannot be read across
partitions.

After the stack is created, create two DNS records (CNAME or alias):

| Name | Points at |
|---|---|
| `TranscriberDomainName` | the `TranscriberLoadBalancerDNSName` output |
| `VncDomainName` | the `VncLoadBalancerDNSName` output |

The web UI is at the `ApplicationCloudfrontEndpoint` output (the name is kept for
the tools that read it), on the REST API's own URL.

## What differs from a commercial deployment

| Commercial | GovCloud | Why |
|---|---|---|
| Web UI on a CloudFront distribution, with an optional custom domain | Web UI served from its S3 bucket by the REST API's `prod` stage (`https://<api-id>.execute-api.us-gov-west-1.amazonaws.com/prod/`), with the same Content-Security-Policy and response headers on every response | CloudFront is not offered |
| WebSocket transcriber behind a CloudFront distribution | The transcriber's load balancer serves HTTPS on `TranscriberDomainName` with `TranscriberCertificateArn`, from `PublicIngressCidr` | CloudFront is not offered |
| Virtual Participant live view through CloudFront, with Lambda@Edge checking each viewer's token | The live view's load balancer serves HTTPS on `VncDomainName` with `VncCertificateArn`, from `PublicIngressCidr`; the Virtual Participant's own task checks each viewer's token (the same short-lived, participant-scoped token) before connecting it, with a key derived for that one participant from the deployment's signing secret: the stack's `VncViewerKeyFunction` derives it at launch and the launch passes it to the task, and the live view tokens are signed with it | CloudFront and Lambda@Edge are not offered |
| ASR MicroVM engine (and voice enrollment), selectable per meeting source | Amazon Transcribe for every meeting; `EnableMicrovmAsr` and `EnableVoiceEnrollment` are fixed to `false` | Lambda MicroVMs are not offered |
| Virtual Participant launch types `MICROVM` (default), `EC2`, `FARGATE` | `EC2` (default) or `FARGATE` | Lambda MicroVMs are not offered |
| Knowledge bases on S3 Vectors | Knowledge bases on an Amazon OpenSearch Serverless vector collection, one per knowledge base | S3 Vectors is not offered for Amazon Bedrock Knowledge Bases |
| Amazon Nova Sonic voice assistant | Not offered: `VoiceAssistantProvider` allows `none` (the default) and `elevenlabs` | Nova Sonic is not offered in GovCloud |
| Models through `global.` inference profiles | The same models through their `us-gov.` profiles: the Model inference geography setting's `global` (the default) is read as `geography` in a GovCloud Region | No `global.` profiles in GovCloud |
| AWS Context integration (`EnableAwsContext`) | Fixed to `false` | Not offered in GovCloud |
| Cognito hosted UI at `<domain>.auth.<region>.amazoncognito.com` | `<domain>.auth-fips.us-gov-west-1.amazoncognito.com`, for the sign-in links and the MCP server's OAuth URLs | GovCloud's Cognito hosted UI is on its FIPS endpoint |

Removed parameters: `CloudFrontPriceClass`, `CloudFrontAllowedGeos`,
`WebAppCustomDomainName` and `WebAppCustomDomainCertificateArn`. Removed outputs:
`WebAppCloudFrontDomainName`.

The live view key of a Virtual Participant is passed to its task in the launch
parameters: the RunTask container override, the state machine's execution data
(which its log group records, as it records the rest of each launch's input) and,
for a meeting scheduled ahead, the EventBridge Scheduler schedule's target input,
which is deleted when the schedule fires. `VncViewerKeyFunction` is the only part
of the Virtual Participant stack that reads the signing secret. The task role has
no read access to the signing secret, the RunTask overrides, the schedules or the
state machine's log group. A key admits viewers to that one participant's live
view only, and only with a viewer token that `createVncEdgeToken` issues after its
access check.

The default models that `ValidateParameters` checks at deployment are
`us-gov.anthropic.claude-sonnet-5-5`, `us-gov.anthropic.claude-haiku-5-5`,
`us-gov.anthropic.claude-haiku-4-5-20251001-v1:0` and
`amazon.titan-embed-text-v2:0`. Amazon Nova 2 Lite has no GovCloud profile: a
setting that names it is refused with the Model inference geography message, so
choose Amazon Nova Lite, Micro or Pro (offered in-Region) or a Claude model
instead. Enable model access for these models in the Amazon Bedrock console of
the GovCloud account before deploying. `MCPServerCallbackURLs` defaults to Amazon
Quick's GovCloud callback and the local test callback.

The OpenSearch Serverless collections have a minimum capacity, and so a minimum
hourly charge, that S3 Vectors does not; see
[Amazon OpenSearch Serverless pricing](https://aws.amazon.com/opensearch-service/pricing/).
Set `TranscriptKnowledgeBase` to `DISABLED`, and do not have the stack create a
meeting assistant knowledge base, to deploy without them.

### New parameters

| Parameter | Default | Meaning |
|---|---|---|
| `TranscriberDomainName` | (required) | The DNS name the browser extension, Stream Audio and the desktop capture app reach the transcriber on |
| `TranscriberCertificateArn` | (required) | An ACM certificate in `us-gov-west-1` for `TranscriberDomainName` |
| `VncDomainName` | (required) | The DNS name of the Virtual Participant live view |
| `VncCertificateArn` | (required) | An ACM certificate in `us-gov-west-1` for `VncDomainName` |
| `PublicIngressCidr` | `0.0.0.0/0` | The IPv4 range both load balancers accept HTTPS from; narrow it to your organisation's egress range where every user connects from there |

The load balancers use the `ELBSecurityPolicy-TLS13-1-2-FIPS-2023-04` TLS policy.
The REST API's existing `WAFAllowedIPv4Ranges` applies to the web UI as well,
since the same stage serves it, and so does `ApiEndpointVisibility`: with
`PRIVATE`, the web UI is reachable only through the execute-api VPC endpoints in
`ApiVpcEndpointIds`, as the API is (in a commercial Region CloudFront serves the
web UI whatever the API's visibility). The web UI's response headers are set
when the stage is deployed: after changing `TranscriberDomainName`,
`VncDomainName` or `AllowedEmbedOrigins` on an existing stack, deploy the REST
API's `prod` stage again (`aws apigateway create-deployment --rest-api-id <id>
--stage-name prod`) so the Content-Security-Policy names the new values.

## The authorization boundary

A GovCloud deployment keeps LMA's own data in the GovCloud account: transcripts,
recordings, summaries, knowledge bases and configuration stay in its DynamoDB
tables, S3 buckets and OpenSearch Serverless collections, and every Amazon
Bedrock call is made in `us-gov-west-1` through the `us-gov.` geography or
in-Region.

These integrations keep the defaults they have in a commercial Region, and each
one, when used, sends data to a service outside the AWS GovCloud (US) boundary.
Whether to use them is a decision for the operator's compliance program:

| Integration | What leaves the boundary | Off by |
|---|---|---|
| Virtual Participant joining Zoom, Microsoft Teams, Google Meet, Webex or Amazon Chime meetings | The participant's browser session with the meeting service (it joins as a guest) | Not launching a Virtual Participant |
| ElevenLabs voice assistant | Meeting audio sent to the assistant, and its replies | `VoiceAssistantProvider=none` (the default) |
| Simli avatar | The voice assistant's audio | Not configuring a Simli key |
| Tavily web search (meeting assistant) | The search queries the assistant makes | Not configuring a Tavily key |
| Azure Communication Services (Teams joins) | The Teams meeting join | Not configuring an ACS connection string |
| MCP servers an Admin installs | Whatever the server's tools are sent | Not installing them |
| The MCP Servers page's browse of the public MCP registry | The browser's request to `registry.modelcontextprotocol.io` | Not opening the page |

The container images and the build tools are fetched from public registries
(Amazon ECR Public, PyPI, npm, Node.js, GitHub) when the publish builds them, not
at deployment.

## Not yet verified

These need the first live GovCloud deployment:

- that the Amplify sign-in in the web UI and the token checks of LMA's
  authorizers work with GovCloud's Cognito endpoints as written (the
  Content-Security-Policy admits both `cognito-idp` and `cognito-idp-fips`);
- that the web UI loads under the `prod` stage path with every feature (the UI is
  built with `/prod/` as its base path for GovCloud; the chat frame,
  `runtime-config.json` and the downloads are addressed under it);
- that the OpenSearch Serverless knowledge bases create and ingest (the index is
  created by an inline function with signed requests, which waits for the data
  access policy to apply);
- the Amazon Bedrock model ids in `bedrock_inference_catalog.json`'s
  `us-gov-west-1` entry, which were written from the Amazon Bedrock model table
  and should be refreshed with `scripts/bedrock_inference_catalog.py --regions
  us-gov-west-1` using GovCloud credentials;
- Amazon Quick's GovCloud OAuth callback URL;
- the image builds in GovCloud CodeBuild (below).

## Testing in GitLab

The maintainers test GovCloud deployments with four manual jobs in the GitLab
pipeline (`.gitlab-ci.yml`, stage `govcloud`), modelled on the IDP accelerator's:

| Job | Runs | |
|---|---|---|
| `govcloud_publish` | when clicked | `lma publish --govcloud --image-builder remote` into `lma-govcloud-ci-artifacts-us-gov-west-1`, prefix `govcloud-ci/<pipeline>` |
| `govcloud_deploy` | after the publish | deploys `lma-main-govcloud.yaml` as a new stack `lma-gov-<pipeline>` |
| `govcloud_test` | after the deploy | `scripts/ci/govcloud_smoke.py`: the stack, the web UI on the stage path with its headers, the runtime configuration, a fixed 404, and no resource GovCloud lacks |
| `govcloud_teardown` | after the test, whatever its result | deletes the stack the state file names, only of the `lma-gov-<number>` shape |

They are separate jobs because a GovCloud runner's credentials last one hour and
cannot be refreshed. They are never a merge gate (`allow_failure`), never
scheduled, and are not created at all until the project variable
`GOVCLOUD_CI_ENABLED` is `true`.
`scripts/ci/govcloud_ci.py` runs each phase.

### Owner steps before the first run

1. **The role.** In the GovCloud account, use (or create) the deploy role the IDP
   accelerator's GovCloud jobs use, and add this GitLab project to its trust
   policy: the GovCloud runner fleet's jump role as principal, with
   `aws:PrincipalTag/GitLab:Group` and `aws:PrincipalTag/GitLab:Project`
   conditions naming this project (and `GitLab:User` to limit it to named
   people), allowing both `sts:AssumeRole` and `sts:TagSession`. The internal
   GovCloud runners page gives the jump role's ARN and the tag names. The role
   needs what an LMA deployment needs (CloudFormation, IAM, and the services in
   the stack), plus AWS CodeBuild, CloudWatch Logs and IAM on the remote image
   builder's project, log group and role (see
   [Deployment Artifacts](deployment-artifacts.md#building-the-images-without-docker)).
2. **The environment and the variables.** Make `govcloud` a protected
   environment (Settings → CI/CD → Protected environments) that requires an
   approval from someone on the GovCloud access list. `govcloud_publish`, the
   first job to use the GovCloud role, is a deployment to that environment, so it
   waits for the approval; the later jobs follow it and use `action: access`.
   Confirm on the first run that the publish job waits. Set
   `GOVCLOUD_CI_ENABLED` to `true` as an unscoped project variable (the jobs'
   `rules:` read it, before any environment-scoped variable is available). Scope
   every variable below to the `govcloud` environment: `GOVCLOUD_CI_ROLE_ARN` (the role's `arn:aws-us-gov:iam::` ARN;
   never committed, since it names an account), and `AWS_CREDS_TARGET_ROLE` with
   the same ARN (a project-level `AWS_CREDS_TARGET_ROLE` takes precedence over
   the job's own value otherwise). Then
   `GOVCLOUD_ADMIN_EMAIL`, `GOVCLOUD_TRANSCRIBER_DOMAIN`,
   `GOVCLOUD_TRANSCRIBER_CERTIFICATE_ARN`, `GOVCLOUD_VNC_DOMAIN` and
   `GOVCLOUD_VNC_CERTIFICATE_ARN`. For a test stack the certificates may be ACM
   imports of a test certificate; the smoke test does not use the DNS names.
3. **The access list.** The person who clicks `govcloud_publish` must be on the
   GovCloud access list; a project access token or a bot cannot start the jobs.
4. **Model access.** Enable the models listed above in the Amazon Bedrock console
   of the GovCloud account.
5. **The bucket.** `govcloud_publish` creates `lma-govcloud-ci-artifacts-us-gov-west-1`
   on its first run; set `GOVCLOUD_ARTIFACT_BUCKET_BASENAME` to use another.

### How the images are built

The GovCloud runner is unprivileged and has no Docker. Two ways are possible:

- **In the GovCloud account (what the jobs do).** `--image-builder remote` builds
  every image in an AWS CodeBuild project the publish creates in the publishing
  account: an x86_64 `LINUX_CONTAINER` environment running BuildKit, which
  cross-builds the arm64 Lambda images without emulation (GovCloud CodeBuild
  offers no ARM environments, and none is needed). It needs the CodeBuild project
  to reach Amazon ECR Public, PyPI, npm and GitHub over the internet, which a
  CodeBuild project outside a VPC can. Not yet run in GovCloud.
- **On a commercial runner, then copied (the fallback).** If the GovCloud
  CodeBuild project cannot reach the registries, build on a commercial privileged
  runner with `lma publish --govcloud`, which writes the images as an OCI layout
  under `.lma-publish/images/` with its image list, pass that directory to the
  GovCloud job as a job artifact or through a transfer bucket the GovCloud job may
  read (S3 buckets cannot be read across partitions), and upload it to the GovCloud
  artifacts bucket under `<prefix>/<version>/images/`. The GovCloud publish would
  then need an option to take those uploaded images instead of building its own,
  which does not exist yet. This path is a proposal, with no job and no option so
  far.

## For contributors

The transform's rules are in `lib/lma_sdk/lma_sdk/_core/govcloud/rules.py`: one
function per template, naming the resources it removes, rewrites and adds. A rule
that names a resource the template no longer has fails the transform, so a
template change that the rules need to follow is found by CI. The
`Check the AWS GovCloud (US) templates` step (`make check-govcloud-templates`,
`scripts/ci/check_govcloud_templates.py`) transforms the source templates and
lints them for `us-gov-west-1` on every pull request that changes a template or
the transform; `make check-govcloud-templates SUMMARY=1 OUT=<dir>` prints what it
changes in each template and keeps the result. Unit tests:
`lib/lma_sdk/tests/test_govcloud_transform.py`, `test_govcloud_publish.py`,
`lib/lma_cli_pkg/tests/test_govcloud_cli.py`, and
`lma-virtual-participant-stack/test/test_vnc_token_plugin.py` for the live view's
token check.
