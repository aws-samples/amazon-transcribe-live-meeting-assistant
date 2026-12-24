---
title: "LMA SDK — Python SDK for AWS Live Meeting Assistant"
---

# LMA SDK — Python SDK for AWS Live Meeting Assistant

## Overview

The **LMA SDK** (`lma-sdk`) is a Python SDK that provides programmatic access to AWS Live Meeting Assistant operations. It is the shared foundation used by both the [LMA CLI](lma-cli.md) and (eventually) the LMA MCP server.

The SDK follows the same architecture as the [IDP SDK](https://github.com/aws-samples/generative-ai-idp-on-aws), with a client → operations → core layered design.

## Installation

```bash
# From the project root
pip install -e lib/lma_sdk

# Or with dev dependencies
pip install -e "lib/lma_sdk[dev]"
```

## Quick Start

```python
from lma_sdk import LMAClient

# Initialize client (uses env vars or defaults)
client = LMAClient(stack_name="LMA", region="us-east-1")

# Stack operations
status = client.stack.status()
if status.exists:
    print(f"Stack: {status.stack.stack_name}")
    print(f"Status: {status.stack.status}")

# Get stack outputs
outputs = client.stack.outputs()
for key, output in outputs.items():
    print(f"{key}: {output.value}")

# Publish artifacts to S3
result = client.publish.publish(
    bucket_basename="my-lma-artifacts",
    prefix="lma",
    region="us-east-1",
)
print(f"Template URL: {result.template_url}")
print(f"Console URL: {result.console_url}")
```

## Configuration

The client reads configuration from multiple sources (in priority order):

1. **Explicit parameters**: `LMAClient(stack_name="...", region="...")`
2. **Environment variables**: `LMA_STACK_NAME`, `AWS_DEFAULT_REGION`, `AWS_PROFILE`
3. **Defaults**: stack_name=`"LMA"`, region=`"us-east-1"`

```python
# Using environment variables
import os
os.environ["LMA_STACK_NAME"] = "MyLMA"
os.environ["AWS_DEFAULT_REGION"] = "eu-west-1"
client = LMAClient()  # Uses env vars

# Using a specific AWS profile
client = LMAClient(profile="my-profile")

# Using a pre-configured boto3 session
import boto3
session = boto3.Session(profile_name="prod", region_name="us-west-2")
client = LMAClient(session=session)
```

## API Reference

### `LMAClient`

The main entry point. Provides access to operation namespaces.

```python
client = LMAClient(
    stack_name="LMA",           # CloudFormation stack name
    region="us-east-1",         # AWS region
    profile="default",          # AWS CLI profile (optional)
    session=None,               # Pre-configured boto3.Session (optional)
)
```

### `client.stack` — Stack Operations

| Method | Description | Returns |
|--------|-------------|---------|
| `status(stack_name=None)` | Get stack status | `StackStatusResult` |
| `outputs(stack_name=None)` | Get stack outputs | `dict[str, StackOutput]` |
| `deploy(template_url=..., parameters=...)` | Deploy/update stack | `StackDeployResult` |
| `delete(stack_name=None, wait=True)` | Delete stack | `StackDeleteResult` |
| `get_log_groups(stack_name=None)` | List CloudWatch log groups | `list[str]` |
| `tail_logs(log_group, since_minutes=15)` | Get recent log entries | `list[LogEntry]` |

### `client.publish` — Publish Operations

| Method | Description | Returns |
|--------|-------------|---------|
| `publish(bucket_basename, prefix, region, ...)` | Publish all artifacts to S3 | `PublishResult` |
| `available_stacks()` | List publishable stack names | `list[str]` |
| `check_prerequisites()` | Check publish prerequisites | `list[str]` (errors) |

### `client.api` — LMA API (and `client.appsync`)

SigV4-signed calls to the LMA API with the calling IAM principal (your AWS
credentials). No Cognito sign-in is needed, but the principal must be allowed
to call the API (`appsync:GraphQL`, or `execute-api:Invoke` on the REST API's
IAM route). `client.appsync` is the same object, kept for existing callers.

The transport is `rest` when `LMA_API_URL` is set or the stack has the `ApiBaseUrl` output, and `appsync` for an older stack; `LMA_API_TRANSPORT` (or `transport=`) overrides it:

- `appsync`: the GraphQL operation is posted to the stack's AppSync endpoint.
- `rest`: the operation's root field and its arguments are posted to the REST API's IAM route, `POST <ApiBaseUrl>/iam/op/<field>`, and the answer is reduced to the operation's selection set, as AppSync answers. The base URL is `LMA_API_URL`, or the stack's `ApiBaseUrl` output. A document must select exactly one root field, without an alias; subscriptions are not sent.

| Method / property | Description | Returns |
|-------------------|-------------|---------|
| `graphql(query, variables=None, operation_name=None, timeout_s=30.0)` | Run a GraphQL query or mutation on the configured transport; the response's `data` | `dict` |
| `call(field, arguments=None, timeout_s=30.0)` | One root field through the REST API whatever the transport, answered with every field of its return type | the field's value |
| `transport` (property) | `appsync` or `rest` | `str` |
| `graphql_url` (property) | The AppSync URL from the CloudFormation outputs (`GraphqlApiUrl`, `AppSyncGraphqlUrl`, or the `LocalUITestingEnv` blob) | `str` |
| `api_url` (property) | The REST API's base URL (`LMA_API_URL`, else the `ApiBaseUrl` output) | `str` |

```python
data = client.api.graphql(
    "query ($c: ID!) { getCall(CallId: $c) { CallId Status } }",
    {"c": call_id},
)
print(data["getCall"])

call = client.api.call("getCall", {"CallId": call_id})  # REST API only
```

Raises `LMAApiError` (a subclass of `LMAAppSyncError`, so existing handlers still catch it) when the API answers with errors or a non-2xx status, and `LMAConfigurationError` when a URL or AWS credentials cannot be resolved, the transport is unknown, or the REST API cannot serve the document.

### `client.vp` — Virtual Participant Operations

Programmatic CRUD + launch flow for LMA Virtual Participants. Mirrors what
the LMA Web UI's `EmbedVpLoader` component does, but using SigV4 and the
Python SDK (no Cognito login required). The lifecycle is:

1. `createVirtualParticipant` AppSync mutation writes a row in
   `VirtualParticipantTable` with status `INITIALIZING`.
2. `stepfunctions:StartSyncExecution` is invoked on the LMA VP scheduler
   Express state machine to place an ECS task that joins the meeting.
3. (Optionally) `getVirtualParticipant` is polled until the scribe
   reports the first non-`INITIALIZING` status update — the most reliable
   way to detect ECS placement failures.

| Method | Description | Returns |
|--------|-------------|---------|
| `create(meeting_name, platform, meeting_id, meeting_password="", user_name=None, wait=True, timeout_s=120.0, poll_interval_s=2.0, as_user=None, use_zoom_credentials=None)` | Create + launch a VP and (by default) wait for it to leave `INITIALIZING`. `as_user` launches it for an LMA user (see below) | `VpLaunchResult` |
| `resolve_user(email_or_username)` | Look up an LMA user in the stack's Cognito user pool | `LmaUser` (`username`, `sub`, `email`) |
| `has_zoom_credentials(user_sub, required=False)` | Whether the user has stored Zoom credentials | `bool` |
| `get(vp_id)` | Fetch a VP row by id | `VpRow` |
| `end(vp_id, reason="SDK requested termination", ended_by="SDK")` | End (stop) a running VP | `VpRow` |
| `rejoin(vp_id)` | Send a VP that has left back into the same meeting, as a further capture session ([Rejoin](virtual-participant.md#rejoin)); the launch joins as a guest unless the VP was scheduled by its owner | `VpRow` (with `sessionNumber`, `sessionTimeOffset`) |
| `list()` | List VPs visible to the calling IAM principal | `list[VpRow]` |
| `wait_for_launch(vp_id, timeout_s=120.0, poll_interval_s=2.0)` | Poll until status leaves `INITIALIZING` | `VpRow` |
| `scheduler_state_machine_arn` (property) | Resolved ARN of the VP scheduler state machine (auto-derived from the stack) | `str` |

```python
result = client.vp.create(
    meeting_name="Weekly sync",
    platform="ZOOM",
    meeting_id="1234567890",
    meeting_password="",
    user_name="lma-bot",
    wait=True,
)
print(result.id, result.status, result.call_id, result.elapsed_ms)

# Later — list, fetch, end
for row in client.vp.list():
    print(row.id, row.status)

client.vp.end(result.id, reason="Test complete")
```

Raises `LMAVirtualParticipantError` on any failure (AppSync error, SFN
`FAILED`, placement failure, or — when `wait=True` — failure to launch
within `timeout_s`). Failed launches are best-effort cleaned up to avoid
orphan `INITIALIZING` rows in the UI.

By default the VP row is owned by the calling IAM principal, and the VP
starts with a fresh browser profile and joins Zoom as a guest. Passing
`as_user="alice@example.com"` (an email or Cognito user name) launches it
for that LMA user instead, with the same values the Web UI sends: the row's
owner is the user's Cognito user name, and the user's `sub` is passed to
the VP so it restores their saved browser profile. For Zoom meetings the VP
also signs in with the user's stored Zoom credentials when they exist;
`use_zoom_credentials=True` requires them and `False` skips them. The result
carries `owner`, `user_sub` and `zoom_credentials_used`. The extra IAM
permissions this needs are listed under
[`lma vp create --as-user`](lma-cli.md#launching-a-vp-for-an-lma-user---as-user).

```python
result = client.vp.create(
    meeting_name="Weekly sync",
    platform="ZOOM",
    meeting_id="1234567890",
    as_user="alice@example.com",
)
print(result.owner, result.zoom_credentials_used)
```

### `client.meetings` — Meeting Operations

| Method | Description | Returns |
|--------|-------------|---------|
| `reopen(call_id)` | Allow one more capture session on an existing meeting (`reopenMeeting`). `call_id` is the meeting ID or a link to the meeting's page | `MeetingSession` (`call_id`, `session_number`, `session_offset_seconds`, `reopened_at`) |

```python
from lma_sdk.exceptions import LMAAppSyncError

try:
    session = client.meetings.reopen("Weekly sync - 2026-11-19-10:00:00.000")
except LMAAppSyncError as err:
    print(err.error_type, err)   # e.g. MeetingInProgress, and the server's message
else:
    # Stream with callId=session.call_id and "sessionNumber": session.session_number
    print(session.session_number, session.session_offset_seconds)
```

A streaming client continues the meeting by streaming with the meeting ID as
its `callId` and `session_number` as `sessionNumber` in its START frame (see
[Continuing an existing meeting](websocket-streaming-api.md#continuing-an-existing-meeting)).
A refusal is raised as `LMAAppSyncError` with the server's message; its
`error_type` is `MeetingNotFound`, `Unauthorized`, `TranscriptDeleted`,
`MeetingInProgress`, `MeetingChanged` or `BadRequest`. `client.vp.rejoin`
raises the server's refusal as `LMAAppSyncError` too. The same `client.meetings`
also finds and deletes meetings by their labels; see
[`client.meetings` — Meetings by Label](#clientmeetings--meetings-by-label).

`client.vp.rejoin` and `client.meetings.reopen` call mutations that accept IAM callers only when they sign with an **assumed role** (an SSO or role profile, or a role on an instance or in CI); with an IAM user's access keys the server refuses them. A role is accepted as a backend role, which may rejoin any Virtual Participant and reopen any meeting, as it may end any Virtual Participant; the meeting records the role's ARN as who reopened it.

### `client.meetings` — Meetings by Label

Finds the meetings that carry given [labels](meeting-context-and-checklist.md)
and deletes them, the operations behind
[`lma meetings delete`](lma-cli.md#lma-meetings-delete--delete-meetings-by-label).

```python
from lma_sdk.operations.meetings import parse_labels

labels = parse_labels(["engagement=acme"])        # {"engagement": "acme"}

# The meetings jdoe may delete that carry every label: their own, or every
# user's when jdoe is in the Admin group.
for meeting in client.meetings.find_by_labels(labels, as_user="jdoe@example.com"):
    print(meeting.call_id, meeting.owner, meeting.status)

# A dry run unless confirm=True
result = client.meetings.delete_by_labels(labels, as_user="jdoe@example.com", confirm=True)
print(len(result.deleted), result.failed, result.skipped_in_progress)
```

`delete_by_labels` deletes each meeting through the meeting controls function's
`deleteMeetings`, the per-meeting delete path the meetings list uses, so every
part of the meeting is removed. A meeting in progress is never deleted and is
returned in `skipped_in_progress`; a meeting that could not be deleted is in
`failed` with the reason, and the rest are still deleted. The permissions it
needs are listed under the CLI command.

### `client.users` — Users for an Access Review

Lists the stack's users with their role, status, last sign-in and last active time, the operation
behind [`lma users list`](lma-cli.md#lma-users-list--list-users-for-an-access-review).

```python
review = client.users.list()
if not review.last_sign_in_available:
    print("Last sign-in times unavailable:", review.last_sign_in_unavailable_reason)
for user in review.users:
    # last_sign_in_at / last_active_at are None when nothing is recorded
    print(user.email, user.role, user.status, user.enabled, user.created_at,
          user.last_sign_in_at, user.last_active_at)
```

The role is `Admin` for a member of the `Admin` group and `User` otherwise. The
last sign-in is the user's last interactive sign-in as the Cognito stack records
it (see [Last sign-in](user-management.md#last-sign-in)). The last active time is
the user's latest sign-in, token renewal or MCP API key use, recorded at most once
every 15 minutes (see [Last active](user-management.md#last-active)). When the
sign-in table cannot be found or read, the users are still returned, every
`last_sign_in_at` and `last_active_at` is `None` and `last_sign_in_available` is
`False`. The permissions it needs are
listed under the CLI command.

### Data Models

All models are Pydantic `BaseModel` subclasses defined in `lma_sdk.models`:

- **`StackInfo`** — Stack name, status, outputs, parameters, tags
- **`StackOutput`** — Output key, value, description
- **`StackStatusResult`** — success, exists, stack info
- **`StackDeployResult`** — success, status, console URL, outputs
- **`StackDeleteResult`** — success, message
- **`LogEntry`** — timestamp, message, log stream
- **`PublishResult`** — success, per-stack results, template URL, console URL
- **`StackPublishResult`** — per-stack success, skipped, duration
- **`PublishConfig`** — bucket, prefix, region, stacks, force
- **`VpRow`** — Virtual Participant row from AppSync (id, meeting fields, status, CallId, owner, VNC info)
- **`VpLaunchResult`** — Result of `client.vp.create(...)` (id, status, call_id, elapsed_ms, sfn_execution_arn, …)
- **`MeetingSession`** — Result of `client.meetings.reopen(...)` (call_id, session_number, session_offset_seconds, reopened_at)
- **`VpStatus`** — Enum of VP lifecycle states (`INITIALIZING`, `JOINING`, `JOINED`, `ACTIVE`, `COMPLETED`, `ENDED`, `FAILED`, …)
- **`MeetingRef`** — A meeting `client.meetings` found (call_id, owner, created_at, status, labels, and its list entry's keys)
- **`MeetingDeleteResult`** — Result of `client.meetings.delete_by_labels(...)` (dry_run, user, scope, matched, skipped_in_progress, deleted, failed)
- **`UserRecord`** — A user `client.users.list()` found (username, email, role, status, enabled, created_at, last_sign_in_at, last_active_at)
- **`UserList`** — Result of `client.users.list()` (stack, region, account, user_pool_id, generated_at, last_sign_in_available, last_sign_in_unavailable_reason, users)


### Exceptions

All exceptions inherit from `LMAError`:

```python
from lma_sdk.exceptions import (
    LMAError,                     # Base exception
    LMAConfigurationError,        # Invalid SDK configuration
    LMAStackError,                # CloudFormation operation failure
    LMAPublishError,              # Artifact publish failure
    LMAResourceNotFoundError,     # AWS resource not found
    LMAValidationError,           # Input validation failure
    LMAAuthError,                 # Authentication failure
    LMATimeoutError,              # Operation timeout
    LMAAppSyncError,              # LMA API call failure (AppSync or REST)
    LMAApiError,                  # The same, raised by client.api (a subclass)
    LMAVirtualParticipantError,   # Virtual Participant operation failure
)
```

## Architecture

```
lma_sdk/
├── __init__.py                  # Public API: LMAClient, exceptions
├── client.py                    # LMAClient — main entry point
├── exceptions.py                # Exception hierarchy
├── models/                      # Pydantic data models
│   ├── stack.py                 # StackInfo, StackOutput, etc.
│   ├── publish.py               # PublishResult, PublishConfig, etc.
│   └── virtual_participant.py   # VpRow, VpLaunchResult, VpStatus
├── operations/                  # Thin namespace wrappers (public API)
│   ├── stack.py                 # StackOperations
│   ├── publish.py               # PublishOperations
│   ├── api.py                   # ApiOperations (client.api: AppSync or REST, SigV4)
│   ├── appsync.py               # AppSyncOperations, the same class (client.appsync)
│   └── virtual_participant.py   # VirtualParticipantOperations
└── _core/                       # Core implementations (internal)
    ├── stack.py                 # StackManager
    └── publish.py               # Publisher, prerequisites, change detection
```

**Design principles** (same as IDP SDK):
- **Operations** are thin wrappers that delegate to `_core` implementations
- **Models** use Pydantic for validation and serialization
- **Client** lazy-loads operation namespaces to avoid circular imports
- **Core** modules handle all AWS API calls via the client's boto3 session

## Future Phases

- **Phase 2**: Meeting operations (`client.meeting.list()`, `client.transcript.get()`)
- **Phase 4**: Audio streaming, assistant/chat, MCP server integration

> Virtual Participant (`client.vp.create / get / end / list`) is shipped — see [`client.vp`](#clientvp--virtual-participant-operations). The companion [LMA Load Simulator](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/utilities/load-simulator/README.md) is built on top of the SDK and is exposed as `lma load …` via the [CLI plugin mechanism](lma-cli.md#cli-plugins).

