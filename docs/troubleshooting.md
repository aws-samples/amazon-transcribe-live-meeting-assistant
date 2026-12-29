---
title: "Troubleshooting"
deployment: [cloud]
---

# Troubleshooting

## Table of Contents

- [Overview](#overview)
- [CloudFormation Deployment Failures](#cloudformation-deployment-failures)
- [Service Quotas](#service-quotas)
- [Runtime Monitoring via CloudWatch](#runtime-monitoring-via-cloudwatch)
  - [Log Format](#log-format)
- [Common Issues](#common-issues)
  - [Deployment Fails on Nested Stack](#deployment-fails-on-nested-stack)
  - [Update Rolls Back With "MicroVM terminated before it started"](#update-rolls-back-with-microvm-terminated-before-it-started)
  - [Update Fails Because a Log Group Already Exists](#update-fails-because-a-log-group-already-exists)
  - [Virtual Participant Stack Fails Downloading a Component](#virtual-participant-stack-fails-downloading-a-component)
  - [Meeting Stuck In Progress](#meeting-stuck-in-progress)
  - [No Transcription Appearing](#no-transcription-appearing)
  - [Capture Never Starts (CloudFront 502 on the WebSocket Endpoint)](#capture-never-starts-cloudfront-502-on-the-websocket-endpoint)
  - [Discarded Transcript Records](#discarded-transcript-records)
  - [Meeting Assistant Not Responding](#meeting-assistant-not-responding)
  - [VP Fails to Join Meeting](#vp-fails-to-join-meeting)
  - [VP Stuck at MANUAL_ACTION_REQUIRED](#vp-stuck-at-manual_action_required)
  - [VP Stuck in INITIALIZING](#vp-stuck-in-initializing)
  - [VP Stuck in WAITING_FOR_CAPACITY](#vp-stuck-in-waiting_for_capacity)
  - [Zoom Join Blocked](#zoom-join-blocked)
  - [Voice Assistant Connection Issues](#voice-assistant-connection-issues)
  - [MCP Server Installation Fails](#mcp-server-installation-fails)
- [Cost Assessment](#cost-assessment)
- [Related Documentation](#related-documentation)

## Overview

This guide covers monitoring and troubleshooting for LMA deployments, including common deployment failures, runtime issues, and cost estimation.

For a runtime failure, the [AI Troubleshooting Agent](troubleshooting-agent.md) can do the log reading this guide describes. Admins ask it questions about the whole deployment on the web UI's **Troubleshooting** page, or choose **Diagnose** on a meeting or Virtual Participant page for a diagnosis of that one resource.

## CloudFormation Deployment Failures

When a CloudFormation deployment fails:

1. Check the **Events** tab on the failed stack in the CloudFormation console.
2. **Always navigate into failed nested stacks** to find the root cause. The parent stack error is often generic; the nested stack Events tab contains the specific failure reason.
3. Common causes include:
   - **Service quotas exceeded**: Elastic IPs, NAT gateways, or other resource limits
   - **Insufficient IAM permissions**: The deploying user or role lacks required permissions
   - **Bedrock model access not granted**: You must explicitly enable model access in the Bedrock console before deployment

For additional guidance, see [Troubleshooting CloudFormation](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/troubleshooting.html) in the AWS documentation.

## Service Quotas

Be aware of the following service quota considerations:

- **Amazon Transcribe**: Default limit of 25 concurrent transcription streams. This directly limits the number of concurrent meetings. Request a quota increase through the AWS Service Quotas console if needed.
- **Fargate tasks**: Check your account limits for concurrent Fargate tasks.
- **NAT gateways and Elastic IPs**: Verify you have available capacity in the target region.

## Runtime Monitoring via CloudWatch

Before working through the console paths below, check the dashboard the stack
deploys for you — it is named `<stack-name>-<region>` and the
`OperationalDashboardConsoleUrl` stack output links straight to it. It collects
the metrics in this section onto one page, including recent `ERROR` lines from
the four busiest log groups, and it annotates the thresholds the alarms use.
[Monitoring & Alerting](monitoring.md) explains every widget and every alarm,
and — importantly — notes that the SNS email subscription created for
`AdminEmail` delivers nothing until it is confirmed.

Use the following paths to access logs for each LMA component:

- **WebSocket Fargate task**: ECS console > Clusters > LMA-WEBSOCKETTRANSCRIBERSTACK-xxxx-TranscribingCluster > Tasks > Logs > View in CloudWatch
- **Call Event Processor Lambda**: Lambda console > AISTACK-CallEventProcessor > Monitor > View logs in CloudWatch
- **LMA API**: the API dispatcher's log group, `/<AI stack name>/api/lambda/ApiDispatcherFunction`, the backend API functions' log groups beside it (`TranscriberBackendApiFunction` and `VirtualParticipantBackendApiFunction`, which serve the WebSocket transcriber's and the Virtual Participant's requests), and the authorizer's, `/<AI stack name>/realtime/lambda/ApiAuthorizerFunction`; API Gateway console > the stack's REST API (`<AI stack name>-api`) > Dashboard for its metrics
- **Step Functions**: For VP scheduling issues, check the Step Functions execution history in the Step Functions console

### Log Format

The Virtual Participant writes its log lines to CloudWatch as JSON objects, one
per line. CloudWatch Logs Insights discovers the fields of a JSON line by
itself, so a query can filter on them without a `parse` step. A few lines are
plain text: the output of the container's start-up script and of Chromium, and
lines written before the participant used this format.

| Field | What it holds |
|-------|---------------|
| `ts` | When the line was written, as an ISO 8601 UTC timestamp. |
| `level` | `DEBUG`, `INFO`, `WARN` or `ERROR`. |
| `component` | The part of the participant that wrote it, such as `main` (start-up, joining and exit), `status-manager` or `keyframe-sampler`. |
| `msg` | The human-readable message. The bracket markers this guide and the feature guides refer to, such as `[stop-request]` or `VP exit:`, are in this text. |
| `vpId` | The Virtual Participant's id, from the moment the participant starts. |
| `callId` | The meeting's call id, from the point the participant has one. |
| `meetingPlatform` | `CHIME`, `ZOOM`, `TEAMS`, `WEBEX` or `GOOGLE_MEET`. |

A part of the participant may add fields of its own for a narrower scope.

The stack's `LogLevel` parameter sets the threshold through the container's
`LOG_LEVEL` variable. At `WARN` or `ERROR`, `INFO` lines are not written,
except for the participant's lifecycle lines: start-up, its status changes, the
`VP exit:` line that records why it left, and the shutdown-signal lines. Those
are written at every level. For a local run, `LOG_FORMAT=text` writes
`<ts> <LEVEL> [<component>] <msg>` lines instead of JSON.

In the JSON records, the values of credential-named fields (passwords, tokens,
secrets, API keys), JSON Web Tokens and bearer tokens in a message, and the
meeting password are written as `[REDACTED]`. A numeric passcode is replaced
only where it stands as a number of its own, so longer numbers, dates and
times that contain the same digits are left as they are.

Example Logs Insights queries over the Virtual Participant's log group:

```
# Everything one participant wrote, JSON records and plain-text lines alike.
# Each participant writes to a log stream of its own: find it from a status
# line, which spells the id as "VP <id>" in either format...
fields @logStream
| filter @message like "VP <virtual-participant-id>"
| limit 1

# ...then read that stream in order.
fields @timestamp, level, component, msg, @message
| filter @logStream = "<log-stream>"
| sort @timestamp asc

# Only its JSON records
fields @timestamp, level, component, msg
| filter vpId = "<virtual-participant-id>"
| sort @timestamp asc

# Where errors are coming from
filter level = "ERROR"
| stats count() by component

# Why participants left, counted. The pattern stops at a space or a quote, so
# it reads both a JSON line and a plain-text line.
filter @message like "VP exit:"
| parse @message /trigger=(?<trigger>[^\s"]+)/
| stats count() by trigger
```

The WebSocket transcriber writes JSON records too, with `ts`, `level`,
`component` (always `websocket-transcriber`) and `msg`. Each record written for
a connection also has `sessionId`, one per WebSocket connection, and `callId`,
from the moment the connection's `START` frame names the call; records written
outside a connection, such as start-up and health-check lines, have neither. Its bracket markers (`[AUTH]`,
`[TRANSCRIBING]`, `[ASR]`, `[DIARIZATION]`) are in `msg`. The stack's
`LogLevel` parameter sets its threshold through `WS_LOG_LEVEL`, and
`LOG_FORMAT=text` gives readable lines for a local run. Because both components
write `callId`, one query over both log groups reads a meeting end to end:

```
# One meeting across the Virtual Participant and the transcriber
fields @timestamp, @log, component, level, msg
| filter callId = "<call-id>"
| sort @timestamp asc
```

A field filter such as `vpId = "…"` matches only JSON lines. To include
plain-text lines too, add `or @message like "…"`. In a JSON line a double quote
inside the message is written as `\"`, so search for a part of the message
that has no quotes in it.

## Common Issues

### Deployment Fails on Nested Stack

Navigate to the specific failed nested stack and check its Events tab for the root cause. The parent stack typically shows a generic "nested stack failed" error that is not actionable on its own.

### Update Rolls Back With "MicroVM terminated before it started"

An update that publishes a new ASR MicroVM image can fail in the ASR MicroVM nested stack (`ASRMICROVMSTACK`) while the image is built or validated, with the image reporting that the MicroVM terminated before it started, and the whole update then rolls back. A new stack's create fails the same way and rolls back. Lambda takes a snapshot of each MicroVM once it has loaded the speech model, then restores a MicroVM from that snapshot to check it; in this failure the restored MicroVM never runs the image's code. Measured builds of this image fail this way between about one time in eight (178 builds through CloudFormation) and one in four (21 builds made directly), at the same rate whether one image builds at a time or several stacks build at once, so it is neither your parameters nor the account's concurrent image build quota; the measurements are in the image build entries under [Troubleshooting in On-demand ASR](microvm-asr.md#troubleshooting) (tracked in [#1119](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/issues/1119)). The next attempt usually succeeds. On a new stack, CloudFormation reports only that `AsrMicrovmImage` did not stabilize (`NotStabilized`); the image's own reason is the same message.

An update publishes a new image only when it changes the files the image is built from or the model bundle, so most updates do not reach this step.

Wait until the stack is back in `UPDATE_ROLLBACK_COMPLETE`, then run the same update again (`lma-cli deploy ... --wait`, or **Update** in the CloudFormation console with the same template and parameters). For a new stack, wait for `ROLLBACK_COMPLETE`, delete the stack, and create it again with the same parameters.

`lma deploy --wait` does this up to twice by itself: when every root cause of the failure is a MicroVM image that did not stabilize, it runs the update again after the rollback, or deletes the new stack and creates it again, and says so. `--microvm-image-retries` sets how many times (0 to 3, default 2). A failure that has any other root cause is reported as before. See [`lma deploy`](lma-cli.md).

### Update Fails Because a Log Group Already Exists

After an update that rolled back, the next update of a stack deployed from an earlier template can fail before any resource changes, with an event such as:

```
NAME_CONFLICT_VALIDATION: Resource of type 'AWS::Logs::LogGroup' with identifier
'/<stack name>/lambda/S3BucketCleanupFunction' already exists
```

The rollback deleted the function's log group, and the function's last log lines then created the group again outside the stack. The functions that CloudFormation calls during a rollback (its custom resources) are no longer allowed to create log groups, so a rollback of the current template leaves none behind. A stack that is already in this state, because the rollback happened under an earlier template, recovers as follows:

1. Note the log group name from the event (in the example, `/<stack name>/lambda/S3BucketCleanupFunction`). The group holds only the log lines of the rolled-back attempt.
2. Delete that log group, in the CloudWatch console or with `aws logs delete-log-group --log-group-name "/<stack name>/lambda/S3BucketCleanupFunction" --region <region>`.
3. Run the update again.

If the event names a different log group under `/<stack name>/lambda/`, the same steps apply to it.

### Virtual Participant Stack Fails Downloading a Component

With `VPLaunchType` `EC2` or `FARGATE`, the first create or update of a release downloads the Virtual Participant's third-party components in your account (see [Components added at deployment](deployment-artifacts.md#components-added-at-deployment)). If a publisher cannot be reached, the Virtual Participant nested stack fails at `ImageBootstrap` with a reason such as `ffmpeg (Debian packages): libavcodec61: cannot download https://snapshot.debian.org/... The function needs outbound HTTPS access to that host.` Each download is tried five times, with pauses of 2 to 16 seconds between attempts, and stops earlier when the function has too little time left to build and upload the image. `snapshot.debian.org`, where ffmpeg's packages come from, is sometimes slow to answer; when the reason names it and the account's outbound access is unchanged, wait for the rollback to finish and run the same update again. A reason that says a download *has SHA-256* ... *the release pins* another means the publisher served different bytes; nothing was added to the image, and a retry does not help. Report it as an issue, with the component and address the reason names.

### Meeting Stuck In Progress

A meeting leaves the "In Progress" state when an end-of-meeting event reaches
the Call Event Processor through the Kinesis call data stream. Each meeting
source sends that event as part of its own shutdown, and each has a backstop if
its shutdown never runs:

- **Virtual Participant**: the VP task writes the event when it leaves the
  meeting, and the VP stack's task reaper covers a task that stops without
  doing so (automatic cleanup on uncaught errors was added in v0.3.0).
- **Uploaded recording**: `upload_meeting_finalizer` sends it when the Amazon
  Transcribe batch job reaches `COMPLETED` or `FAILED`.
- **Streamed audio** (Stream Audio/Video tab, Desktop Capture App, browser
  extension): the WebSocket server sends it when the connection closes. If the
  Fargate task hosting the connection goes away without running its close
  handler, the `StaleMeetingReaper` Lambda ends the meeting instead. It runs
  every 15 minutes and ends meetings that have produced no finalized transcript
  segment for longer than the inactivity timeout (default 240 minutes), so a
  meeting can show as in progress for up to that long plus one schedule
  interval before it closes on its own. The timeout is **Minutes without speech
  before a meeting is ended** in the Meeting Processing section of the
  [Configuration page](configuration-guide.md), which an Admin can change
  with no stack update.

To see what the reaper is doing, look at the
`/<AISTACK-name>/lambda/StaleMeetingReaperFunction` log group: each run logs a
summary with the number of candidates examined and meetings ended, and one
record per meeting it ended with that meeting's `call_id` and last activity
timestamp. A meeting the reaper considered but left alone is either still
inside the timeout, already `ENDED`, or still owned by the upload pipeline (an
in-flight Transcribe job on a long recording can easily outlast the timeout, so
those meetings are skipped and closed by the finalizer instead).

Two bounds decide which meetings a run can reach. **Meeting Processing › Days to
look back for meetings that were never ended** (default 2) is how far back it looks: **a meeting that started earlier than that is
never closed automatically**, so if you have a backlog of older meetings stuck in
progress — for example on the update that first introduces the reaper — raise it,
let one run complete, and set it back. It is a setting on the
[Configuration page](configuration-guide.md), so this needs no stack update. Each run also stops after reading
500 candidate meetings; they are examined newest-first, so meetings that have just
become eligible are always covered, and a run that hits the cap says so in its log.

The reaper is always deployed. Setting the timeout to `0` on the Configuration
page keeps the reaper running but ending nothing. With it disabled, or to end a
meeting sooner than the timeout, you can still end a
meeting by hand by updating its record (`PK` = `SK` = `c#<CallId>`) in the event
sourcing DynamoDB table.

### No Transcription Appearing

1. Check the WebSocket Fargate task logs for errors.
2. Verify that audio is being streamed from the client.
3. Check Amazon Transcribe service limits to ensure you have not exceeded the concurrent stream quota.

### Capture Never Starts (CloudFront 502 on the WebSocket Endpoint)

The Chrome extension and the Desktop Capture App sign in and show that capture
is starting, but streaming never begins; Stream Audio does the same, and, with
the `FARGATE` or `EC2` launch type, the Virtual Participant live view does not
load. The rest of the web UI works. A
WebSocket handshake to the stack's `WebSocketEndpoint` waits about 20 seconds
and then returns `502 Bad Gateway` with `X-Cache: Error from cloudfront`, even
though every stack is complete and the transcriber's load balancer targets are
healthy.

Check whether VPC Block Public Access is on in the stack's Region:

```bash
aws ec2 describe-vpc-block-public-access-options --region <region>
aws ec2 describe-vpc-block-public-access-exclusions --region <region>
```

An `InternetGatewayBlockMode` of `block-ingress` or `block-bidirectional`, with
no exclusion for the stack's public subnets in state `create-complete` or
`update-complete`, explains it: CloudFront's calls to the load balancer are
dropped before they reach it. A stack that creates its own VPC excludes its
public subnets when `CreateVpcBlockPublicAccessExclusions` is `true` (the
default); update the stack to this release, or set the parameter back to
`true`. With your own VPC, exclude your public subnets yourself. Exclusions take
a few minutes to become active. See
[VPC Block Public Access](infrastructure-and-security.md#vpc-block-public-access).

### Discarded Transcript Records

Transcript events reach the Call Event Processor Lambda as Kinesis batches. When a
record cannot be applied, the processor reports it to the event source mapping,
which retries the shard from that record and — after the retries are exhausted or
the record passes `MaximumRecordAgeInSeconds` (one hour) — describes the batch it
gave up on to an SQS queue whose name contains
`CallEventProcessorDiscardedRecordsQueue` (CloudFormation generates the full name
from the AI stack's name). A record the processor
could not decode at all is not retried, because it would fail the same way every
time and hold up every later meeting on its shard; those records are copied to the
same queue individually, since skipping one does not fail the invocation and so
never reaches the mapping's own destination.

An event for a meeting that has been deleted is not retried either, and is not
copied to the queue. A meeting's last events (its END, its recording links, a
late transcript segment or a summary) can still be on the stream when its owner,
or an integration test, deletes it. When one of them fails, the processor reads
the meeting again a second later; if it is no longer stored, the event is logged
at INFO (`... event for a meeting that is not stored; dropping the record ...`,
with the `call_id`) and skipped. An event for a meeting whose START is in the
same batch is always retried, because its meeting may simply not be written yet.

An empty queue is the normal state. If there are messages on it, read them with
**SQS console → the queue → Send and receive messages → Poll for messages**, or
`aws sqs receive-message --queue-url <url> --max-number-of-messages 10`. Two
shapes arrive:

- **From the event source mapping** — a description of a failed batch: the stream
  ARN, the shard id, and the sequence number range it covers. The payloads are not
  included; they are still in the Kinesis stream.
- **From the function** — one message per skipped record, carrying `shardId`,
  `sequenceNumber`, `partitionKey`, `eventID` and the record's `data` exactly as
  Kinesis delivered it (base64). Decoding `data` shows what the producer sent,
  which is usually enough to identify which client emitted it. A payload too large
  for an SQS message is cut short, with `dataTruncated: true` and the original
  `dataLength` on the message; read the full record from the stream as below.

To retrieve the original records for a failed batch, turn the shard id and the
first sequence number into an iterator and read from it:

```bash
ITERATOR=$(aws kinesis get-shard-iterator \
  --stream-name <CallDataStream name> \
  --shard-id <shardId from the message> \
  --shard-iterator-type AT_SEQUENCE_NUMBER \
  --starting-sequence-number <sequenceNumber from the message> \
  --query ShardIterator --output text)
aws kinesis get-records --shard-iterator "$ITERATOR" --limit 10
```

The records come back with `Data` base64-encoded. **This is time-limited:** the call
data stream keeps records for 24 hours, so a batch reported more than a day ago
can no longer be read back from the stream — only the queue message and the
function's log lines remain. Queue messages themselves are kept for 14 days.

The matching log lines are in the `CallEventProcessor` log group: the function
logs a warning naming the reporting decision (`reporting Kinesis batch item
failures`) or the skip (`skipped Kinesis records that could not be decoded`) with
the sequence numbers involved.

### Meeting Assistant Not Responding

1. Check the Call Event Processor Lambda logs for errors.
2. Verify that Bedrock model access has been granted in the Bedrock console for the configured model.
3. Review the Strands agent logs for agent-specific errors.

### VP Fails to Join Meeting

1. Check Step Functions execution logs for scheduling or state machine errors.
2. Check the ECS task logs for the specific VP task.
3. Verify that the meeting URL and credentials are correct.
4. Check for platform-specific issues (Zoom, Teams, Chime, etc.).
5. **Check the VP detail page** for an `errorMessage`. The VP writes a human-readable failure reason to the DDB record (e.g. *"Meeting join failed: …"*, *"Zoom login failed: invalid credentials"*, *"ECS RunTask soft-failure: agent not connected"*) and surfaces it on the detail page's troubleshooting card.

### VP Stuck at MANUAL_ACTION_REQUIRED

This status means the VP hit a CAPTCHA, 2FA prompt, SSO redirect, an unknown consent dialog, or another Zoom verification step that needs human input. Once the VP is in the meeting, a dialog the watchdog cannot classify (a panel loading, a feature tip) does not set this status; a CAPTCHA, sign-in, SSO or blocked dialog still does. To resolve:

1. Open the meeting detail page for the affected VP (the Flashbar alert at the top of the LMA UI links directly to it).
2. Open the **Live Virtual Participant View** panel and toggle **View Only** off so the noVNC viewer accepts your input.
3. Complete the challenge as described in the on-screen banner — type the OTP, solve the CAPTCHA, sign in via SSO, click the consent button, etc.
4. The VP detects the resolved state and continues automatically. The default timeout is 3 minutes; if no human response arrives, the VP fails the meeting cleanly with `errorMessage` set to *"Manual action timed out"*.

To get notified about MANUAL_ACTION events when you're not watching the LMA tab, grant the browser notification permission in the Web UI — the VP UI fires a desktop notification + audio chime when the status flips.

### VP Stuck in INITIALIZING

Most often caused by an ECS soft-failure: RunTask returns HTTP 200 but with a non-empty `failures` array (typically *"Container instance ... agent connection lost"* or *"Insufficient memory available"*). The state machine catches this explicitly in v0.3.4+ and writes `FAILED` to the VP record with the failure reason. If you're on an older version, check the ECS console > Tasks > Stopped for the failure reason on the task that should have launched, and consider upgrading.

If the task did launch but the VP is stuck in `INITIALIZING` without progressing to `BOOTING`, ECS Container Insights → Memory Utilized for the VP task definition family will show whether the host is starved (memory ~95%+ usually means a too-small instance type — see the [Virtual Participant](virtual-participant.md#ec2-instance-types) docs for sizing guidance).

A different symptom — VP sat at `INITIALIZING` *forever* with no error — was caused by a `MarkVPFailed` cleanup-state DDB AttributeValue shape bug fixed in v0.3.4+. If you see this on a v0.3.3-or-earlier deployment, the corresponding ECS task will have stopped with `RESOURCE:MEMORY` or similar in the AWS Step Functions execution log; manually mark the VP `FAILED` in DynamoDB and upgrade.

### VP Stuck in WAITING_FOR_CAPACITY

This means the cluster is full and the capacity-provider auto-scaler is launching a new EC2 host. Expect 60-90 seconds before the status transitions to `BOOTING`. If it stays at `WAITING_FOR_CAPACITY` longer:

1. Check the ASG console for **`LMA-*-VP-ASG`**. If `DesiredCapacity` is already at `VPMaxInstances`, raise the parameter or wait for an active VP to finish.
2. Check ASG **Activity history** for launch failures (e.g. *"Insufficient capacity in availability zone"*). Switch to a different instance type via `VPInstanceType` if the current one is unavailable in your region.
3. Check the EC2 console for new instances in `pending` state — userdata bootstrap (yum security update, ECR docker pull) takes ~30 seconds, then the ECS agent registers.

### Zoom Join Blocked

Symptom: the VP fails to join with the Zoom dialog *"We detected you may be a bot. Automated bots aren't allowed to join this meeting or webinar..."*.

Resolutions, in order of effectiveness:

1. **Add Zoom credentials to LMA** (per-user, opt-in) — open the Create Virtual Participant modal and use the **Zoom account** card. A signed-in session joins far more reliably. See [Zoom Sign-in & Join Reliability](zoom-credentials-and-join-reliability.md).
2. **Sign in to Zoom on your laptop with the same account at least once** before relying on LMA. A brand-new account whose only activity is joining from AWS IP ranges is more likely to hit this block.
3. **Remove and re-save the credentials** if you previously saved them and now hit blocks — this also wipes the user's persisted Chromium profile in S3, clearing any stale cookies.

The residual factor is AWS egress IP reputation, which cannot be fully controlled from inside the container. If many users in your org see joins blocked even when signed in, route VP egress through a NAT or residential-proxy provider.

### Voice Assistant Connection Issues

Check the VP task logs for WebSocket or Bedrock session errors. Voice assistant sessions auto-refresh, but may occasionally require a manual restart of the meeting. Persistent issues may indicate network connectivity problems or service disruptions.

### MCP Server Installation Fails

1. Check the logs of the MCP layer build (the AI stack's `MCPLayerBuildProject` CodeBuild project, log group `/<ai-stack-name>/codebuild/MCPLayerBuildProject`) for build and installation errors.
2. Verify that the MCP server package is compatible with the LMA environment.
3. Note that there is a maximum of 5 MCP servers per account.

## Cost Assessment

LMA costs depend on usage patterns and configuration. The following are approximate estimates:

- **Base infrastructure**: ~$10/month (Fargate WebSocket server at 0.25 vCPU + VPC networking)
- **VP EC2 instances**: ~$30/month per warm `t3.medium` instance (default; capacity-provider scales 1→`VPMaxInstances` on demand). Bump `VPInstanceType` to `t3.large` (~$60/month) for 3-VPs-per-host density. Set `VPMinInstances=0` to scale down to zero when idle and pay only when a VP is requested (~60-90s cold-start added to first VP).
- **Per-meeting usage**: ~$0.17 per 5-minute call (varies based on options selected)

Key AWS service pricing pages for detailed cost estimation:

- [Amazon Transcribe Pricing](https://aws.amazon.com/transcribe/pricing/)
- [Amazon Bedrock Pricing](https://aws.amazon.com/bedrock/pricing/)
- [Amazon Translate Pricing](https://aws.amazon.com/translate/pricing/)
- [Amazon API Gateway Pricing](https://aws.amazon.com/api-gateway/pricing/)
- [Amazon DynamoDB Pricing](https://aws.amazon.com/dynamodb/pricing/)
- [AWS Lambda Pricing](https://aws.amazon.com/lambda/pricing/)
- [Amazon S3 Pricing](https://aws.amazon.com/s3/pricing/)
- [Amazon Cognito Pricing](https://aws.amazon.com/cognito/pricing/)
- [Amazon CloudWatch Pricing](https://aws.amazon.com/cloudwatch/pricing/) — log storage, plus the alarms and the dashboard each deployment creates

The alarms and dashboard add a small fixed monthly cost that does not vary with
meeting volume: about $0.40 per stack in us-east-1 if the account still has its
free allowance of ten alarm metrics, rising to $1.40 if it does not, and $3.00
more for the dashboard in an account that already has three custom dashboards.
[Monitoring & Alerting](monitoring.md#what-it-costs) breaks that down, including
why a metric-math alarm bills per metric rather than per alarm.

Use **AWS Cost Explorer** or **Bill Details** in the AWS Billing console for actual spend tracking.

## Related Documentation

- [Infrastructure & Security](infrastructure-and-security.md)
- [CloudFormation Parameters Reference](cloudformation-parameters.md)
