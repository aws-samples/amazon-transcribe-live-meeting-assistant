---
title: "Stack Updates & Upgrades"
deployment: [cloud]
---

# Stack Updates & Upgrades

## Table of Contents

- [Overview](#overview)
- [Update Steps](#update-steps)
  - [If an Update Rolls Back](#if-an-update-rolls-back)
- [Template URLs by Region](#template-urls-by-region)
- [Building from Source](#building-from-source)
- [What Is Preserved Across Updates](#what-is-preserved-across-updates)
- [What May Change](#what-may-change)
- [Data Retention On Stack Deletion](#data-retention-on-stack-deletion)
- [Version Migration Notes](#version-migration-notes)
  - [Upgrading from 0.4.x](#upgrading-from-04x)
  - [v0.4.2](#v042)
  - [v0.4.1](#v041)
  - [v0.4.0](#v040)
  - [v0.3.0](#v030)
  - [v0.2.0](#v020)
- [Related Documentation](#related-documentation)

## Overview

This guide covers how to update an existing LMA stack to a new version or change its configuration. Stack updates allow you to adopt new features, apply bug fixes, and adjust parameters without deleting and recreating the stack.

## Update Steps

### Using LMA CLI (Recommended)

The simplest way to update your stack:

```bash
# Update from the latest published template for your region
lma-cli deploy --stack-name LMA --wait

# Or update from local code changes
lma-cli deploy --stack-name LMA --from-code . --wait
```

The CLI auto-selects the correct template for your region and streams deployment events in real-time.

### Using AWS Console

1. Log into the AWS Console.
2. Navigate to **CloudFormation** and select your LMA stack.
3. Choose **Update** and then **Replace current template**.
4. Enter the template URL for your region (see table below).
5. Review and adjust parameters as needed.
6. Click **Next** twice, check the IAM acknowledgement boxes, and click **Update stack**.

### If an Update Rolls Back

Find the first failure in the Events tab of the nested stack that failed. Two failures have a known remedy:

- The ASR MicroVM stack reports that the MicroVM terminated before it started: run the same update again once the stack is in `UPDATE_ROLLBACK_COMPLETE`. See [Update Rolls Back With "MicroVM terminated before it started"](troubleshooting.md#update-rolls-back-with-microvm-terminated-before-it-started).
- The retry itself fails at once with `NAME_CONFLICT_VALIDATION` on a log group: delete the log group it names and run the update again. See [Update Fails Because a Log Group Already Exists](troubleshooting.md#update-fails-because-a-log-group-already-exists).

## Template URLs by Region

| Region | Template URL |
|--------|-------------|
| US East (N. Virginia) | `https://s3.us-east-1.amazonaws.com/aws-ml-blog-us-east-1/artifacts/lma/lma-main.yaml` |
| US West (Oregon) | `https://s3.us-west-2.amazonaws.com/aws-ml-blog-us-west-2/artifacts/lma/lma-main.yaml` |
| Asia Pacific (Tokyo) | `https://s3.ap-northeast-1.amazonaws.com/aws-bigdata-blog-replica-ap-northeast-1/artifacts/lma/lma-main.yaml` |
| Europe (Ireland) | `https://s3.eu-west-1.amazonaws.com/aws-bigdata-blog-replica-eu-west-1/artifacts/lma/lma-main.yaml` |

## Building from Source

If you are building from source, use `lma-cli deploy --from-code .` to build and deploy in one step, or use `lma-cli publish` to build first and then deploy with the resulting template URL.

```bash
# Build and deploy in one step
lma-cli deploy --stack-name LMA --from-code . --wait

# Or publish first, then deploy separately
lma-cli publish --source-dir . --region us-east-1
lma-cli deploy --stack-name LMA --template-url <url-from-publish-output> --wait
```

The legacy `publish.sh` script is also still available — use its template URL output with `lma-cli deploy --template-url <url>`.

## What Is Preserved Across Updates

The following data and configuration are preserved when you update or upgrade your stack:

- **Custom prompt templates** stored in DynamoDB
- **User data** including meetings, transcripts, and recordings
- **Cognito user accounts** (v0.2.0 and later)
- **Installed MCP servers**

## What May Change

The following may be modified during an update:

- Default prompt templates
- Infrastructure resources (Lambda functions, ECS tasks, etc.)
- Lambda function code

## Data Retention On Stack Deletion

The `EnableDataRetentionOnDelete` parameter (default `true`) decides what happens
to the resources that hold durable data when the stack itself is deleted. With it
set to `true`, deleting the stack leaves the following behind in your account
rather than removing them; the resources it deliberately does not cover are listed
after the table.

| Resource | Stack | Contents |
|----------|-------|----------|
| `EventSourcingTable` | AI stack | Meetings, transcripts and summaries |
| `VirtualParticipantTable` | AI stack | Virtual participant records and schedules |
| `MCPServersTable` | AI stack | Installed MCP server configurations |
| `MCPApiKeysTable` | AI stack | Hashed per-user MCP API keys |
| `OAuthStateTable` | AI stack | In-flight OAuth authorization state |
| `VPTaskRegistry` | AI stack | Virtual participant task registry |
| `DomSelectorCache` | AI stack | Cached meeting-platform UI selectors |
| `VPProfilesBucket` | AI stack | Virtual participant browser profiles |
| `CallEventProcessorDiscardedRecordsQueue` | AI stack | Transcript records the pipeline did not apply, awaiting triage |
| `RecordingsBucket` | Main stack | Meeting audio and video recordings, and transcript files |
| `LoggingBucket` | Main stack | S3 server access logs and the CloudFront distributions' access logs |
| `CustomerManagedEncryptionKey` | Main stack | The KMS key every other retained resource is encrypted with |
| `UserPool` | Cognito stack | User accounts and group memberships |
| `IdentityPool` | Cognito stack | Identity pool and the identity ids issued from it |
| `ConfigurationTable` | AI stack | Runtime configuration edited from the web UI: the deployment baseline, the profiles holding an administrator's edits, and the pointer naming the active one. See [Unified Configuration Store](configuration-store.md) |
| `LLMPromptTemplateTable` | LLM template stack | The troubleshooting agent's system prompt, which it reads from here; and the summary prompt templates as they were stored before `ConfigurationTable`. Still written by its own stack so a deployment can be rolled back, and read by the configuration seeder when `Config#custom` is absent. Note that a prompt edit saved after the upgrade lives only in `ConfigurationTable`, so a rollback reverts to the prompts as they were before it |
| `ChatButtonConfigTable` | Chat button stack | The chat button definitions as they were stored before `ConfigurationTable`. Still written by its own stack so a deployment can be rolled back, and read by the configuration seeder while `Config#custom` holds no chat buttons. A button saved after the upgrade lives only in `ConfigurationTable`, so a rollback reverts to the buttons as they were before it |
| `NovaSonicConfigTable` | Nova Sonic stack | The voice assistant's prompt and model settings as they were stored before `ConfigurationTable`. Still written by its own stack so a deployment can be rolled back, read by the configuration seeder while `Config#custom` holds no Nova Sonic settings, and read by the Virtual Participant only when `ConfigurationTable` cannot be read or holds no shipped Nova Sonic settings. A setting saved after the upgrade lives only in `ConfigurationTable`, so a rollback reverts to the settings as they were before it |
| `AsrConfigTable` | ASR MicroVM stack | The three Transcription Engine switches as they were stored before `ConfigurationTable`. Read by the configuration seeder while `Config#custom` holds no ASR switches, and by the WebSocket transcriber only when `ConfigurationTable` cannot be read or holds no shipped ASR switches. A switch saved after the upgrade lives only in `ConfigurationTable`, so a rollback reverts to the switches as they were before it |
| `S3VectorBucket`, `S3VectorIndex` | Bedrock KB stack | Knowledge base vector store and its embeddings |

`CustomerManagedEncryptionKey` matters more than it looks: without the key, the
retained tables and buckets cannot be read. Keep it for as long as you keep
anything encrypted with it.

Retained resources continue to incur storage charges and must be removed by hand
when you no longer need them — see [Cleanup](cleanup.md). Set
`EnableDataRetentionOnDelete` to `false` if you would rather a stack deletion
remove everything.

### What the parameter does not cover

The parameter governs everything that holds durable user data. These resources are
deleted with the stack either way, deliberately:

| Resource | Stack | Why it is not retained |
|----------|-------|------------------------|
| `WebAppBucket` | AI stack | Build artifacts a redeployment regenerates; emptied on deletion regardless of this parameter |
| `MCPServerExternalAppClient` | AI stack | Configuration rather than data; recreated by a redeployment |
| `AsrImageSourceBucket` | ASR MicroVM stack | Per-stack build context for the MicroVM image, rebuilt from the repository on the next deployment |
| `CustomHeaderNameSecret`, `CustomHeaderValueSecret` | Transcriber stack | CloudFront origin-verification secrets, regenerated per deployment; retaining them would leave Secrets Manager entries that a new stack cannot use |

One consequence to be aware of when deleting a stack: `AsrImageSourceBucket` has
versioning enabled and, unlike `WebAppBucket`, no custom resource that empties it
first, so a stack deletion can fail on a non-empty bucket. Empty it by hand and
retry the deletion if that happens.

The retention setting is stored as a CloudFormation resource attribute, so
changing the parameter on an existing stack only takes effect once the stack
update that carries it has completed.

## Version Migration Notes

### Upgrading from 0.4.x

This section is for the first release after 0.4.2. In that release the LMA API
moves from AWS AppSync to an Amazon API Gateway REST API (`ApiBaseUrl`) and a
realtime WebSocket API (`RealtimeUrl`), and the stack no longer deploys AppSync.
The update is in place, and no data needs migrating: the meetings, the
configuration and the users stay as they are. CloudFormation creates the new
APIs first and deletes the AppSync resources only in the update's cleanup
phase, so an update that fails before then rolls back to the working AppSync
API.

**Before you upgrade**

- **Upgrade with no meetings in progress.** A Virtual Participant or an audio
  stream started before the update keeps sending its status and transcript
  updates to AppSync, and those updates are lost once the update deletes it.
  Meetings started after the update use the new APIs.
- If you plan to set `ApiEndpointVisibility` to `PRIVATE`, or
  `ApiAllowedIPv4Ranges` to anything other than `0.0.0.0/0`, those settings
  decide where the web UI and the capture clients work. See
  [Private endpoints and AWS WAF](api-and-realtime.md#private-endpoints-and-aws-waf).
- **With `UseExistingVPC`, check that the private subnets reach the AWS Lambda
  API**, through a NAT gateway or a `lambda` interface VPC endpoint whose policy
  allows the invocations. The WebSocket transcriber and the Virtual Participant
  reach the LMA API by invoking their backend API functions. LMA's own VPC has
  NAT gateways. See
  [Backends that run inside the VPC](api-and-realtime.md#backends-that-run-inside-the-vpc).

**After you upgrade**

1. **Download the browser extension and the Desktop Capture App again** from
   the web UI. Copies downloaded before the update still capture new meetings,
   but cannot continue an existing meeting, because the endpoint they use for
   that is gone.
2. **Move your own scripts and tools off AppSync.** Anything that calls the
   AppSync GraphQL endpoint (the removed `AppSyncGraphQLUrl` output) or the
   AppSync Events API must call the REST API instead: `POST <ApiBaseUrl>/op/<field>`
   with a user's ID token, or `POST <ApiBaseUrl>/iam/op/<field>` signed with
   SigV4 for `execute-api`, with `{"arguments": {...}}` as the body. The
   operation names and arguments are unchanged. Use the LMA SDK and `lma` CLI
   of this release; earlier versions call AppSync. See
   [LMA API: REST and Realtime WebSocket](api-and-realtime.md). IAM policies
   that granted `appsync:GraphQL` on the API need `execute-api:Invoke` on
   `…/prod/POST/iam/op/<field>` instead.
3. **Remove the deprecated parameters** from your parameter files when
   convenient: `EnableAppSyncApiCache`, `AppSyncApiCacheInstanceType` and
   `AppSyncFieldLogLevel` are still accepted and have no effect. A later release
   removes them.
4. **Delete the GraphQL API's log group** if you do not need its history. AppSync
   created it, so the stack does not own it and the update leaves it in place.
   Nothing new is written to it. Once the update has reached `UPDATE_COMPLETE`,
   find and delete it. The API id is the `AppSyncApiId` output the stack had
   before the update; if you no longer have it, list the AppSync log groups and
   pick the one whose id no longer exists in `aws appsync list-graphql-apis`:

   ```bash
   aws logs describe-log-groups --log-group-name-prefix /aws/appsync/apis/ \
     --query 'logGroups[].logGroupName' --output text
   aws logs delete-log-group --log-group-name /aws/appsync/apis/<AppSyncApiId>
   ```

   Entries in it expire under the retention it already had if you leave it.

The update also replaces the `appsync-5xx-errors` alarm with `api-5xx-errors`
and `backend-api-server-errors` (the transcriber's and the Virtual Participant's
requests), and the dashboard's GraphQL API widget with REST API and WebSocket
API widgets.
The `AppSyncGraphQLUrl`, `AppSyncApiId` and `AppSyncEventApi*` outputs are
removed; read `ApiBaseUrl` and `RealtimeUrl`.

### v0.4.2

**API clients of Upload Audio read the meeting ID from the answer.**
`createUploadMeeting` makes each uploaded meeting's ID itself and returns it as
`callId`; a `callId` sent in the request is not used. A client that set its own
`callId` and then looked the meeting up by it should read `callId` from the
mutation's answer instead. The Upload Audio page already does. See
[Upload Audio](upload-audio.md).

### v0.4.1

**Update the stack, then reload every browser tab that had the web UI open.**
Several 0.4.1 features apply only after a stack update (see
[Update Steps](#update-steps)), including the WebSocket transcriber's
authentication. The template and the web UI change in the same update, and no
data needs migrating. Until a tab open from before the update is reloaded:

- it may report "Not Authorized";
- **Create** on the Virtual Participant page does not start Virtual Participants;
- recordings do not play.

The browser extension and the Desktop Capture App pick up the new roles when
their tokens next refresh, within an hour; signing out and in again applies the
change at once.

**WebSocket clients send a user-pool access token on every connection.** Every
request to the WebSocket transcriber, the WebSocket upgrade included, needs a
valid access token of the LMA Cognito user pool; only `GET /health/check` and
CORS preflights are answered without one. A client that connects without a valid
access token is refused with HTTP 401:

- Sign the client in to the LMA user pool and send its access token as the
  `authorization` query parameter (or the `authorization` header), prefixed with
  `Bearer `. See [Authentication](websocket-streaming-api.md#4-authentication).
- Use a current token for each connection, reconnects included. The transcriber
  verifies the connection's token again when it receives a START, and accepts the
  START only while the token is valid and names the user the connection was opened
  as; otherwise it answers with a `CONSENT_STATE` frame with code
  `CALLER_NOT_VERIFIED` and closes the connection. Reconnect with a fresh access
  token.
- A meeting started over the transcriber is owned by the signed-in user. A START
  whose `callId` names a meeting that already exists is accepted from that
  meeting's owner or an Admin; any other is answered with code `MEETING_NOT_OWNED`.
  A client that names its meetings itself and sees `MEETING_NOT_OWNED` should
  start the meeting under another name. See
  [Who may start a meeting, or add to one](websocket-streaming-api.md#who-may-start-a-meeting-or-add-to-one).

**The transcriber limits HTTP requests per client address.** Each client address
may make up to 300 HTTP requests a minute, WebSocket upgrade attempts included; a
request over that is answered with HTTP 429. Messages on an open connection and
the health check are not counted, so the limit affects only how often a client
connects or reconnects. The limit is the `REQUEST_RATE_LIMIT_PER_MINUTE`
environment variable of the transcriber's container. See
[Request Rate Limit](websocket-streaming-api.md#request-rate-limit).

**Customized clients that used the web UI's identity-pool credentials move to the
GraphQL API.** The identity-pool role (`CognitoAuthorizedRole`) now grants no
Amazon S3, AWS KMS or AWS Step Functions access.

- A client that read recordings with those credentials calls
  `getMeetingRecordingLinks`, which returns links signed for 15 minutes after
  checking that the user can open the meeting. Recording files and the links
  stored on meeting records are unchanged. See
  [Recording Playback](user-based-access-control.md#recording-playback).
- A client that started the Virtual Participant launch state machine calls
  `createVirtualParticipant` and then `startVirtualParticipant`. The SDK, the CLI
  (`lma vp create`) and the meeting assistant's tools launch with their own AWS
  credentials and are unchanged, and Virtual Participants scheduled before the
  update launch at their time as before. See
  [How a Virtual Participant is launched](virtual-participant.md#how-a-virtual-participant-is-launched).

**Other changes that can need action.** An unmodified deployment needs none of
these; check each one that applies to yours.

- **MCP Server client secret.** On a stack with `EnableMCP=true`, the secret is no
  longer a stack output. A script that read the `MCPServerClientSecret` output
  runs the AWS CLI command in the `MCPServerClientSecretCommand` output instead
  (it needs `cognito-idp:DescribeUserPoolClient`). Integrations already set up
  with the secret keep working. See
  [Amazon Quick Suite MCP setup](amazon-quick-mcp-setup.md#step-1-gather-lma-mcp-server-configuration).
- **Customized web UI that uses another origin.** The web UI's
  Content-Security-Policy names only the origins the web UI uses. If you have
  customized the web UI to load anything from, or call, another origin, add that
  origin to `SecurityHeadersPolicy` in `lma-ai-stack/deployment/lma-ai-stack.yaml`
  before you update; the browser refuses an origin the policy does not name, and
  the refusal shows only in its developer console. See
  [Response headers](infrastructure-and-security.md#response-headers).
- **Pages that send messages to an embed.** Every embed accepts `postMessage`
  messages only from the origins in its `allowedOrigins` query parameter, or from
  LMA's own origin when the parameter is absent. A page on another origin passes
  its own origin in `allowedOrigins`. To show embeds in iframes on your own
  origins, list them in the new `AllowedEmbedOrigins` stack parameter. See
  [Allowing your application to frame LMA](embeddable-components.md#allowing-your-application-to-frame-lma).
- **MCP clients.** In the answers of `schedule_meeting`, `start_meeting_now` and
  `get_virtual_participant_status`, `meetingId` is now the LMA meeting, and the
  meeting platform's ID or join link is returned as `platformMeetingId`; a client
  that read the platform's ID from `meetingId` reads `platformMeetingId`.
  `get_meeting_transcript` with `format: json` returns
  `{segments, nextToken, meetingStatus}`: call it again with `nextToken` until it
  is `null`, or use `format: text` for the whole transcript in one answer. See
  [MCP Tools Reference › Conventions](mcp-tools-reference.md#conventions) and
  [get_meeting_transcript](mcp-tools-reference.md#get_meeting_transcript).
- **Start-of-call Lambda hook.** A hook set with
  `StartOfCallLambdaHookFunctionArn` is invoked again for each continued session
  of a meeting a Virtual Participant continues (**Join again › Continue meeting**),
  with the same CallId and a `SessionNumber` in its payload. A
  hook that assumes one invocation per meeting checks `SessionNumber`. See
  [Join again](virtual-participant.md#join-again).
- **Virtual Participant video with `EnableVideoRecording=false`.** The parameter
  now applies to every Virtual Participant launch, so with `false` no Virtual
  Participant records video, including one whose launch asked for it. A
  deployment that wants Virtual Participant video sets it to `true`. See
  [Meeting Video Recording](virtual-participant.md#meeting-video-recording).
- **Screen video from streaming clients.** The new setting **Meeting Recording ›
  Record screen video from streaming clients** governs screen video from the
  Stream Audio/Video page, the browser extension and the Desktop Capture App. It
  is on by default and off in the Team-hosted (external meetings), Regulated –
  consent required and Regulated – notify presets. A deployment started with one
  of those presets through `ConfigurationPreset`, or using one of their Managed
  profiles, turns the setting on if it wants that screen video. A Custom profile
  made from one of those presets before this release reads the new default, on:
  turn the setting off in that profile if screen video from streaming clients is
  not wanted. See [Screen Video](websocket-streaming-api.md#616-screen-video) and
  [Optional: record screen video](desktop-capture-app.md#optional-record-screen-video).
- **Applying a preset resets the meeting assistant's Participant use.** Applying
  Standard, Internal meetings – notify participants or either Regulated preset
  now also puts **Meeting Assistant › Participant use** (released in 0.4.0 as
  **In-meeting requests**) back to Current meeting only, and sets the related
  meeting assistant and summary settings. A deployment that chose Unrestricted
  or Selected tools and then applies one of these presets chooses it again. See
  [Configuration presets](configuration-guide.md#configuration-presets).
- **Meeting chat commands and consent replies.** Virtual Participants act only on
  meeting chat messages sent to everyone; a chat command, an `LMA ask` question or
  a consent reply sent privately is not acted on. Tell meeting participants to
  send them to everyone. See
  [Only messages sent to everyone](virtual-participant.md#only-messages-sent-to-everyone)
  and [Replies in the chat](meeting-consent.md#replies-in-the-chat).
- **Download the Desktop Capture App and the browser extension again** after the
  update to get their new features, such as continuing an existing meeting; the
  Desktop Capture App's option needs a copy downloaded from a stack at this
  release or later. See
  [Continue an existing meeting](desktop-capture-app.md#continue-an-existing-meeting)
  and [Browser Extension](browser-extension.md#download-and-unzip-the-extension).

### v0.4.0

**Stack parameters that were defaults of runtime settings are removed.** 0.4.0
drops the 24 such parameters v0.3.10 had, among them the Amazon Bedrock model ids, the Amazon Transcribe
language and redaction options, `EnableAudioRecording`, the wake phrase, the voice
assistant settings and `MeetingInactivityTimeoutInMinutes`. Each is now only a
setting on the Configuration page, with a shipped default; the full list is in
[Settings that were stack parameters before 0.4.0](configuration-guide.md#settings-that-were-stack-parameters-before-040).
This is a clean break:

- **The values those parameters held are not carried across.** After the update,
  a deployment upgraded from v0.3.10 uses the shipped default for every one of
  these settings, since no released version had them on a Configuration page. Check these four first, because they change
  what is captured: `IsContentRedactionEnabled=true` becomes redaction **off**,
  `EnableAudioRecording=false` becomes recording **on**,
  `MeetingInactivityTimeoutInMinutes=0` becomes a reaper that ends meetings after
  240 minutes without speech, and a voice assistant provider becomes `none`. To keep values you had set with the
  parameters, note them before you update (the stack's **Parameters** tab in the
  CloudFormation console), then either create a Custom profile with them and
  activate it, or write them into a configuration file and deploy with the new
  `CustomConfigPath` parameter, which makes them the deployment default; see
  [Choosing the default configuration at deploy time](configuration-store.md#choosing-the-default-configuration-at-deploy-time).
- **Remove the parameters from deploy commands and pipelines.** CloudFormation
  refuses an update that names a parameter the template does not declare.
  `lma deploy` leaves them out on its own.
- **Enable the shipped default models first, or turn model validation off.**
  With the default `ModelValidation=true`, the update to 0.4.0 checks access to
  `global.anthropic.claude-sonnet-5-5`, `global.anthropic.claude-haiku-5-5` and
  `global.anthropic.claude-haiku-4-5-20251001-v1:0`, the shipped defaults of the
  Amazon Bedrock Models section, and to the knowledge base embedding model
  `amazon.titan-embed-text-v2:0` (which v0.3.10 already checked), and fails if
  the account cannot invoke them. Enable all four in the Amazon Bedrock console
  before updating, or set
  `ModelValidation=false` for a deployment that uses other models.
- **The inactive-meeting reaper is always deployed.** A timeout of 0 on the
  Configuration page makes it end nothing.

**Configuration profiles work like IDP's.** The Configuration page lists the
deployment's profiles, one of them active. A deployment runs on its Managed
`default` profile, which every update rewrites with the release's defaults,
until an Admin creates and activates a Custom profile. On upgrade from v0.3.10,
the settings carried across from the previous tables (summary prompts, Nova
Sonic settings, chat buttons, Transcription Engine switches) form a Custom
profile, which stays active; a deployment with nothing to carry across runs on
the default profile. The pages that edit one setting outside the Configuration
page save into the active profile, and refuse while a Managed one is active. See
[Configuration profiles](configuration-guide.md#configuration-profiles).

Every Lambda function, MicroVM and CodeBuild project in the deployment now logs
to a log group the stack declares, with the retention set by
`CloudWatchLogsExpirationInDays` and the deployment's customer-managed key. That
includes the two Bedrock Knowledge Base stacks, whose functions had no declared
group at all and so logged to implicit ones. Nothing breaks on upgrade, but six
things are worth knowing before you click **Update**.

**The MicroVM log groups are renamed, and a deployment using MicroVM compute
rebuilds its image.** CloudFormation cannot take ownership of a log group that
already exists, so these two could not be declared under the names the service
had already created:

| Logs written before this upgrade | Logs written after |
|---|---|
| `/aws/lambda-microvms/<stack>-vp` | `/aws/lambda-microvms/<stack>-vp-logs` |
| `/aws/lambda-microvms/<stack>-asr` | `/aws/lambda-microvms/<stack>-asr-logs` |

The new groups receive both the image build output and the output of every
MicroVM — each Virtual Participant and each ASR session — launched after the
upgrade. A MicroVM that was already running when you upgraded keeps logging to
the old group until it ends, and so does one launched during the update before
its launcher function was updated. CloudFormation updates each launcher only
after that stack's image rebuild finishes, so most launches during an update
still go to the old group.

Changing where a MicroVM image logs is an image update, so the Virtual
Participant image (roughly 8–10 minutes) and the ASR image (longer — it
re-downloads the model bundle) are rebuilt as part of this upgrade. **The ASR
rebuild depends on an external model host being reachable at upgrade time.** If
that download fails all five of its retries, the image build fails and the
nested ASR stack rolls back — and because the rollback has to put the old log
group name back, it is itself another update that may rebuild against the same
unreachable host. If that leaves the nested stack in `UPDATE_ROLLBACK_FAILED`,
run `aws cloudformation continue-update-rollback` on it and retry the upgrade
later. Deployments not using MicroVM compute are unaffected.

**CodeBuild build output moves to `/<stack>/codebuild/<project>`.** The six
build projects (the web UI, the MCP server layer, the WebSocket transcriber and
Virtual Participant images, and the browser extension and desktop capture app
packages) previously wrote to `/aws/codebuild/<project>`, which CodeBuild creates
on the first build. The new groups sit under the same `/<stack>/` prefix as the
Lambda groups, so `lma logs` lists them, and each one is deleted with the stack
that owns it. Output from builds that ran before the upgrade stays in the old
groups. The builds the upgrade itself runs start only after their project has
been updated, so they already write to the new groups.

**Nothing is migrated, and the old groups are left behind.** Logs already in the
implicit `/aws/lambda/<function-name>` groups, in the two MicroVM groups and in
the `/aws/codebuild/<project>` groups above, stay exactly where they are.
CloudFormation does not own them, this upgrade does not delete them, and they
still have no expiry — so they are permanent leftovers until you delete them.
See [Cleanup](cleanup.md) for the prefixes to sweep.

**VPC Flow Log retention now follows your setting.** The VPC stack applied its
own 14-day default whatever `CloudWatchLogsExpirationInDays` was set to at the
top level, because the parameter was never passed down to it. If your top-level
value is higher than 14 — the default is 90 — your VPC Flow Logs will start
retaining for longer, and costing more, after this upgrade. Lower it on the VPC
stack's behalf by lowering the top-level parameter if that is not what you want.

**Two log groups are removed if the feature they belong to is currently off.**
`BedrockSummaryLambdaLogGroup` and `CognitoUserPoolEmailDomainVerifyFunctionLogGroup`
now exist only when the function that writes to them exists. If your deployment
has the Bedrock summariser or the sign-up email domain restriction switched
**off**, the corresponding group is deleted by this upgrade — along with anything
it still holds from a period when the feature was on. Export what you need from
those two before upgrading. The alternative was leaving an unowned group behind
to block its own re-creation when the feature is switched back on. The PCA
integration's log group is removed with the integration itself; see the next
paragraph.

**The call analytics features inherited from Live Call Analytics are removed.**
LMA no longer has the Post-Call Analytics (PCA) integration, the Amazon
Transcribe Call Analytics streaming mode and its post-call output, call
categories and their alerts, or "issues detected". What this means on upgrade:

- The WebSocket transcriber stack no longer has the `CallAnalyticsPrefix`,
  `TranscribeApiMode`, `PcaS3BucketName`, `PcaTranscriptsPrefix`,
  `PcaPlaybackAudioFilePrefix`, `PcaWebAppURL` and `PcaWebAppCallPathPrefix`
  parameters. The main stack never exposed them, so a deployment made from the
  main template needs no change; one that deploys the nested transcriber
  template on its own must stop passing them. The update deletes the PCA
  integration function, its log group (with the logs in it), its EventBridge
  rule, and the transcriber's `TranscriberCallEventTable`.
- The main stack's `SNSCategoryTopicName` output and the AI stack's category SNS
  topic are deleted. Anything subscribed to that topic, and anything that reads
  that output, stops receiving or finding it.
- The GraphQL API no longer has the `PcaUrl`, `CallCategories` and
  `IssuesDetected` fields of `Call`, or the `updatePcaUrl`, `addCallCategory`
  and `addIssuesDetected` mutations. A client that selects or calls any of them
  gets a validation error and must drop them.
- Meetings recorded before the upgrade keep any of these attributes they were
  stored with; nothing reads or shows them.
- The `CATEGORY_MATCH` value of the GraphQL `Channel` enum is removed. Older
  meetings' transcripts may still hold category markers stored with that
  channel. `getTranscriptSegments` and `getTranscriptSegmentsWithSentiment`
  leave them out of their results, so an older meeting's transcript loads and
  shares as before. The markers stay in the table until they expire with the
  rest of the transcript, until [transcript deletion](transcript-deletion.md)
  removes them with it, or until the meeting is deleted. A client that sends
  `CATEGORY_MATCH` as a channel to `addTranscriptSegment` gets a validation
  error.
- Deleting a meeting removes every item stored under its transcript, whatever
  its channel and including partial segments. Earlier versions deleted only the
  final segments the transcript query returned, and left the rest to expire.

**The Amazon Connect Contact Lens transcript ingestion is removed.** LMA never
receives Contact Lens events, so the call event processor no longer accepts the
Contact Lens record shape: records that identify the meeting by `ContactId`,
with Contact Lens `Segments`, and the Amazon Connect contact-attribute lookup
that filled in phone numbers for them. Every producer LMA ships (the WebSocket
transcriber, the Virtual Participant and the ASR MicroVM engine) identifies the
meeting by `CallId` and is unaffected. The AI stack's `CallAudioSource`
parameter, which only ever selected among Live Call Analytics telephony sources
and which nothing read, is removed too. The main stack never exposed it, so a
deployment made from the main template needs no change; one that deploys the
nested AI stack template on its own must stop passing it.

**The two speech channels are renamed: `CALLER` is now `REMOTE` and `AGENT` is
now `LOCAL`.** `REMOTE` is the meeting audio, everyone else in the meeting;
`LOCAL` is the local side, the user's microphone or a Virtual Participant's
voice assistant. The old names came from the telephony solution LMA started
from. Every producer LMA ships writes the new names, and the meeting page, the
meeting list and the sentiment charts label the channels Remote and Local. An
[uploaded recording](upload-audio.md) puts every speaker on `REMOTE`, since it
has no local microphone; with speaker identification on, earlier versions put
the first speaker on `CALLER` and the others on `AGENT`.

- Meetings recorded before the upgrade keep `CALLER` and `AGENT` on their
  transcript segments, in their sentiment and in the keys of their speaker
  names until they expire. LMA reads them as `REMOTE` and `LOCAL` everywhere:
  the transcript, its downloads and embeds, speaker naming, summaries, agendas
  and the Meeting Assistant. A speaker name saved on such a meeting is stored
  under the new name the next time the meeting's speaker names change.
- The GraphQL `Channel` enum declares `REMOTE` and `LOCAL` and keeps `CALLER`
  and `AGENT`, marked deprecated in the schema, so older segments still load.
  The `OverallSentiment` and `SentimentByChannel` types, and their inputs, gain
  `REMOTE` and `LOCAL` fields beside `CALLER` and `AGENT`. A meeting recorded
  after the upgrade has its sentiment under `REMOTE` and `LOCAL` only, so a
  client that reads a meeting's sentiment must select those fields, and a
  client that reads `TranscriptSegment.Channel` must accept the new values.
- A [transcript Lambda hook](lambda-hook-functions.md#input-event-schema)
  receives `REMOTE` or `LOCAL` in `Channel`. A hook that compares the channel
  must be updated. A hook that returns `CALLER` or `AGENT` still works: LMA
  stores them as the new names.
- A producer that writes transcript segments to the Kinesis data stream, or
  calls `addTranscriptSegment`, may keep sending `CALLER` and `AGENT`; LMA
  stores them as `REMOTE` and `LOCAL`. WebSocket streaming clients send audio
  rather than channel names and need no change; see the
  [WebSocket streaming API](websocket-streaming-api.md#channel-based-attribution-stereo).

**The remaining telephony names inherited from Live Call Analytics are removed
or renamed.**

- The `AGENT_VOICETONE` and `CALLER_VOICETONE` values of the GraphQL `Channel`
  enum are removed, with the fields of those names on `OverallSentiment`,
  `SentimentByChannel` and their inputs. No LMA producer ever wrote them. Any
  stored item that carries one is left out of `getTranscriptSegments` and
  `getTranscriptSegmentsWithSentiment`, as `CATEGORY_MATCH` items are. A client
  that sends one of these channels to `addTranscriptSegment`, or selects or
  sends one of these sentiment fields, gets a validation error and must drop it.
- The meeting page's Voice Tone Analysis panel is removed. It was shown only
  when the deployment's settings held `EnableVoiceToneAnalysis`, which no stack
  ever wrote there. The AI stack's `EnableVoiceToneAnalysis` parameter goes with
  it. The main stack never exposed it, so a deployment made from the main
  template needs no change; one that deploys the nested AI stack template on its
  own must stop passing it.
- The meeting list's Caller Phone Number column is removed. It was not offered
  in the column preferences, but a preference saved by an earlier version could
  still name it; such a column id is now ignored, and the rest of the saved
  preference applies. The meeting's `CustomerPhoneNumber` and
  `SystemPhoneNumber` attributes and GraphQL fields are unchanged.
  `CustomerPhoneNumber` holds the name given for the other participants (the
  Stream Audio/Video page's participant name, or "Virtual Participant"), which the
  transcript shows in place of the placeholder speaker name, and it is passed to
  the start-of-call and end-of-call Lambda hooks as before. In the meeting list's
  Excel export, the column that held it is now `remoteParticipantName` (it was
  `callerPhoneNumber`), and the `systemPhoneNumber` column is gone.
- The [WebSocket streaming API](websocket-streaming-api.md#611-start-message)
  documents the two speaker names as `localSpeakerName` (the microphone) and
  `remoteSpeakerName` (the meeting audio). The older `agentId` and `fromNumber`
  are still accepted in every message, and `toNumber` is still accepted and
  stored, so existing clients need no change; if a message carries both
  spellings, the documented one is used. The Stream Audio/Video page, the embeddable
  components, the browser extension and the sample CLI client send the new
  names. The Desktop Capture Apps still send the older ones, so they keep
  working against deployments of earlier versions. When a START names no remote
  speaker, the server now uses "Other Participant" (it used "Customer Phone"),
  and stores "System" as `SystemPhoneNumber` when it has no `toNumber` (it used
  "System Phone"). An uploaded recording with no participant name uses "Other
  Participant" too (it used "Customer").
- The `createUploadMeeting` GraphQL input takes the same two names,
  `localSpeakerName` (required, here or as `agentId`) and `remoteSpeakerName`.
  `agentId`, `fromNumber` and `toNumber` are still accepted, so existing upload
  clients need no change; when both spellings are sent, the documented one is
  used. `agentId` is no longer a non-null field of the input.
- `getTranscriptSegments` and `getTranscriptSegmentsWithSentiment` take an
  optional `nextToken` and return a meeting's transcript a page at a time. A
  client that reads only the first page gets what it got before; one that needs
  a whole long meeting (past about 2,300 segments) passes each page's
  `nextToken` back until it is null.

**One new parameter.** `VPSchedulerStateMachineLogsExpirationInDays` (default 7)
sets retention for the scheduled Virtual Participant state machine's execution
history. The default matches the value that was previously hardcoded, so no
deployment changes unless you raise it.

#### The Meeting Assistant's knowledge-base model

The Meeting Assistant's two knowledge-base tools — `document_search` over your
documents and `meeting_history` over past meeting transcripts — now generate with
a model of their own: **Amazon Bedrock Models › Meeting assistant knowledge
bases** on the Configuration page. Until now they used the agent's model. A Bedrock
Knowledge Base generates through orchestration and generation prompt templates it
supplies itself, which cover fewer models than the agent's own API, and which
models they cover is a property of the individual model rather than of its family
or version — Claude Opus 4.1 is refused where Claude Opus 4.6 is accepted. So the
setting offers only the seven ids verified against a live knowledge base, and
defaults to `global.anthropic.claude-haiku-4-5-20251001-v1:0`.

**After updating**, a deployment that had changed `MeetingAssistServiceBedrockModelID`
should set this one in a Custom profile, depending on what the agent was running
on, and enable access to it in the Amazon Bedrock console first:

| The agent's model before the update | What the knowledge-base tools were doing | What to choose |
|---|---|---|
| `global.anthropic.claude-haiku-4-5-20251001-v1:0` (the default) | Generating on Claude Haiku 4.5 | Nothing — the default is the same model |
| Claude Sonnet 4.5, Sonnet 4.6 or Opus 4.6, in either profile form | Generating on that model | The same id |
| Claude Opus 4.1 | Being refused on every call | Any offered id; the default is the safe pick |
| Any Nova model, or Claude Opus 4 | Never established | Any offered id; the default is the safe pick |

The Claude 5.5 models are selectable for the agent only; retrieval always uses
this setting, so choosing one for the agent leaves the knowledge-base tools alone.
A model chosen on the Configuration page is not checked before it is used: a model
the account cannot invoke makes the tool fail when it next runs, with the Bedrock
error in its log. Listing past meetings chronologically still works either way,
because the `recent_meetings_list` tool involves no knowledge base. See
[The knowledge-base model](meeting-assistant.md#the-knowledge-base-model).

### v0.3.0

This is a major consolidation release. The following features and integrations have been **removed**:

- QnABot
- Amazon Lex
- Bedrock Agent
- Amazon Q Business
- OpenSearch
- Chrome browser extension
- Healthcare domain support
- Claude 3.x models (Claude 4+ only)

Only the **Strands Bedrock agent** remains as the meeting assistant service. If you relied on any of the removed features, they will no longer be available after upgrading to v0.3.0.

### v0.2.0

**Breaking change**: The Cognito user pool is deleted and recreated during this upgrade. All existing users must re-register after the update completes. See [User-Based Access Control](user-based-access-control.md) for details on user management.

## Related Documentation

- [Prerequisites & Deployment](prerequisites-and-deployment.md)
- [CloudFormation Parameters Reference](cloudformation-parameters.md)
- [Cleanup](cleanup.md)
