---
title: "Choose How to Run LMA"
deployment: [cloud, local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Choose how to run LMA

There are two ways to run Live Meeting Assistant (LMA):

- **The cloud deployment**: a CloudFormation stack in your AWS account. This is the
  full product, for a team or an organisation: every feature, many users, and a web
  address people reach from anywhere. It has an AWS GovCloud (US) variant, a preview
  for `us-gov-west-1` built from the same templates, which replaces the services
  GovCloud does not offer (such as CloudFront and Lambda MicroVMs); see
  [Deploying in AWS GovCloud (US)](govcloud-deployment.md).
- **The local deployment**: LMA on your own computer, in Docker, for one person. You
  run one command (`make local-up`) and do not deploy a stack. Speech is transcribed on
  your computer, and the AI features use Amazon Bedrock with your own AWS credentials
  or an Amazon Bedrock API key.

Both run the same code from the same source tree: the web UI, the LMA API, the call
event processor, the meeting assistant and the summary, the MCP server and the
Virtual Participant are the same in each. What differs is what is around them: the
cloud deployment uses AWS services for sign-in, storage, streaming, scaling and the
features that need them, and the local deployment runs on one computer and leaves out
what needs AWS services other than Amazon Bedrock.

On the [documentation site](https://aws-samples.github.io/amazon-transcribe-live-meeting-assistant/),
the **Show the docs for** switch at the top of the sidebar lists only the pages for
the deployment you choose (**Cloud** or **Local**), or every page (**All**, the
default). Each page says under its title which deployments it applies to, and a page
for both says in an **In a local deployment** note where a local deployment differs.

## Contents

- [Who each one suits](#who-each-one-suits)
- [Prerequisites and cost](#prerequisites-and-cost)
- [Feature comparison](#feature-comparison)
- [Moving from local to cloud](#moving-from-local-to-cloud)

## Who each one suits

**Choose the cloud deployment** when more than one person will use LMA, when people
should reach it from their own computers and phones over HTTPS, when you need
features that use other AWS services (recording, translation, knowledge bases, the
voice assistant, Upload Audio, the Chrome extension and the desktop capture apps, the
EventBridge meeting events), or when you need the organisation's controls around it:
Amazon Cognito user management, AWS WAF, CloudWatch monitoring, retention limits and
stack updates. Start with [Prerequisites & Deployment](prerequisites-and-deployment.md);
for AWS GovCloud (US-West), see [Deploying in AWS GovCloud (US)](govcloud-deployment.md).

**Choose the local deployment** to try LMA without deploying anything, to use it by
yourself on your own computer, or to give AI agents on that computer (through LMA's
MCP server) your own meetings to work with. It has one user, is reachable only from
the computer it runs on, and keeps everything in Docker volumes there. Start with
[Local Deployment](local-deployment.md). To give it to many people, an IT team can
build it once and hand out a bundle that needs no clone of this repository and no
build: [Distributing the Local Deployment](local-deployment-distribution.md).

## Prerequisites and cost

| | Cloud deployment | Local deployment |
|---|---|---|
| What you need | An AWS account and a user or role that may create the stack's resources (IAM roles, VPC, ECS, Lambda, API Gateway, CloudFront, Cognito and the others in [Prerequisites & Deployment](prerequisites-and-deployment.md#aws-account-requirements)), and an email address for the first Admin user | Docker with the Compose plugin 2.24 or later, with at least 4 GB of memory and 10 GB of disk (6 GB of memory with the Virtual Participant), `git` and `make`, and AWS credentials that may call Amazon Bedrock's default models in one Region, or an [Amazon Bedrock API key](local-deployment.md#amazon-bedrock-api-key) in their place. Tested on Linux and macOS; Windows with WSL 2 has not been tested yet |
| Amazon Bedrock | The models the stack uses, available to the account in its Region | The two default models (summary and meeting assistant), which `make local-up` checks with two very small requests before it starts |
| Time to first meeting | About 35–40 minutes for the stack to deploy | About ten minutes for the first image build on a recent laptop; later starts take seconds |
| Where it runs | Your AWS account, in the Region you deploy to: the four Regions with one-click templates, or another you [publish to](developer-guide.md#building-and-publishing), or AWS GovCloud (US-West) as a preview | Your computer, `linux/amd64` or `linux/arm64` (Apple silicon included) |
| Fixed cost | About $10 a month for the transcriber service on AWS Fargate and VPC networking, plus a small amount for the CloudWatch alarms and dashboard | None in AWS: nothing is deployed to your account |
| Per meeting | Speech recognition (Amazon Transcribe or ASR MicroVMs), Amazon Bedrock tokens, the voice assistant, and the Virtual Participant's compute while it is in a meeting; each meeting's page shows an itemised [cost estimate](meeting-cost-estimate.md) | Amazon Bedrock tokens for the AI features, billed to the account of your credentials or key; Amazon Transcribe only if you choose it in place of the local speech engine. Speech recognition and the Virtual Participant run on your computer |

## Feature comparison

"Yes" means the feature works as the linked page describes. Where a feature works
differently in a local deployment, the notes say how; the full list of what a local
deployment leaves out is in
[Local Deployment › What it does not do](local-deployment.md#what-it-does-not-do).

### Running it

| Feature | Cloud | Local | Notes |
|---|---|---|---|
| Users | Many, with Admin, User and Participant roles ([User Management](user-management.md)) | One, `admin`, an Admin | Locally there is no user management, and no sharing of meetings between users |
| Sign-in | Amazon Cognito, with email invitations and password reset | A password generated on first start (`./lma-local password`), or one you set | |
| Web address | HTTPS through Amazon CloudFront, with an optional [custom domain](custom-domain.md) and AWS WAF | `http://127.0.0.1:8787`, on the computer it runs on only | To use a local deployment from another computer, forward its ports over SSH |
| AWS GovCloud (US) | A preview, `us-gov-west-1` only ([Deploying in AWS GovCloud (US)](govcloud-deployment.md)) | No | No GovCloud deployment has been run from the templates yet. GovCloud has no CloudFront or Lambda MicroVMs, so its web UI is served by the REST API, its transcriber and live view by load balancers on your own domain names, and every meeting uses Amazon Transcribe; the rows below describe a commercial Region |
| Configuration page | Yes ([Configuration Guide](configuration-guide.md)) | Yes | Locally, settings for features that are not available have no effect. A local deployment starts with live guidance and whiteboards on for new meetings, recording off and meeting consent in Notify mode |
| Updates | CloudFormation stack updates ([Stack Updates & Upgrades](stack-updates-and-upgrades.md)) | `git pull`, then `make local-up`, which rebuilds what changed | |
| Monitoring | CloudWatch dashboard, alarms and logs ([Monitoring & Alerting](monitoring.md)) | `./lma-local status` and `./lma-local logs` | |

### Capturing meetings

| Feature | Cloud | Local | Notes |
|---|---|---|---|
| [Stream Audio/Video](stream-audio.md) from the browser | Yes | Yes | Locally the screen video is not recorded |
| [Virtual Participant](virtual-participant.md) | Yes: Zoom, Microsoft Teams, Amazon Chime, Webex and Google Meet, many at once | Yes: tested with Zoom, Teams and Google Meet; one meeting at a time unless you set `LMA_LOCAL_VP_SLOTS` | Locally the VP joins as a guest with its browser. There is no live view of its screen, no voice assistant or avatar, no video recording, no stored Zoom account and no Zoom Meeting SDK join; it works with the local speech engine only. See [Local Deployment › Its limits](local-deployment.md#its-limits) |
| [Upload Audio](upload-audio.md) | Yes | No | |
| [Chrome extension](browser-extension.md) | Yes | No | |
| [Desktop Capture App](desktop-capture-app.md) | Yes | No | |
| [WebSocket streaming API](websocket-streaming-api.md) | Yes | Yes | Locally the transcriber is on `127.0.0.1:8081` and takes the local deployment's sign-in tokens |
| [Embeddable components](embeddable-components.md) | Yes | No | |

### Transcription

| Feature | Cloud | Local | Notes |
|---|---|---|---|
| Speech engine | Amazon Transcribe by default; [ASR MicroVMs](microvm-asr.md) per meeting source where AWS Lambda MicroVMs are available | LMA's own speech recognition server on your computer by default; Amazon Transcribe if you set `LMA_LOCAL_SPEECH=transcribe` | The local engine is the server the ASR MicroVMs run, as an ordinary container. Its default model bundle transcribes English only |
| Separate speakers in one channel | Yes | Yes, when **Identify separate speakers** is ticked on the Stream Audio page | |
| Live translation (Amazon Translate) | Yes ([Transcription & Translation](transcription-and-translation.md)) | No | |
| Sentiment analysis (Amazon Comprehend) | Yes | No | |
| [Voice enrollment](voice-enrollment.md) | Yes (beta) | No | |
| Audio and video recording, and playback | Yes | No | |

### AI features

| Feature | Cloud | Local | Notes |
|---|---|---|---|
| [Meeting assistant](meeting-assistant.md): chat panel and wake phrase | Yes | Yes | Amazon Bedrock, with your credentials or API key locally |
| Assistant tools: document search and meeting history (Amazon Bedrock Knowledge Bases), web search | When configured | No | |
| Bedrock Guardrails for the assistant | When configured | No | |
| Files attached to the assistant chat | Yes | No | Attachments are uploaded to Amazon S3, which a local deployment does not provide |
| [External MCP servers](mcp-servers.md) for the assistant | Yes | No | |
| [AWS context](aws-context.md) for the assistant | When configured | No | |
| [Transcript summary](transcript-summarization.md) | Yes | Yes | |
| Speaker naming | Yes | Yes | |
| [Agenda](meeting-agenda.md) | Yes | Yes | |
| [Live guidance](live-guidance.md) | Yes | Yes, on for new meetings | Locally its fact checks and lookups stay off, because they research with the knowledge base and web search tools |
| [Whiteboards](meeting-whiteboards.md) | Yes | Yes, on for new meetings | |
| [Skills](meeting-assistant-skills.md) and [playbooks](meeting-playbooks.md) | Yes | Yes | The same function, keeping its data in the tables; the local deployment's tests do not cover it yet |
| [Voice assistant](voice-assistant.md) and [avatar](simli-avatar-setup.md) | Yes | No | |

### Integration

| Feature | Cloud | Local | Notes |
|---|---|---|---|
| LMA's [MCP server](mcp-servers.md) for your AI agents | Yes, with API keys and OAuth | Yes, with API keys, at `http://127.0.0.1:8787/mcp` | Locally there is no OAuth endpoint and only `POST` requests are answered. See [Local Deployment › MCP server](local-deployment.md#mcp-server) |
| [LMA API](api-and-realtime.md): REST and realtime WebSocket | Yes | Yes, on the web UI's port | |
| [Meeting export](meeting-export.md) | Yes | No | The export is written to Amazon S3 and downloaded from a link to it |
| [Meeting lifecycle events](meeting-events.md) (Amazon EventBridge), [Lambda hook functions](lambda-hook-functions.md) and follow-up schedules | Yes | No | |

### Privacy and data

| Feature | Cloud | Local | Notes |
|---|---|---|---|
| [Meeting consent](meeting-consent.md) | Yes; off until you choose a mode | Yes; on, in Notify mode | Locally the evidence screenshots the Virtual Participant takes are kept, and those sent by Stream Audio/Video are not |
| Retention of meeting records and transcripts | Yes: DynamoDB time to live, with limits set by stack parameters ([Privacy and Data Handling](privacy-and-data-handling.md#retention-controls)) | The tables have the same time-to-live attributes | Whether DynamoDB Local removes expired items, and when, has not been verified. `./lma-local reset` deletes everything |
| [Transcript and recording deletion after the summary](transcript-deletion.md) | Yes | No | The deletion function is not part of a local deployment |
| Where meeting content is kept | In your AWS account: DynamoDB, Amazon S3 and the services the features use | In Docker volumes on your computer; transcript text and prompts go to Amazon Bedrock in your account for the AI features | |

## Moving from local to cloud

A local deployment and a stack do not share anything, and nothing is copied from one
to the other: there is no tool that moves meetings or settings between them. To move
to the cloud deployment, deploy a stack as
[Prerequisites & Deployment](prerequisites-and-deployment.md) describes; you can keep
the local deployment running beside it.

What carries over:

- **Your AWS account and Amazon Bedrock access.** The stack uses the same default
  models; deploy it in a Region where your account can use them.
- **How LMA works.** The web UI, the meeting page, the assistant, the summary,
  whiteboards, consent and the Virtual Participant behave the same, and the
  documentation for them applies to both.
- **Your MCP clients**, with two changes: the stack's MCP URL (shown on its **MCP
  Servers** page, **Hosted MCP Access** tab) in place of `http://127.0.0.1:8787/mcp`,
  and a new API key generated on the stack. A local key does not work on a stack.

What does not carry over:

- **Meetings**: transcripts, summaries, agendas, whiteboards, notifications and
  consent records stay in the local deployment's Docker volumes. They are deleted only
  when you run `./lma-local reset`, so keep the local deployment's data for as long as
  you need those records.
- **Settings** you changed on the **Configuration** page. Make the same changes on the
  stack's Configuration page. The stack starts from the shipped defaults, which differ
  from a local deployment's: on a stack, recording is on, live guidance and
  whiteboards are off for new meetings until you turn them on, and meeting consent is
  off until you choose a mode.
- **The user and its password.** The stack's first Admin is the email address you give
  when you deploy it; add other users on its **User Management** page.
