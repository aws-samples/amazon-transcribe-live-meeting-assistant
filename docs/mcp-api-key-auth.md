---
title: "MCP API Key Authentication"
deployment: [cloud, local]
---

# MCP Server API Key Authentication

## Overview

LMA's MCP server supports two authentication methods, both deployed automatically when MCP is enabled:

1. **3LO (OAuth)** via Cognito + BedrockAgentCore Gateway — for interactive clients like Amazon Quick Suite; serves the seven original tools for the signed-in user (see [Connecting with a User Identity](#connecting-with-a-user-identity))
2. **API Key** via REST API Gateway + Lambda authorizer — for headless/programmatic MCP clients, or Quick Suite via bearer token

Users generate personal API keys from the LMA UI (MCP Servers Configuration page). The API key endpoint speaks the full MCP JSON-RPC 2.0 protocol (streamable HTTP), so standard MCP clients can connect directly.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     MCP Clients                             │
│  (Quick Suite, Claude Desktop, curl, custom clients)        │
└──────────┬──────────────────────────┬───────────────────────┘
           │ OAuth (3LO)              │ API Key (Bearer / x-api-key)
           ▼                          ▼
┌─────────────────────┐   ┌──────────────────────────────┐
│ BedrockAgentCore    │   │ REST API Gateway             │
│ Gateway (CUSTOM_JWT)│   │ (REQUEST authorizer)         │
└─────────┬───────────┘   └──────────┬───────────────────┘
          │                          │
          │                ┌─────────▼──────────────┐
          │                │ MCPApiKeyAuthorizer     │
          │                │ Lambda                  │
          │                │ - Checks Authorization: │
          │                │   Bearer or x-api-key   │
          │                │ - SHA-256 hash → DynamoDB│
          │                │ - Returns user context   │
          │                └─────────┬───────────────┘
          │                          │
          ▼                          ▼
┌─────────────────────────────────────────────────────────────┐
│                MCPServerAnalyticsFunction                    │
│  - BedrockAgentCore path: interceptor hands on the token;   │
│    tool call for the token's user, groups from user pool    │
│  - API Gateway path: full MCP JSON-RPC 2.0 protocol         │
│    (initialize, tools/list, tools/call, ping)               │
│  - UBAC enforced on both paths                              │
└─────────────────────────────────────────────────────────────┘
```

## Connecting with a User Identity

Every tool the MCP server exposes is scoped to the calling user: a request returns that user's meetings, and the scope widens to all meetings in the account only for a member of the **Admin** group. `MCPServerAnalyticsFunction` therefore resolves a caller from each request and refuses the request when it cannot.

- **API key path** — the caller is `requestContext.authorizer.userId`, `username` and `isAdmin`, which the REQUEST authorizer put there after resolving the API key. A request without that context is answered with `403` and a message naming the API key endpoint.
- **OAuth (3LO) path** — the BedrockAgentCore Gateway (`MCPServerEndpoint`) admits only an access token that Cognito issued to the `MCPServerClientId` app client. `MCPServerAnalyticsFunction` is also the gateway's REQUEST interceptor: for each request the gateway gives it the request headers, and it hands the caller's `Authorization` header back to the gateway, which passes it to the function's tool invocation in the Lambda client context (`bedrockAgentCorePropagatedHeaders`). The tool's arguments arrive as the event, and nothing in them is read as the caller. Before any tool runs, the function verifies the token again (its signature against the user pool's signing keys, the issuer, the expiry, that it is an access token, and that it was issued to `MCPServerClientId`), then reads the user named by the token from the user pool: the account must exist, be enabled and carry the token's `sub`, and the user's role comes from the groups the user pool holds for them now. A call is answered with `403` when the token is missing or does not verify, or when the account check fails, and with `403` and a message about the role when that role has no MCP access (Participant). When the user pool or its signing keys cannot be read at that moment, the call is answered with `503` and a message to try again; when the check fails for any other reason (a configuration or coding fault), it is answered with a plain `500` that carries no error detail. No tool runs in either case.

Both paths serve the signed-in user's own meetings and those shared with them, and every meeting for an Admin. The OAuth path serves the seven original tools; the `MCPServerApiKeyEndpoint` REST endpoint, with a personal API key, serves every tool. See [Key Generation Flow](#key-generation-flow) and [Connecting from Quick Suite](#connecting-from-quick-suite).

## Request Flow (API Key Path)

```
MCP client connects to REST API Gateway endpoint
  → POST with Authorization: Bearer <key> (or x-api-key: <key>)
  → REQUEST authorizer Lambda invoked (no IdentitySource — always invoked)
    → Extracts token from Authorization header (strips "Bearer ") or x-api-key header
    → SHA-256 hashes the token
    → Looks up hash in MCPApiKeysTable (DynamoDB)
    → Reads the key owner's current Cognito groups (AdminListGroupsForUser)
      and denies unless the owner exists and their role is Admin or User
    → Records the key's last use and the owner's last activity (at most once
      every 15 minutes per key; see Last used below)
    → Returns IAM Allow policy + { userId, username, isAdmin, role, scope } in context
  → MCPServerAnalyticsFunction receives API Gateway proxy event
    → Detects JSON-RPC 2.0 message (jsonrpc + method fields in body)
    → Routes to MCP protocol handler:
      - initialize → returns server capabilities + protocolVersion
      - notifications/initialized → empty 200 acknowledgment
      - tools/list → returns the tool definitions the key's scope allows
      - tools/call → refuses a tool the key's scope does not allow, otherwise
        routes to the tool implementation and returns the MCP result
      - ping → returns empty result
    → User context from authorizer enforces UBAC on tool calls
```

## Key Generation Flow

```
User chooses a scope and clicks "Generate API Key" on the MCP Servers Configuration page
  → LMA API mutation: generateMCPApiKey(scope: "read" | "read-write")
  → MCPApiKeyManagerFunction Lambda
    → Verifies user doesn't already have a key (queries UserIdIndex GSI)
    → Generates key: "lma_" + uuid4
    → SHA-256 hashes the key
    → Stores in DynamoDB: { KeyHash (PK), UserId, Username, UserSub, IsAdmin, CreatedAt, KeyPrefix, Enabled, Scope }
    → Returns plaintext key and its scope to user (shown once in modal with copy-to-clipboard)
```

## Key Scopes

A new API key is generated with one of two scopes. A key created before keys had scopes has the third, `legacy`:

| Scope | UI label | What a client using the key may call |
|-------|----------|--------------------------------------|
| `read` (the default for a new key) | **Read only** | The tools whose MCP annotations declare `readOnlyHint: true`: searching and reading meetings, transcripts, summaries, guidance, costs and Virtual Participant status |
| `read-write` | **Read and write** | Every tool, including those that start, end, share, delete or otherwise change something |
| `legacy` (keys created before scopes; never assigned to a new key) | **Legacy (original tools)** | The seven original tools, including `schedule_meeting` and `start_meeting_now`, as before, and the read-only meeting tools. Not the meeting tools that change something |

A key created before keys had scopes has no `Scope` attribute and keeps working as it did. To use the meeting tools that change something, generate a key with the **Read and write** scope; the MCP Servers page says so beside a legacy key. A key's scope cannot be changed: revoke the key and generate a new one. The API key path offers a client only the tools its key may call in `tools/list`, and answers a call to any other tool with an MCP tool error that names the scope it needs; the tool does not run. A request whose body is a tool's arguments rather than a JSON-RPC message is held to the key's scope in the same way, and refused with HTTP `403`. Being in the **Admin** group does not widen what a `read` or `legacy` key may do.

The scope applies to the API key endpoint. A legacy key keeps `schedule_meeting` and `start_meeting_now` with their original arguments: their meeting preparation arguments (`labels`, `audience`, `context`, `checklist`, `shareWith`, `summaryProfile`, `guidance`, `participants`) need a read-write key. The API key endpoint offers the full tool set. The OAuth (3LO) gateway path lists the seven original tools, with their original arguments (without the meeting preparation arguments; the `labels` and `audience` filters of `list_meetings` are not in its schema either), for the signed-in user (see [Connecting with a User Identity](#connecting-with-a-user-identity)); any other tool is answered with "not available on this endpoint". Only the arguments are held back, on the OAuth path and on a legacy key: both get the tools' current answers, such as the pages of `get_meeting_transcript` with `format: json`, the `meetingId` in the Virtual Participant tools' answers and the newer `list_meetings` fields.

## Access to Meetings

Scope decides which tools a key may call; access decides which meetings each tool acts on. Every meeting tool answers the callers the meeting page answers (the `getCall` rule): a member of the **Admin** group, the meeting's owner, or a user the meeting is shared with. `get_meeting_summary`, `get_meeting_transcript` and `list_meetings` apply the same rule. A few operations narrow it to the meeting's owner or an Admin, as the meeting page does: deleting a meeting, changing who it is shared with, and reading its consent evidence images (the `consent` section of `get_meeting_record`; `get_meeting_consent`, which returns the record without the images, answers everyone the meeting page's Consent section does). A Virtual Participant is read on the same rule against its own record, and changed (its schedule and meeting preparation edited with `update_scheduled_meeting`, or ended) by its owner or an Admin only. A meeting that does not exist and one the caller may not see are refused with the same message.

The server checks access itself before calling anything else, because it calls the LMA API and LMA's other Lambda functions with its own IAM role, which those treat as a trusted backend. Where a resolver Lambda decides access from the caller's identity (the meeting controls behind deleting and sharing, and the summary regenerator), the server invokes it directly with the MCP caller's identity, so that resolver's own rule applies as well.

## Files

| File | Purpose |
|------|---------|
| `lma-ai-stack/deployment/lma-ai-stack.yaml` | All CF resources: MCPApiKeysTable, MCPApiKeyAuthorizerFunction, MCPApiKeyManagerFunction, MCPApiKeyRestApi (REQUEST authorizer, no IdentitySource), MCPServerApiKeyEndpoint output (the three key operations are routed to MCPApiKeyManagerFunction in `lma_api/specs/api_routes.json`) |
| `lma-main.yaml` | MCPServerApiKeyEndpoint output (pass-through from nested stack) |
| `lma-ai-stack/source/api/schema.graphql` | MCPApiKey type, GenerateMCPApiKeyOutput type, generateMCPApiKey/revokeMCPApiKey mutations, listMCPApiKeys query |
| `lma-ai-stack/source/lambda_functions/mcp_api_key_authorizer/index.py` | REQUEST authorizer — accepts both `Authorization: Bearer` and `x-api-key` headers, hashes token, DynamoDB lookup, returns IAM policy + user context |
| `lma-ai-stack/source/lambda_functions/mcp_api_key_manager/index.py` | Resolver Lambda behind the LMA API's key operations — generate/list/revoke per-user API keys, one key per user enforced |
| `lma-ai-stack/source/lambda_functions/mcp_analytics/index.py` | MCP JSON-RPC 2.0 protocol handler (initialize, tools/list, tools/call, ping) for the API Gateway path, including the key scope check; on the BedrockAgentCore path, the gateway's REQUEST interceptor and the seven original tools, with the tool named in the Lambda context (see [Connecting with a User Identity](#connecting-with-a-user-identity)) |
| `lma-ai-stack/source/lambda_functions/mcp_analytics/gateway_identity.py` | The caller of a BedrockAgentCore Gateway call: the interceptor's answer, the propagated access token's verification and the user pool lookup of the account and its groups |
| `lma-ai-stack/source/lambda_functions/mcp_analytics/tool_definitions.py` | MCP definitions of the meeting tools, with the annotations the scope check reads |
| `docs/mcp-tools-reference.md` | Every tool, with an example request and answer for those that prepare, follow and close a meeting |
| `lma-ai-stack/source/lambda_functions/mcp_analytics/tools/access.py` | The access rule every meeting tool applies (see [Access to Meetings](#access-to-meetings)) |
| `lma-ai-stack/source/lambda_functions/mcp_analytics/tools/guidance.py` | `push_meeting_guidance` and `list_meeting_guidance`, as meeting notifications of category `guidance` |
| `lma-ai-stack/source/lambda_functions/mcp_analytics/tools/notifications.py` | `list_meeting_notifications` (see [Meeting Notifications](meeting-notifications.md)) |
| `lma-ai-stack/source/ui/src/graphql/mutations.js` | generateMCPApiKey, revokeMCPApiKey, listMCPApiKeys GraphQL operations |
| `lma-ai-stack/source/ui/src/components/mcp-servers-page/MCPApiKeySection.jsx` | Cloudscape UI component for key management |
| `lma-ai-stack/source/ui/src/components/mcp-servers-page/MCPServersPage.jsx` | Integrated MCPApiKeySection at top of page |
| `utilities/test-mcp-api-key.sh` | End-to-end test script for the API key endpoint |
| `docs/mcp-api-key-auth.md` | This document |

## MCP Protocol Support

The API key endpoint implements the MCP streamable HTTP transport (JSON-RPC 2.0 over HTTP POST). Supported methods:

| Method | Description |
|--------|-------------|
| `initialize` | Returns server info (name: `lma-mcp-server`; version: the LMA version the stack runs) and capabilities |
| `notifications/initialized` | Client acknowledgment, returns empty 200 |
| `tools/list` | Returns the definitions, with inputSchema and annotations, of the tools the key's scope allows |
| `tools/call` | Executes a tool by name with arguments, returns MCP content result; a tool the key's scope does not allow is refused with `isError: true` |
| `ping` | Health check, returns empty result |

### Tools Exposed

The **Scope** column is the key scope a tool needs; **Access** is who it answers for a given meeting or Virtual Participant (see [Access to Meetings](#access-to-meetings)). The MCP description of each tool that cannot be undone, or that returns sensitive content, says so.

| Tool | Scope | Access | Description |
|------|-------|--------|-------------|
| `search_lma_meetings` | read | own meetings (Admin: all) | Search transcripts/summaries with natural language |
| `get_meeting_transcript` | read | owner, shared, Admin | The whole transcript (`text` or `srt`), or, with `format: "json"`, the transcript page by page with a `nextToken`, also while the meeting runs; see [Reading a Transcript Page by Page](#reading-a-transcript-page-by-page) |
| `get_meeting_summary` | read | owner, shared, Admin | Get AI summary with action items and topics |
| `list_meetings` | read | owner, shared, Admin | List meetings with date, status, `labels` (all must match), `audience`, `updatedSince` and `endedSince` filters; each with its labels, audience, status, times, owner, `summaryReady` and Virtual Participant (`participant` matches no meeting LMA recorded) |
| `get_virtual_participant_status` | read | VP owner, shared, Admin | Poll a Virtual Participant's status, and read the `meetingId` of the meeting it started |
| `get_meeting_record` | read | owner, shared, Admin; `consent` owner and Admin only | The sections named in `include`: `details`, `summary`, `transcript`, `chat_links`, `key_frames`, `chat_attachments`, `recordings`, `consent` (default `details` and `summary`); see [Meeting Record Links](#meeting-record-links) |
| `get_meeting_cost` | read | owner, shared, Admin | The meeting's itemised cost estimate, as on its Cost panel |
| `get_meeting_agenda` | read | owner, shared, Admin | The agenda, with its source and who last changed it and when |
| `get_meeting_context` | read | owner, shared, Admin | The [meeting context](meeting-context-and-checklist.md), with who last changed it and when |
| `get_meeting_checklist` | read | owner, shared, Admin | The checklist items, each with its status, who set it, its evidence and note |
| `get_meeting_consent` | read | owner, shared, Admin | The consent record without its evidence images, in LMA's own values: mode, rule, status, the notices, the attestation and one entry per consent event |
| `list_meeting_guidance` | read | owner, shared, Admin | The guidance given on a meeting, newest first |
| `list_meeting_notifications` | read | owner, shared, Admin | The meeting's notifications, of every category or one, oldest first, with `since` and a cursor; see [Meeting Notifications](meeting-notifications.md#reading-them-over-mcp) |
| `list_virtual_participants` | read | VP owner, shared, Admin | Virtual Participants the caller can see, newest first; optional `status` filter |
| `schedule_meeting` | read-write (or legacy) | caller | Schedule a future meeting with virtual participant, optionally with `labels`, `audience`, `context`, `checklist`, `shareWith` and `participants`. A meeting the caller has already scheduled is updated rather than scheduled twice; see [Scheduling a Meeting Again](#scheduling-a-meeting-again) |
| `start_meeting_now` | read-write (or legacy) | caller | Start a meeting immediately with virtual participant, with the same optional meeting preparation |
| `update_scheduled_meeting` | read-write | VP owner, Admin | Change a scheduled Virtual Participant's time, name, agenda, labels, audience, context, checklist, `shareWith` or `participants`, through the Edit form's write; refused within 5 minutes of the start |
| `update_meeting_agenda` | read-write | owner, shared, Admin | Replace a meeting's agenda, while it runs or after it has ended |
| `set_meeting_context` | read-write | owner, shared, Admin | Replace the meeting context |
| `set_meeting_checklist` | read-write | owner, shared, Admin | Replace the checklist; an item that stays keeps its progress unless `resetStatuses` |
| `update_checklist_item` | read-write | owner, shared, Admin | Set one item's status (recorded as the user's) or note |
| `update_meeting_metadata` | read-write | owner, shared, Admin | Replace the labels, set the audience, or both |
| `push_meeting_guidance` | read-write | owner, shared, Admin | Show a note on the meeting page; see [Meeting Guidance](#meeting-guidance) |
| `ask_meeting_assistant` | read-write | owner, shared, Admin | Ask the meeting assistant about one meeting, as the meeting page's assistant chat does; the answer is returned (or, when it takes longer than about 20 seconds, an id to fetch it by) and also added to the meeting's assistant conversation |
| `get_meeting_assistant_answer` | read | owner, shared, Admin | The answer to a question `ask_meeting_assistant` returned as pending, once it is stored |
| `regenerate_meeting_summary` | read-write | owner, shared, Admin | Generate the summary again; the new one replaces the current one, including edits, when it finishes |
| `share_meeting` | read-write | owner, Admin | Add email addresses to (`action: "add"`, the default), or remove them from (`"remove"`), the people the meeting is shared with |
| `end_meeting` | read-write | VP owner, Admin | End the meeting's Virtual Participant (the End button's path), which ends the meeting. A meeting streamed from a browser tab, the desktop app or the browser extension is ended where it is streamed |
| `end_virtual_participant` | read-write | VP owner, Admin | End a Virtual Participant by its id, or cancel one that is waiting for its scheduled launch; calling it again changes nothing (`alreadyEnded: true`) |
| `delete_meeting` | read-write | owner, Admin | Permanently delete a meeting and everything stored with it, as the meeting list's Delete does. Nothing is deleted unless `confirm` is `true` |

That is 29 tools, all on the API key endpoint; the OAuth endpoint serves the seven original ones (see [Connecting with a User Identity](#connecting-with-a-user-identity)). Arguments are camelCase (`meetingId`, `virtualParticipantId`), except the guidance and notification tools' `meeting_id`. Every tool declares the `readOnlyHint`, `destructiveHint` and `idempotentHint` annotations. Example requests and answers are in the [MCP Tools Reference](mcp-tools-reference.md).

Virtual Participants are started with `start_meeting_now` and `schedule_meeting`; there is no separate create tool.

### Scheduling a Meeting Again

An assistant often calls `schedule_meeting` more than once for the same meeting, for example when the invitation is updated with a new join link. When the caller already has a Virtual Participant that is waiting for its scheduled launch, with the same `meetingName` (compared trimmed and ignoring case) and a `scheduledTime` within one minute of the new one, `schedule_meeting` updates that Virtual Participant instead of scheduling a second one. It gives it the new `meetingPlatform`, `meetingId` and, when they are passed, `meetingPassword` and `agenda`; when the meeting ID changes and no password is passed, the stored password is removed, since it belonged to the meeting being replaced. The answer has the existing `virtualParticipantId` and `"action": "updated"`; a new Virtual Participant is answered with `"action": "created"`.

The update is the `updateScheduledVirtualParticipant` write the Virtual Participant page's Edit form makes, so its rules apply: a Virtual Participant that starts in less than 5 minutes cannot be changed, and the call then fails with that reason rather than scheduling a second one. Only the caller's own Virtual Participants are matched, an Admin's included; one that has started, finished or been cancelled is never matched, and a different name or time schedules a new one. Pass `allowDuplicate: true` to schedule a second Virtual Participant for the same meeting anyway.

The REST endpoint waits at most 29 seconds for an answer (the API Gateway integration limit). The meeting assistant can take longer than that to answer a question that needs several of its tools; the client then receives a gateway timeout, but the assistant still finishes, and its answer is added to the meeting's assistant conversation, where `get_meeting_transcript` with `format: "json"` and `includeAssistant: true` returns it.

Each tool reuses the code path the meeting page uses: the LMA API mutations `updateCallAgenda`, `updateCallMeetingContext`, `updateCallChecklist`, `updateCallChecklistItem`, `updateCallLabels`, `updateCallAudience`, `updateScheduledVirtualParticipant` and `endVirtualParticipant`, each selecting every field the meeting page's `onUpdateCall` subscription does, so open meeting pages show the change; the queries `getCallCost`, `getVideoKeyframes`, `getChatAttachments` and `getMeetingConsent`; the meeting controls Lambda behind `deleteMeetings` and `shareMeetings`; the summary regenerator behind `regenerateCallSummary`; and, for `ask_meeting_assistant`, the AsyncAgentAssistOrchestrator invoked with the same request the meeting page's chat sends. Sharing through the MCP server does not send the `onShareMeetings` notification that refreshes the recipients' open meeting lists; they see the meeting the next time their list loads.

### Reading a Transcript Page by Page

The server is a stateless Lambda behind a request/response endpoint, so it cannot stream lines to a client. `get_meeting_transcript` with `format: "json"` is read page by page instead, also while the meeting runs:

1. Call it with `meetingId` and `format: "json"`. It returns the meeting's final speech and meeting-chat segments so far (up to `maxSegments`, default 500, at most 2000), a `nextToken`, the `meetingStatus` and, while the meeting is live, `pollAfterSeconds`.
2. Call it again with the `nextToken` from the previous answer. It returns only the segments added since then, and a new token. When `hasMore` is true, call again at once; otherwise wait `pollAfterSeconds` (5 seconds).
3. While the meeting is in progress a `nextToken` is always returned, so a client can keep polling from it. Once the meeting has ended and the last segment has been read, `nextToken` is `null`.

Segments are returned in the order they end on the meeting's timeline, each with a stable `segmentId`, its `type` (`speech` or `chat`), `channel`, `speaker` (named as the meeting page names it), `text`, `startTime` and `endTime`. Pass `includeAssistant: true` to include the meeting assistant's answers as well (`type: "assistant"`). The token is opaque and belongs to one meeting. The two speech channels are finalized separately, so each call looks back 60 seconds behind the last segment it returned and leaves out the segments it has already returned; a segment finalized more than 60 seconds later than segments after it is not returned to a client that has already read past it. Each call reads the meeting's stored transcript, so polling more often than every few seconds adds load without returning segments sooner. `format: "text"` and `"srt"` return the whole transcript file, as before.

### Meeting Guidance

`push_meeting_guidance(meeting_id, text, title?, level?)` leaves a short note on a meeting for the people following it in LMA. It is a [meeting notification](meeting-notifications.md) of category `guidance` and type `note`: it appears at once in the meeting page's **Notifications** panel for the meeting's owner, the people it is shared with and Admins, and a page opened later shows it too. `level` (`info`, `warning` or `urgent`) sets how prominently it is shown. It is never posted to the meeting's own chat, so the meeting's other participants do not see it. Dismissing a note hides it for that user only. `text` is shown as Markdown, at most 2000 characters; `title` is at most 200.

Guidance may quote the meeting, so it is kept as long as the meeting's transcript: it is deleted with the transcript, by the Retention section's **Delete the transcript after the summary** setting or when the transcript expires, and with the meeting when the meeting is deleted. A meeting whose transcript has been deleted has no guidance left.

`list_meeting_guidance(meeting_id, limit?)` returns the meeting's most recent guidance newest first (`hasMore` is true when it stopped before reading all of the meeting's notifications), including guidance other features publish (its `type` says which), each with `guidanceId`, `createdAt`, `createdBy`, `source`, `type`, `level`, `title` and `text`. `list_meeting_notifications` returns the same items with every field, and the meeting's other categories.

### Meeting Record Links

Every link `get_meeting_record` returns is a pre-signed S3 URL that works for anyone who holds it until `linksExpireAt`, one hour after the call (`linksExpireInSeconds`: 3600): key frame images (`ImageSignedUrl`, `ThumbnailSignedUrl`), chat attachment downloads (`DownloadUrl`), the audio and video recordings, and the consent record's evidence screenshots (`SignedUrl`). The stored, unsigned S3 locations are not returned. Call the tool again for fresh links. The answer can hold personal information from the meeting; treat it, and the links, as the meeting itself.

## DynamoDB Table Schema

**Table: `${LMAStackName}-MCPApiKeys`**

| Attribute | Type | Description |
|-----------|------|-------------|
| `KeyHash` | S (PK) | SHA-256 hash of the API key |
| `UserId` | S | Cognito username |
| `Username` | S | Cognito username/email |
| `IsAdmin` | S | `"true"` or `"false"`, as the owner was when the key was generated. Not used to authorize: the authorizer reads the owner's current groups |
| `KeyPrefix` | S | First 12 chars of key (e.g. `lma_a1b2c3d4`) for UI display |
| `CreatedAt` | S | ISO 8601 timestamp |
| `Enabled` | S | `"true"` or `"false"` |
| `Scope` | S | `"read"` or `"read-write"`; absent on a key created before keys had scopes, which is listed and authorized as `"legacy"` |
| `UserSub` | S | The owner's Cognito `sub`, stored on keys generated from this version on; the authorizer uses it to record the owner's last activity. Absent on older keys, for which the authorizer reads it from the user pool (`AdminGetUser`) |
| `LastUsedAt` | S | When the key last authorized a request (ISO 8601, UTC), written at most once every 15 minutes; absent until the key is first used after this was deployed |

**GSI: `UserIdIndex`** — Partition key: `UserId`, projects all attributes. Used for listing a user's keys and enforcing one-key-per-user.

## API Gateway Authorizer Details

- **Type**: `REQUEST` (not TOKEN) — receives all headers, no IdentitySource filter
- **TTL**: 0 (no caching — since the identity source varies between headers)
- **Token extraction order**: `authorizationToken` (TOKEN mode compat) → `headers.x-api-key` → `headers.Authorization` (strips `Bearer ` prefix)
- **Owner's role**: read from the user pool on every request, with one `AdminListGroupsForUser` call, which counts against the account's Amazon Cognito user-read request quota; a call still throttled after three attempts denies that request. A key is refused while its owner is a Participant or once the owner is deleted, and `isAdmin` is `"true"` only while the owner is in the **Admin** group. See [User-Based Access Control](user-based-access-control.md#roles).
- **On success**: records the key's last use (see [Last used](#last-used)), then returns IAM Allow policy with `context: { userId, username, isAdmin, role, scope }`
- **On failure**: returns IAM Deny policy

### Last used

When the authorizer admits a request it records two times, for access reviews:

- the key's **last use**, as `LastUsedAt` on the key's item, which the MCP API Key container shows as **Last used** (or **Last used: Not recorded** for a key not used since this was deployed); and
- the owner's **last activity**, as `LastActiveAt` on their item in the Cognito stack's `UserSignInTable`, which the User Management page shows as **Last active** (see [User Management › Last active](user-management.md#last-active)).

Both are conditional DynamoDB updates that write only when the recorded time is more than 15 minutes old, so a busy key costs at most one pair of writes every 15 minutes (plus, for a key generated before keys stored their owner's `sub`, one `AdminGetUser` read, which counts against the same Cognito user-read quota as the role lookup), and the times are accurate to within 15 minutes. An execution environment also remembers the keys it recorded in the last 15 minutes and makes no call for them. Each call is one attempt that gives up after at most 1.5 seconds, so the first request of a window can take up to about 4.5 seconds longer when DynamoDB or Cognito are slow (the authorizer's timeout is 10 seconds). If the key's write succeeds and the owner's then fails, the owner's write is not tried again for that key until the next window. A failed write is logged (by key prefix and error type only) and never changes the policy. A refused request records nothing.

## UI

Located on the **MCP Servers Configuration** page (`/configuration/mcp-servers`):

- **MCP API Key** container at the top of the page
- Shows key prefix with masked suffix, its scope (**Read only**, **Read and write**, or **Legacy (original tools)** with a note that a new key gives the new scopes), creation date and when the key was last used if a key exists
- Before a key exists, a **Scope** choice (**Read only** by default, or **Read and write**) and the "Generate API Key" button (disabled when a key already exists)
- Generated key shown in a modal with its scope, CopyToClipboard and a warning it won't be shown again
- "Revoke" button with confirmation modal
- The **Hosted MCP Access** tab, including this API key container, is available to every signed-in user; the **External MCP Servers** tab on the same page is read-only for users outside the Admin group (see [MCP Servers › Admin UI](mcp-servers.md#admin-ui))
- The left navigation still lists **Configuration › MCP Servers** for Admin users only, so a non-admin user needs the direct link (`/#/configuration/mcp-servers`) to reach their API key. Surfacing the link for all users is a follow-up.

## Security Considerations

- API keys are less secure than 3LO — no token expiration, no refresh rotation
- Keys are SHA-256 hashed at rest — DynamoDB compromise doesn't expose usable keys
- A new key has the **Read only** scope unless **Read and write** is chosen; give a client a read-write key only when it needs to change something
- Users can only manage their own keys (enforced from the caller's verified identity)
- API Gateway throttling: 50 burst, 100 sustained requests/sec
- Keys can be revoked immediately by the user
- `lma_` prefix makes keys identifiable if leaked in logs
- The authorizer logs each request's ID, HTTP method and resource path, and names a matched key only by its stored 12-character prefix (the prefix shown in the key list); the LMA REST API's dispatcher logs one line per request without its arguments or result, so the key returned when one is generated is not logged
- REQUEST authorizer with no IdentitySource means every request invokes the authorizer Lambda (no bypass via missing headers)

## Testing

```bash
# Run the end-to-end test
./utilities/test-mcp-api-key.sh <your-api-key> [api-gateway-url]

# Tests: initialize (Bearer), initialize (x-api-key), tools/list,
#        tools/call (list_meetings), ping, bad key rejection
```

The integration suite's `integ-tests/test_mcp_api_key_logging.py` generates a
key as the Cognito test user, calls the endpoint with it and with an unknown
key, revokes it, and checks what the authorizer's and the REST API dispatcher's
log groups recorded. It runs in `make integ-tests` whenever a test user is
configured; see [integ-tests/README.md](../integ-tests/README.md).

`integ-tests/test_mcp_meeting_tools.py` runs under the same conditions. It
creates a synthetic meeting owned by the test user, generates a read key and
checks that a write tool is refused, then generates a read-write key and reads
`get_meeting_transcript` page by page with its `nextToken` while segments are
added, pushes guidance and reads it back with `list_meeting_guidance`, sets and
reads the meeting's agenda, context, checklist, labels and audience, finds the
meeting by its labels with `list_meetings`, reads its consent record, shares it
and unshares it, reads a recording link from `get_meeting_record`, and deletes
the meeting with `delete_meeting`, checking that nothing is deleted without
`confirm`. It also schedules Virtual Participants two days ahead, changes one
with `update_scheduled_meeting`, and cancels each with
`end_virtual_participant`, twice. It touches no meeting it did not create and
revokes each key it generates.

## Connecting from Quick Suite

Add as a remote MCP server in Quick Suite:
- **Transport**: SSE/HTTP
- **URL**: The `MCPServerApiKeyEndpoint` stack output (e.g. `https://xxx.execute-api.us-west-2.amazonaws.com/mcp`)
- **Token**: Your LMA API key (e.g. `lma_a1b2c3d4-e5f6-7890-abcd-ef1234567890`)

Quick Suite sends `Authorization: Bearer <key>` on all requests through its streamable HTTP client.

> **To confirm on a deployed stack:** this has not been verified against a live Quick Suite tenant, and the Quick Suite setup guide documents only user-authentication (OAuth) for a remote MCP server. If your Quick Suite version has no bearer-token or API-key field, use Quick Desktop, Claude Desktop or another MCP client for the API key route. LMA's endpoint accepts the key over `Authorization: Bearer` or `x-api-key` regardless of the client.
