---
title: "LMA CLI — Command-Line Interface for AWS Live Meeting Assistant"
deployment: [cloud]
---

# LMA CLI — Command-Line Interface for AWS Live Meeting Assistant

## Overview

The **LMA CLI** (`lma-cli`) provides a rich command-line interface for building, deploying, and managing AWS Live Meeting Assistant. It uses the [LMA SDK](lma-sdk.md) under the hood and provides beautiful terminal output via [Rich](https://rich.readthedocs.io/).

## Installation

```bash
# From the project root — install both SDK and CLI
pip install -e lib/lma_sdk
pip install -e lib/lma_cli_pkg

# Or use make
make setup-cli
```

After installation, the `lma` command (and alias `lma-cli`) is available:

```bash
lma --help
```

## Commands

### `lma publish` — Build & Upload Artifacts

Packages all LMA sub-stacks, uploads artifacts to S3, and generates a deployable CloudFormation template URL.

```bash
# Standard build and publish (bucket auto-generated from AWS account ID)
lma publish

# With custom bucket and prefix, and region
lma publish --bucket-basename my-artifacts --prefix lma --region us-east-1

# Force full rebuild (skip change detection)
lma publish --force

# Public artifacts (for shared deployments)
lma publish --public
```

**Options:**

| Option | Description |
|--------|-------------|
| `--source-dir PATH` | Path to LMA project root (default: `.`) |
| `--bucket-basename TEXT` | S3 bucket basename (auto-generated from account ID if omitted) |
| `--prefix TEXT` | S3 key prefix (default: `lma`) |
| `--region TEXT` | AWS Region to publish to (default: `AWS_DEFAULT_REGION`, then the AWS CLI profile). The artifact bucket, every packaged template URL, and the AWS and SAM CLI commands the build runs all use this Region; see [Region resolution](#region-resolution) |
| `--public` | Make artifacts publicly readable |
| `--force` | Force full rebuild (delete checksums) |
| `--image-builder [auto\|local\|remote]` | Where the container images are built: `local` Docker with buildx, `remote` (AWS CodeBuild in the publishing account), or `auto` (local Docker, or remote on a host where Docker is not installed). Default: `LMA_IMAGE_BUILDER`, then `auto`. See [Building the images without Docker](deployment-artifacts.md#building-the-images-without-docker) |
| `--govcloud / --no-govcloud` | Also produce the AWS GovCloud (US) templates, `lma-main-govcloud.yaml`, transformed and linted with cfn-lint for us-gov-west-1. Always on in a `us-gov-` Region; us-gov-east-1 is refused. See [Deploying in AWS GovCloud (US)](govcloud-deployment.md) |
| `--version TEXT` | Override version string |
| `--no-validate` | Skip CloudFormation template validation |
| `-v, --verbose` | Enable verbose build output |

**Features:**
- Rich progress output with per-stack status
- SHA256-based change detection (skips unchanged stacks)
- Colourized summary panel with template URL and console URL

### `lma deploy` — Deploy/Update Stack

Deploy or update the LMA CloudFormation stack. If no template source is specified, deploys from the public published LMA template for the current region.

```bash
# Deploy from public template (simplest — new stack)
lma deploy --stack-name MyLMA --admin-email user@example.com --wait

# Deploy from public template (create new stack or update existing stack)
lma deploy --stack-name MyLMA --wait

# Deploy from local code (build, publish, then deploy)
lma deploy --stack-name MyLMA --from-code . --admin-email user@example.com --wait

# Deploy from local code with custom bucket
lma deploy --stack-name MyLMA --from-code . --bucket-basename my-artifacts --wait

# Deploy from specific S3 template URL
lma deploy --stack-name MyLMA --template-url https://s3.us-east-1.amazonaws.com/bucket/lma-main.yaml

# Deploy with parameter overrides
lma deploy --stack-name MyLMA -p AdminEmail=admin@example.com -p InstallDemoMode=true --wait

# Deploy from local template file
lma deploy --stack-name MyLMA --template-file /tmp/lma-main.yaml --wait
```

**Options:**

| Option | Description |
|--------|-------------|
| `--stack-name TEXT` | CloudFormation stack name (default: LMA) |
| `--region TEXT` | AWS Region to deploy to (default: `AWS_DEFAULT_REGION`, then the AWS CLI profile). With `--from-code`, the build publishes to this Region too; see [Region resolution](#region-resolution) |
| `--admin-email TEXT` | Admin user email (required for new stacks) |
| `--from-code DIRECTORY` | Build and publish from local source before deploying |
| `--template-url TEXT` | S3 URL for CloudFormation template |
| `--template-file FILE` | Path to local CloudFormation template file |
| `-p, --parameter KEY=VALUE` | Parameter override (can be repeated) |
| `--wait` | Wait for stack operation to complete with event streaming |
| `--no-rollback` | Disable rollback on stack creation failure |
| `--microvm-image-retries INTEGER` | With `--wait`: how many times to run the deployment again when it fails only because a MicroVM image build did not stabilize (default: 2, at most 3, 0 turns it off). A new stack is deleted and created again; an update is run again once it has rolled back. Not done with `--no-rollback`; `--timeout` applies to each attempt. See [Update Rolls Back With "MicroVM terminated before it started"](troubleshooting.md#update-rolls-back-with-microvm-terminated-before-it-started) |
| `--role-arn TEXT` | CloudFormation service role ARN |
| `--timeout INTEGER` | Max wait time in minutes (default: 120) |
| `--bucket-basename TEXT` | S3 bucket basename (used with `--from-code`) |
| `--prefix TEXT` | S3 key prefix (default: lma, used with `--from-code`) |
| `--public` | Make S3 artifacts publicly readable (used with `--from-code`) |
| `--govcloud / --no-govcloud` | Deploy the AWS GovCloud (US) template that `--from-code` builds; never the commercial one. Always on in a `us-gov-` Region, where a `--template-url` must name a GovCloud template. See [Deploying in AWS GovCloud (US)](govcloud-deployment.md) |
| `--clean-build` | Force full rebuild (used with `--from-code`) |
| `--no-validate-template` | Skip CloudFormation template validation (used with `--from-code`) |

**Template Resolution:**
- If `--from-code` is specified, builds and publishes artifacts first, then deploys the resulting template
- If `--template-url` is specified, uses that URL directly
- If `--template-file` is specified, uses the local file
- If none specified, auto-selects the public LMA template for the current region:
  - `us-east-1`, `us-west-2`, `ap-northeast-1`, `eu-west-1` are supported

**Smart Features:**
- Auto-detects if the stack has an operation in progress and switches to monitoring mode
- Streams CloudFormation events in real-time when `--wait` is used
- Validates that `--admin-email` is provided for new stack creation
- Shows next steps and important outputs upon completion

### `lma status` — Stack Status

Show current CloudFormation stack status, parameters, and outputs.

```bash
lma status
lma status --stack-name MyLMA
```

### `lma outputs` — Stack Outputs

Show stack outputs (CloudFront URL, REST API URL, Cognito pool, etc.).

```bash
lma outputs
lma outputs --json
lma outputs --stack-name MyLMA
```

### `lma delete` — Delete Stack

Delete the LMA stack and all its resources.

```bash
lma delete                    # Interactive confirmation
lma delete --yes              # Skip confirmation
lma delete --stack-name MyLMA --yes
```

### `lma logs` — CloudWatch Logs

View CloudWatch logs for Lambda functions and services.

```bash
# List available log groups
lma logs --list

# View logs from a specific group
lma logs /LMA/lambda/FetchTranscript

# Partial name matching
lma logs FetchTranscript --since 60 --limit 200
```

### `lma check-prereqs` — Prerequisite Check

Verify all publish prerequisites are installed (SAM CLI, Node.js, etc.). Docker with buildx is checked when `LMA_IMAGE_BUILDER` is `local`, or `auto` (the default) on a host where Docker is installed. With `auto` and no Docker installed, the command warns that the container images will be built in AWS CodeBuild.

```bash
lma check-prereqs
```

### `lma list-stacks` — List Sub-Stacks

List all publishable LMA sub-stacks with their package types.

```bash
lma list-stacks
```

### `lma vp` — Virtual Participant Operations

Create, fetch, end, and list Virtual Participants directly from the CLI. These commands talk to the LMA REST API's IAM route and the VP scheduler Step Function via SigV4-signed AWS calls (no Cognito login required — your AWS credentials are used).

```bash
# Create + launch a VP, waiting until it leaves INITIALIZING
lma vp create --name "Weekly sync" --platform ZOOM --id 1234567890

# Create with a password and a custom display name; emit JSON
lma vp create --name "Standup" --platform TEAMS --id 99999 \
              --password "abc" --user-name "lma-bot" --json

# Get a single VP row
lma vp get --id <vp-id>

# End a running VP
lma vp end --id <vp-id> --reason "Manual cleanup"

# Send a VP that has left back into the same meeting (a further capture session)
lma vp rejoin --id <vp-id>

# List all VPs visible to the calling IAM principal
lma vp list
lma vp list --json
```

**Common options for every `lma vp` subcommand:**

| Option | Description |
|--------|-------------|
| `--stack-name TEXT` | CloudFormation stack name (env: `LMA_STACK_NAME`) |
| `--region TEXT` | AWS region (env: `AWS_DEFAULT_REGION`) |
| `--json` | Emit JSON instead of formatted text |

**`lma vp create` extra options:**

| Option | Description |
|--------|-------------|
| `--name TEXT` | Meeting name (required) |
| `--platform [ZOOM\|TEAMS\|CHIME\|WEBEX\|GOOGLE_MEET]` | Meeting platform (required, case-insensitive). For `GOOGLE_MEET`, `--id` is the meeting code (`abc-defg-hij`) or the meeting link. |
| `--id TEXT` | Meeting ID (required) |
| `--password TEXT` | Meeting password (default: empty) |
| `--user-name TEXT` | Display name the scribe reports (default: the `--as-user` email, otherwise `lma-cli@lma`) |
| `--as-user TEXT` | Launch the VP for this LMA user, given as an email address or Cognito user name (see below) |
| `--zoom-credentials / --no-zoom-credentials` | With `--as-user` on a Zoom meeting: require, or skip, signing in with the user's stored Zoom credentials (default: use them if the user has saved some) |
| `--wait / --no-wait` | Poll until the VP leaves `INITIALIZING` (default: `--wait`) |
| `--timeout FLOAT` | Max seconds to wait for launch (default: 120) |

**`lma vp rejoin`** sends a Virtual Participant that has left (`ENDED`,
`COMPLETED` or `FAILED`) back into the same online meeting, adding to the same
LMA meeting as a further capture session, as **Join again → Continue meeting**
does on the Virtual Participant page (see
[Rejoin](virtual-participant.md#rejoin)). It prints the row's new status, the
meeting ID, the session number and where the session starts on the transcript
timeline. The launch joins as a guest, without its owner's saved browser
profile, unless the Virtual Participant was scheduled by its owner. The server's refusal (the Virtual Participant has not left, never
started a meeting, or the meeting's transcript was deleted) is printed, and the
command exits with status 1.

#### Launching a VP for an LMA user (`--as-user`)

Without `--as-user`, a VP launched from the CLI belongs to no LMA user. Its row is owned by your IAM principal, so in the Web UI only members of the Admin group see it, and the VP starts with a fresh browser profile and joins Zoom meetings as a guest. Meetings that only admit signed-in Zoom users therefore stop at Zoom's sign-in prompt.

`--as-user` launches the VP the way the Web UI does when that user clicks **Join Now**. The CLI looks the user up in the stack's Cognito user pool, first by Cognito user name and then by email address. The VP row is then owned by that user, so it appears in their Virtual Participants list and they can open its viewer and end it. The VP restores the user's saved browser profile. For a Zoom meeting it also signs in with the Zoom credentials the user saved in the LMA UI (on the Virtual Participant form), when they have saved some. Pass `--zoom-credentials` to fail the launch if the user has none, or `--no-zoom-credentials` to join as a guest anyway. An unknown or disabled user, or an email address shared by more than one user, fails the launch before any VP row is written.

```bash
lma vp create --name "Weekly sync" --platform ZOOM --id 1234567890 \
              --as-user alice@example.com
```

`--as-user` needs these permissions in addition to the ones `lma vp create` always uses (`execute-api:Invoke` on the LMA REST API's `/prod/POST/iam/op/<field>` paths and `states:StartSyncExecution` on the VP scheduler state machine):

| Action | Resource | Used for |
|--------|----------|----------|
| `cognito-idp:AdminGetUser`, `cognito-idp:ListUsers` | The LMA user pool (`arn:<partition>:cognito-idp:<region>:<account>:userpool/<pool-id>`) | Looking up the user's Cognito user name and `sub` |
| `secretsmanager:DescribeSecret` | `arn:<partition>:secretsmanager:<region>:<account>:secret:<stack-name>/zoom-credentials/*` | Zoom meetings only: checking whether the user has stored Zoom credentials. The secret value is never read by the CLI. |

If the Secrets Manager check is not permitted, the CLI logs a warning and the VP joins without signing in to Zoom; with `--zoom-credentials` it fails instead. These permissions let the caller launch a VP for any user in the pool, so grant them to principals that administer LMA.

> The underlying SDK methods are documented under [`client.vp`](lma-sdk.md#clientvp--virtual-participant-operations).

### `lma meetings` — Meeting Operations

```bash
# Allow one more capture session on an existing meeting
lma meetings reopen --id "Weekly sync - 2026-11-19-10:00:00.000"
lma meetings reopen --id "https://<web UI>/#/calls/Weekly%20sync%20-%202026-11-19-10%3A00%3A00.000" --json
```

**`lma meetings reopen`** calls the `reopenMeeting` mutation, which allows one
more capture session on a meeting that exists and is not being captured, even
one shown as **Done**. `--id` is the meeting ID or the link to the meeting's
page. It prints the session number and where the session starts on the
transcript timeline; a streaming client then continues the meeting by streaming
with the meeting ID as its `callId` and that number as `sessionNumber` in its
START frame (see
[Continuing an existing meeting](websocket-streaming-api.md#continuing-an-existing-meeting)).
The meeting stays as it is until that session's START arrives. While a session
allowed in the last 15 minutes has not started, a repeat `lma meetings reopen`
by the same caller prints the same session number, and a reopen by another
caller, or a Virtual Participant rejoin, is refused (`MeetingInProgress`);
after that the session is taken as abandoned and the next reopen allows the
next number.
A refusal is printed with its type (`MeetingNotFound`, `Unauthorized`,
`TranscriptDeleted`, `MeetingInProgress`, `MeetingChanged` or `BadRequest`),
and the command exits with status 1. Options: `--stack-name`, `--region`,
`--json`; a `--stack-name` or `--region` given before `meetings` is used over
`LMA_STACK_NAME` and `AWS_DEFAULT_REGION` in the environment, as for
[`lma meetings delete`](#lma-meetings-delete--delete-meetings-by-label).

`lma vp rejoin` and `lma meetings reopen` call mutations that accept IAM
callers only when they sign with an **assumed role** (an SSO or role profile,
or a role on an instance or in CI); with an IAM user's access keys the server
refuses them. A role is accepted as a backend role, which may rejoin any
Virtual Participant and reopen any meeting, as it may end any Virtual
Participant; the meeting records the role's ARN as who reopened it.

### `lma meetings delete` — Delete Meetings by Label

Deletes every meeting that carries the given [labels](meeting-context-and-checklist.md),
for example all the meetings of one engagement when it ends. It is a **dry run
by default**: it lists the meetings it would delete and changes nothing.

```bash
# List what would be deleted
lma meetings delete --label engagement=acme --user-name jdoe@example.com

# Delete it
lma meetings delete --label engagement=acme --user-name jdoe@example.com --confirm

# Every label has to match
lma meetings delete --label engagement=acme --label phase=discovery \
                    --user-name admin@example.com --confirm
```

| Option | Description |
|--------|-------------|
| `--label KEY=VALUE` | A label the meetings carry. Repeat it to require several; a meeting has to carry every one, with the same value. Required |
| `--user-name TEXT` | The LMA user to act for, by email or Cognito user name (env `LMA_USER_NAME`). If the user is in the Admin group, the selection is every user's matching meetings; otherwise only the matching meetings they own. Required |
| `--confirm` | Delete the meetings. Without it nothing is deleted |
| `--json` | Print the result as JSON |

Each meeting is deleted on its own through the same per-meeting delete path as
the meetings list and the meeting page (the meeting controls function's
`deleteMeetings`), which checks again that the user owns the meeting or is an
Admin. So everything that deleting a meeting removes goes with it: the meeting
record and summary, the transcript, key frames, recordings, chat attachments,
consent record and evidence, notifications, meeting archives and Virtual
Participant records. See
[Deleting a meeting](privacy-and-data-handling.md#deleting-a-meeting) for the
full list and for the copies it does not reach, such as the DynamoDB tables'
point-in-time recovery (`MeetingDataPointInTimeRecoveryDays`, 35 days by default).

A meeting that is still in progress (`STARTED` or `TRANSCRIBING`) is never
deleted: it is listed as skipped, and the command can be run again after it
ends. A meeting the delete path does not delete is named with the reason, the
rest are still deleted, and the command prints the final count (*Deleted 4 of
5 meeting(s) from stack LMA in us-east-1; 1 failed*) and exits with status 1.

Its first line names the stack, Region and AWS account it acts on, in the dry
run and with `--confirm`, and `--json` includes them as `stack`, `region` and
`account`; check them before confirming. A `--stack-name` or `--region` given
before `meetings` (`lma --stack-name LMA-team meetings delete ...`) is used over
`LMA_STACK_NAME` and `AWS_DEFAULT_REGION` in the environment; one given after
`delete` is used over both. The meetings are found by
reading every meeting's list entry, with no date limit, so a large deployment
takes longer to search.

The command acts with your AWS credentials, which are what allow it at all;
`--user-name` decides whose meetings are selected. It needs:

| Action | Resource | Used for |
|--------|----------|----------|
| `cloudformation:DescribeStackResource` | The LMA stack and its AI stack | Finding the meetings table |
| `cognito-idp:AdminGetUser`, `cognito-idp:ListUsers`, `cognito-idp:AdminListGroupsForUser` | The LMA user pool | Looking up the user and whether they are an Admin |
| `dynamodb:Query`, `dynamodb:BatchGetItem` | The meetings table and its `TypeDateIndex` | Finding the meetings and their labels |
| `lambda:InvokeFunction` | The AI stack's `MeetingControlsResolverFunction` (`<stack-name>-MeetingControlsLambda-img`, or `<stack-name>-MeetingControlsLambda` on a stack of release 0.4.2 or earlier), found with `cloudformation:DescribeStackResource` | Deleting, with `--confirm` only |

It is not offered as an MCP tool.

> The underlying SDK methods are documented under [`client.meetings`](lma-sdk.md#clientmeetings--meetings-by-label).

### `lma users list` — List Users for an Access Review

Lists every user of the stack's Cognito user pool with their email, role
(`Admin`, `User` or `Participant`), Cognito status, whether the account is enabled, when it was
created, when the user last signed in and when they were last active, for a
periodic user access review.

```bash
# A table in the terminal
lma users list

# A CSV file to attach to the review
lma users list --format csv --output lma-users.csv

# JSON, with the stack, Region, account, user pool and time of the export
lma --stack-name LMA-team users list --format json > lma-users.json
```

| Option | Description |
|--------|-------------|
| `--format table\|json\|csv` | Output format (default `table`) |
| `--output PATH`, `-o` | Write the `json` or `csv` output to this file instead of standard output |
| `--stack-name`, `--region` | The stack and Region, as for [`lma meetings delete`](#lma-meetings-delete--delete-meetings-by-label) |

The CSV columns are `email`, `username`, `role`, `status`, `enabled`
(`true`/`false`), `created_at`, `last_sign_in_at` and `last_active_at`; times
are ISO 8601 in UTC. The table has the same information, with a **Last active**
column beside **Last sign-in**.

The last sign-in is the user's last **interactive** sign-in, which the Cognito
stack's PostAuthentication trigger records: a session the web UI renews with a
refresh token does not update it. See
[Last sign-in](user-management.md#last-sign-in) for exactly what is recorded. A
user with no recorded sign-in (none since the feature was deployed) shows
`Not recorded` in the table and the CSV, and `null` in JSON. If the times cannot
be read at all (a stack not yet updated to a version that records them, or a
missing permission), every user shows `Unavailable` (`null` in JSON, with
`last_sign_in_available: false` and `last_sign_in_unavailable_reason`), a warning
saying why is printed on standard error, and the users are still listed.

The last active time is the user's latest sign-in, token renewal (about hourly
while a client such as the web UI is open) or use of their MCP API key, each
recorded at most once every 15 minutes, so it is accurate to within about an hour
for a signed-in client and 15 minutes for an API key. See
[Last active](user-management.md#last-active) for what is and is not counted. It
shows `Not recorded`, `Unavailable` or `null` in the same cases as the last
sign-in; a user active only through an API key can have a last active time and no
last sign-in.

The command acts with your AWS credentials, not as an LMA user, so it does not
need membership of the `Admin` group, but it needs:

| Action | Resource | Used for |
|--------|----------|----------|
| `cloudformation:DescribeStacks` | The LMA stack | Finding the user pool in the stack's outputs |
| `cloudformation:DescribeStackResource` | The LMA stack and its Cognito stack (`COGNITOSTACK`) | Finding the sign-in table, `UserSignInTable` |
| `cognito-idp:ListUsers`, `cognito-idp:ListUsersInGroup` | The LMA user pool | Listing the users and the members of the `Admin` group |
| `dynamodb:BatchGetItem` | The sign-in table | Reading the last sign-in and last active times |
| `kms:Decrypt` | The stack's customer-managed key, through DynamoDB | Reading the encrypted table, where the key policy leaves that to IAM |

The account in the output comes from `sts:GetCallerIdentity`. If the sign-in
table cannot be read, the users are still listed, with the times `Unavailable`.

> The underlying SDK method is documented under [`client.users`](lma-sdk.md#clientusers--users-for-an-access-review).

### `lma load` — Load Simulator (plugin)

The `lma load` subcommand tree is provided by the **LMA Load Simulator** package (`utilities/load-simulator/`). It registers itself with the `lma` CLI through the `lma_cli.plugins` entry-point group, so once both packages are installed alongside each other it appears as a first-class subcommand of `lma`.

```bash
# Install the load simulator (in addition to lma-sdk + lma-cli)
pip install -e utilities/load-simulator

# Or with optional driver extras (websocket audio resampling, upload pipeline)
pip install -e 'utilities/load-simulator[all]'

# Verify
lma load --help
```

Available scenarios (each tagged with a `--run-id` for deterministic teardown):

| Subcommand | Purpose |
|------------|---------|
| `lma load concurrent` | Drive N simultaneous meetings via `--driver kinesis\|upload\|websocket\|vp` |
| `lma load backfill` | Fabricate N historical meetings spread over the last Y days (synthetic or real Cognito users for RBAC-at-scale testing) |
| `lma load rbac` | Provision N synthetic Cognito users + latency-sweep `listCalls` / `getCallCount` |
| `lma load cleanup` | Delete every synthetic resource (meetings, VPs, users, S3 orphans) for a given `--target-run-id` (or `*`) |
| `lma load stack-info` | Print the CloudFormation resources the simulator resolved — handy for debugging |

The simulator can also be invoked standalone as `lma-load <subcommand>` if you have not installed `lma-cli`.

For the full reference (driver matrix, cost/quota guardrails, observability dashboard, synthetic-user provisioning, safety rails, and example fixtures), see the [LMA Load Simulator README](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/utilities/load-simulator/README.md).

## CLI Plugins

The `lma` CLI auto-discovers any installed Python package that declares a Click command under the `lma_cli.plugins` entry-point group. This is how `lma load ...` is contributed by the Load Simulator package; the same mechanism can be used for any third-party command tree.

```toml
# pyproject.toml of your plugin package
[project.entry-points."lma_cli.plugins"]
mything = "my_pkg.cli:my_command"   # registers `lma mything ...`
```

Plugin failures are logged but never crash the CLI — if a plugin fails to import, its commands simply don't appear under `lma --help`.

## Global Options


```bash
lma --region us-west-2 status                  # Override AWS region
lma --profile prod outputs                     # Use specific AWS profile
lma --stack-name MyLMA status                  # Override stack name
lma -v publish --source-dir . --region us-east-1  # Verbose logging
```

### Region resolution

A command's Region is, in order: a `--region` given on the command line, after
the subcommand or before it (`lma --region us-east-1 deploy ...`); then
`AWS_DEFAULT_REGION`; then the Region of the AWS CLI profile (`--profile` or
`AWS_PROFILE`). `lma publish` and `lma deploy --from-code` build everything in
the Region chosen this way: the S3 and CloudFormation clients, the artifact
bucket (`<bucket-basename>-<region>`), every packaged template URL, and the
`aws`, `sam` and stack build scripts they run, which are given that Region with
`--region` and in `AWS_REGION` and `AWS_DEFAULT_REGION`. A profile or
environment whose default Region differs from `--region` therefore does not
change where artifacts are published.

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `LMA_STACK_NAME` | CloudFormation stack name | `LMA` |
| `AWS_DEFAULT_REGION` | AWS region | `us-east-1` |
| `AWS_PROFILE` | AWS CLI profile | (default chain) |

## Typical Workflows

### Quick Deploy (from public template)

```bash
# Deploy the latest published LMA — auto-selects template for your region
lma deploy --stack-name MyLMA --admin-email user@example.com --wait
```

### Developer Workflow (from local code)

```bash
# 1. Check prerequisites
lma check-prereqs

# 2. Build and deploy from local source code in one step
lma deploy --stack-name MyLMA --from-code . --admin-email user@example.com --wait

# 3. Get the CloudFront URL
lma outputs

# 4. View logs
lma logs --list
lma logs FetchTranscript --since 30
```

### Manual Publish + Deploy

```bash
# 1. Publish artifacts to S3
lma publish --source-dir . --region us-east-1

# 2. Deploy using the published template URL
lma deploy --stack-name MyLMA --template-url <template-url> --wait

# 3. Monitor status
lma status
```

### Monitor an In-Progress Deployment

```bash
# If a deploy is already running, this auto-detects and monitors it
lma deploy --stack-name MyLMA --wait
```

## Future Commands (Phase 2+)

| Command | Description | Phase |
|---------|-------------|-------|
| `lma meetings list` | List meetings | 2 |
| `lma meetings get <id>` | Get meeting details | 2 |
| `lma transcript get <id>` | Get transcript | 2 |
| `lma ask "<question>"` | Ask meeting assistant | 4 |
| `lma stream start` | Stream audio | 4 |

> Virtual Participant join/leave/list is already shipped — see [`lma vp`](#lma-vp--virtual-participant-operations). Load testing is provided by the [`lma load`](#lma-load--load-simulator-plugin) plugin.

## Architecture

The CLI is built with [Click](https://click.palletsprojects.com/) and [Rich](https://rich.readthedocs.io/), following the same patterns as the IDP CLI:

```
lma_cli/
├── cli.py           # Main entry point, Click group + plugin loader
├── formatters.py    # Rich output helpers (tables, panels, colours)
└── commands/
    ├── publish.py   # publish, check-prereqs, list-stacks
    ├── stack.py     # status, outputs, deploy, delete, logs
    └── vp.py        # vp create / get / end / list
```

External plugins (e.g. `utilities/load-simulator/lma_load/cli.py`, which contributes `lma load ...`) are auto-registered via the `lma_cli.plugins` entry-point group — see [CLI Plugins](#cli-plugins).

All AWS operations go through the LMA SDK — the CLI only handles UX/formatting.

