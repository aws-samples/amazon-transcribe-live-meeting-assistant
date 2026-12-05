---
title: "Amazon Quick MCP Setup"
---

# Amazon Quick MCP Setup

This guide covers connecting **Live Meeting Assistant (LMA)** to Amazon's two
Quick products:

| Product | Type | Auth path | Best for |
|---|---|---|---|
| **Amazon Quick Suite** | Web app (Enterprise tier) | OAuth 3LO via Cognito signs in and lists tools only; tool calls need the API key endpoint | Multi-user organizations using Quick Suite for chat, dashboards, and connectors |
| **Amazon Quick Desktop** | Native macOS / Windows app | API key (Bearer) | Individual users wanting scheduled agents and a personal knowledge graph |

The API key path (Quick Desktop) exposes 29 LMA tools (search, transcript,
summary, list, schedule, start-now, VP status, and the tools that prepare,
follow and close a meeting). The OAuth path (Quick Suite) lists the seven
original ones but answers no tool call: see the note under
[Path A](#path-a-quick-suite-oauth). Pick the path below that matches the product you're connecting.

> **Looking for ways to use LMA from Quick Desktop?** Once you've completed
> the Quick Desktop setup below, see
> [Quick Desktop: LMA Workflows](amazon-quick-desktop-integration.md) for
> conversational workflows (joining meetings, posting recaps to Slack,
> querying past transcripts), pre-built scheduled agents, and the skills
> pack.

---

## Prerequisites (both paths)

- LMA deployed with MCP Server enabled (v0.2.23 or later)
  - During deployment, the `EnableMCP` parameter must be set to `true` (this
    is the default)
  - If you already have LMA deployed without it, see
    [Enabling MCP Server on Existing Deployment](#enabling-mcp-server-on-existing-deployment)
    below
- Admin access to the LMA CloudFormation stack outputs

### Enabling MCP Server on Existing Deployment

If you deployed LMA with MCP Server disabled:

1. Log into the **AWS Management Console**
2. Navigate to **CloudFormation**
3. Select your LMA stack (default name: `LMA`)
4. Click **Update**, choose **Use current template**, click **Next**
5. Find **Enable MCP Server Integration** and set it to `true`
6. Click **Next** through the remaining screens, acknowledge, and **Update stack**
7. Wait ~10–15 minutes for the update to complete
8. Open the **Outputs** tab to see the new MCP configuration values

---

## User-Based Access Control (UBAC)

LMA enforces UBAC across both paths via the JWT or API key user context:

- **Non-admin users** can only access their own meetings
- **Admin users** can access all meetings

UBAC is enforced at the MCP tool level on every call, regardless of which
auth path Quick uses.

---

## Available LMA Tools

The API key path exposes all 29 tools below; the OAuth path lists the seven
original ones and answers no tool call (the first seven rows, without the meeting preparation
arguments of `schedule_meeting` and `start_meeting_now`; its `list_meetings`
has no `labels` or `audience` filter either). Read-only tools are
annotated with `readOnlyHint: true` so MCP clients (including Quick
Desktop scheduled agents) classify them correctly; every tool also declares
`destructiveHint` and `idempotentHint`.

| Tool | Read-only | Description |
|---|---|---|
| `search_lma_meetings` | ✅ | Semantic search across meeting transcripts and summaries |
| `list_meetings` | ✅ | Filter by date range, status, labels, audience, or changed or ended since a time |
| `get_meeting_summary` | ✅ | AI-generated summary with action items and topics |
| `get_meeting_transcript` | ✅ | Full transcript in `text` or `srt` format, or page by page (`json`, with `nextToken`), also while the meeting runs |
| `get_meeting_record` | ✅ | The parts of a meeting's record named in `include`, with time-limited download links |
| `get_meeting_cost` | ✅ | The meeting's itemised cost estimate |
| `get_meeting_agenda` | ✅ | The meeting's agenda |
| `get_meeting_context` | ✅ | The meeting context (a briefing for the assistant and the summary) |
| `get_meeting_checklist` | ✅ | The meeting's checklist, with each item's status |
| `get_meeting_consent` | ✅ | The consent record, without its evidence images |
| `get_virtual_participant_status` | ✅ | Poll VP status (joining, active, manual-action-required, failed) |
| `list_virtual_participants` | ✅ | The Virtual Participants you can see |
| `list_meeting_guidance` | ✅ | The guidance notes pushed to a meeting |
| `list_meeting_notifications` | ✅ | The notifications shown on a meeting's page |
| `schedule_meeting` | — | Schedule a future meeting with the LMA virtual participant, optionally with labels, audience, context, a checklist and people to share it with |
| `start_meeting_now` | — | Start an immediate meeting with the LMA virtual participant, with the same options |
| `update_scheduled_meeting` | — | Change a scheduled Virtual Participant until 5 minutes before it starts |
| `update_meeting_agenda` | — | Replace the meeting's agenda |
| `set_meeting_context` | — | Replace the meeting context |
| `set_meeting_checklist` | — | Replace the checklist |
| `update_checklist_item` | — | Set one checklist item's status or note |
| `update_meeting_metadata` | — | Replace the labels and/or set the audience |
| `share_meeting` | — | Share the meeting with people, or stop sharing it |
| `push_meeting_guidance` | — | Show a note on the meeting page |
| `ask_meeting_assistant` | — | Ask the meeting assistant about one meeting |
| `get_meeting_assistant_answer` | ✅ | The answer to a question `ask_meeting_assistant` returned as pending |
| `regenerate_meeting_summary` | — | Generate the summary again |
| `end_meeting` | — | End the meeting's Virtual Participant |
| `end_virtual_participant` | — | End a Virtual Participant, or cancel a scheduled one |
| `delete_meeting` | — | Permanently delete a meeting (needs `confirm`) |

On the API key path (Quick Desktop) a key with the **Read only** scope is
offered, and answered for, the read-only tools only; the others need a **Read
and write** key. A key created before keys had scopes is listed as **Legacy
(original tools)** and keeps the seven original tools (`search_lma_meetings`,
`get_meeting_transcript`, `get_meeting_summary`, `list_meetings`,
`get_virtual_participant_status`, `schedule_meeting` and `start_meeting_now`)
and the read-only tools. See
[MCP API Key Authentication › Tools exposed](mcp-api-key-auth.md#tools-exposed)
and, for example requests and answers, the
[MCP Tools Reference](mcp-tools-reference.md).

All tool responses include a `meetingUrl` and (where applicable) a
`virtualParticipantUrl` deep-link back into the LMA web UI for quick drill-down
into the full transcript, recording, or VP viewer.

---

# Path A: Quick Suite (OAuth)

Use this path when connecting LMA to **Amazon Quick Suite** (the web product).
Quick Suite uses three-legged OAuth (3LO) so each user authenticates with
their own LMA Cognito credentials. On this path Quick Suite can sign the user
in and discover LMA's tools, but LMA answers no tool call (see the note
below).

## Path A Prerequisites

- Amazon Quick Suite **Enterprise** subscription (required to create action connectors)
- Amazon Quick Suite **Professional or Enterprise** subscription (required to invoke action connectors)
- Quick Suite Author role or higher

## Authentication: Three-Legged OAuth (3LO)

LMA's MCP server uses **OAuth 2.0 Authorization Code Flow** with Amazon
Cognito as the identity provider:

1. Quick Suite redirects the user to LMA's Cognito login page
2. The user authenticates with their LMA credentials
3. Cognito returns an authorization code to Quick Suite
4. Quick Suite exchanges the code for access and refresh tokens
5. Quick Suite uses the access token to call LMA's MCP tools

> **The OAuth endpoint answers no tool call.** LMA scopes every tool result to
> the calling user. The BedrockAgentCore Gateway behind `MCPServerEndpoint`
> passes LMA a tool's arguments and no caller identity, so LMA refuses every
> tool call on this path with `403` and a message naming the API key endpoint.
> The steps below still complete — Quick Suite signs the user in and discovers
> the seven tools — but the tools do not answer. To use LMA's tools, connect to
> the per-user API key endpoint described in
> [Path B](#path-b-quick-desktop-api-key), which carries the user's identity on
> every request and exposes the full tool set, from Quick Suite if your version
> accepts a static key (see the caveat under Step 1) or from Quick Desktop. See
> [MCP API Key Authentication › Connecting with a User Identity](mcp-api-key-auth.md#connecting-with-a-user-identity).

## Step 1: Gather LMA MCP Server Configuration

1. Log into the **AWS Management Console** → **CloudFormation**
2. Select your **main LMA stack** (default name: `LMA`)
3. Click the **Outputs** tab
4. Copy these values:

| Output Key | Description |
|---|---|
| `MCPServerEndpoint` | OAuth-protected MCP server URL (BedrockAgentCore Gateway) |
| `MCPServerClientId` | OAuth Client ID |
| `MCPServerClientSecretCommand` | The AWS CLI command that prints the OAuth Client Secret (see below) |
| `MCPServerUserPoolId` | The Cognito user pool the client belongs to |
| `MCPServerTokenURL` | Cognito OAuth token endpoint |
| `MCPServerAuthorizationURL` | Cognito OAuth authorization endpoint |

> These outputs only appear when the stack was deployed with `EnableMCP=true`.

5. Read the OAuth Client Secret from Amazon Cognito. It is not a stack output, so
   only someone allowed to describe the user pool's app clients
   (`cognito-idp:DescribeUserPoolClient`) can read it. Either:
   - run the command in `MCPServerClientSecretCommand` with the AWS CLI, which
     prints the secret:
     ```bash
     aws cognito-idp describe-user-pool-client --region <region> \
       --user-pool-id <MCPServerUserPoolId> --client-id <MCPServerClientId> \
       --query UserPoolClient.ClientSecret --output text
     ```
   - or, in the **Amazon Cognito** console, open the user pool named by
     `MCPServerUserPoolId`, choose **App clients**, open the app client whose
     **Client ID** is `MCPServerClientId`, and choose **Show client secret**.

   Treat the secret as sensitive: paste it into Quick Suite and do not store it
   anywhere else.

Also copy `MCPServerApiKeyEndpoint` while you are on this tab. That is the
per-user API key endpoint, and it is the route that answers tool calls (see
[Path B](#path-b-quick-desktop-api-key)); tool calls through `MCPServerEndpoint`
come back with `403`.

> **To confirm on a deployed stack:** whether Quick Suite can send a static LMA
> API key as `Authorization: Bearer <key>` has not been verified against a live
> Quick Suite tenant. §2.3 below documents only user-authentication (OAuth) as the
> Quick Suite auth method, and Quick Suite does not let you add arbitrary headers.
> If your Quick Suite version has no bearer-token/API-key field for a remote MCP
> server, use Quick Desktop (Path B) or another MCP client for the API key route.
> LMA's endpoint itself accepts the key over `Authorization: Bearer` or
> `x-api-key` either way.

## Step 2: Create the MCP Integration in Quick Suite

### 2.1 Add the integration

1. Log into the **Amazon Quick Suite console**
2. Click **Integrations** in the left navigation
3. Click **Add** (the plus "+" icon)

### 2.2 Configure integration details

1. **Name**: `LMA Meeting Assistant`
2. **Description**: `Access Live Meeting Assistant transcripts, summaries, and meeting data`
3. **MCP server endpoint**: paste the `MCPServerEndpoint` value from Step 1
   > Tool calls through this endpoint return `403`. To use the tools, change
   > this to the `MCPServerApiKeyEndpoint` value and authenticate with a personal
   > LMA API key instead ([Path B, Step 1](#step-1-generate-an-lma-api-key)) — if
   > your Quick Suite version offers a bearer-token / API-key field for a remote
   > MCP server. See the caveat under Step 1.
4. Click **Next**

### 2.3 Configure authentication

1. Authentication method: **User authentication (OAuth)**
2. Configuration approach: **Manual configuration**
   > LMA's Cognito does not support Dynamic Client Registration (DCR).
3. Enter:
   - **Client ID**: `MCPServerClientId`
   - **Client Secret**: the secret from Step 1, item 5
   - **Token URL**: `MCPServerTokenURL`
   - **Auth URL**: `MCPServerAuthorizationURL`
   - **Redirect URL**: use Quick Suite's callback URL (provided by Quick Suite)
4. Click **Create and continue**

### 2.4 Authorize the integration

1. You'll be redirected to the **LMA Cognito login page**
2. Sign in with your LMA email and password
3. Review the requested permissions and click **Allow**
4. You'll be redirected back to Quick Suite

### 2.5 Review discovered tools

Quick Suite will discover the seven LMA tools. Click **Next** to continue.

### 2.6 Share (optional)

To let other users in your organization use this integration:

1. Click **Share integration**
2. Select users or groups
3. Click **Save**

> Each user authenticates with their own LMA credentials the first time
> they use the integration.

### 2.7 Finish

Click **Done**. Quick Suite will create the action connector — wait for the
status to change from **Creating** to **Active** (1–2 minutes).

## Step 3: Test (Quick Suite)

In the Quick Suite **Chat** interface, try natural language queries:

- `Search my LMA meetings for discussions about the product roadmap`
  (calls `search_lma_meetings`)
- `Get the transcript for LMA meeting <CallId>`
  (calls `get_meeting_transcript`)
- `List my recent LMA meetings from the past week`
  (calls `list_meetings`)

The first time any user invokes the connector, they'll see a **Sign in**
button to start their personal OAuth flow. Through `MCPServerEndpoint` each of
these calls then returns `403` with a message naming the API key endpoint (see
the note under [Path A](#path-a-quick-suite-oauth)); through
`MCPServerApiKeyEndpoint` they return your meetings.

---

# Path B: Quick Desktop (API Key)

Use this path when connecting LMA to **Amazon Quick Desktop** (the native
macOS/Windows app). Quick Desktop uses a per-user API key with Bearer-token
authentication.

## Path B Prerequisites

- Amazon Quick Desktop installed (macOS or Windows)
- An LMA account (the API key is tied to your individual LMA user)

## Authentication: Per-User API Key

LMA exposes a separate REST API Gateway endpoint for API-key access. Keys
are SHA-256 hashed at rest, scoped to a single user, and revocable from the
LMA UI. See [MCP API Key Authentication](mcp-api-key-auth.md) for the full
architecture.

## Step 1: Generate an LMA API Key

1. Open your LMA web UI
2. Navigate to **Settings → MCP Servers Configuration**
3. In the **Hosted MCP Access** section at the top, choose the key's **Scope**:
   **Read only** (the default) for agents that only read meetings, or **Read and
   write** if Quick Desktop should also start, schedule or end Virtual
   Participants and use the other tools that change something (see
   [Key scopes](mcp-api-key-auth.md#key-scopes)). Then click **Generate API Key**
4. Copy the key (format `lma_xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`) —
   **it's shown once only**
5. Note the **MCP API Endpoint URL** displayed on the same page (this maps
   to the `MCPServerApiKeyEndpoint` CloudFormation output)

## Step 2: Add LMA as an MCP Server in Quick Desktop

1. Open **Amazon Quick Desktop**
2. Navigate to **Settings → Capabilities → MCP**
3. Click **+ Add MCP / Skill**
4. Choose **REMOTE** as the connection type
5. Configure:
   - **Name**: `Live Meeting Assistant (LMA)`
   - **URL**: your **MCP API Endpoint URL** from Step 1
   - **Headers**: click **+ Add header** and enter:
     - **Header Name**: `x-api-key`
     - **Value**: your API key from Step 1
6. Click **Connect**

Quick Desktop will discover the LMA tools its key's scope allows (29 with a
**Read and write** key) and confirm the connection.

> **Note**: Quick Desktop authenticates the API-key path with a custom
> `x-api-key` header rather than a Bearer-token field. LMA's MCP API Gateway
> accepts the API key over either `x-api-key` or `Authorization: Bearer`, so
> if your Quick Desktop version offers a Bearer-token option instead of custom
> headers, that works too.

## Step 3: Test (Quick Desktop)

In a new Quick Desktop conversation:

```
Search my LMA meetings for discussions about [any recent topic]
```

Quick should call `search_lma_meetings` and return results.

### Common chat queries

| Query | Tools called |
|---|---|
| "What meetings did I have last week?" | `list_meetings` |
| "Find meetings where we discussed pricing" | `search_lma_meetings` |
| "Summarize yesterday's standup" | `list_meetings` → `get_meeting_summary` |
| "What action items came out of the Acme call?" | `search_lma_meetings` → `get_meeting_summary` |
| "Get the full transcript of meeting XYZ" | `get_meeting_transcript` |
| "Schedule LMA to join my 2pm Zoom tomorrow" | `schedule_meeting` |
| "Catch me up on the standup I missed this morning" | `list_meetings` → `get_meeting_summary` (often combined with Slack/calendar lookups) |

### Next: workflows, agents, and skills

For end-to-end LMA workflows in Quick Desktop — conversational prompts
(*"join my next meeting"*, *"post the action items to Slack"*,
*"find what we agreed about X in past meetings"*), pre-built scheduled
agents, and packaged skills (live coaching, async catch-up) — see:

- [Quick Desktop: LMA Workflows](amazon-quick-desktop-integration.md) —
  conversational workflows, scheduled agent recipes, and the skills pack
- [`amazon-quick-desktop-skills-pack/`](../amazon-quick-desktop-skills-pack/) — installable
  bundle of agents and skills

---

## Tool Reference (Both Paths)

Common parameters for the most-used tools.

### `search_lma_meetings`

- `query` (required) — natural-language query
- `maxResults` — default 10
- `startDate` / `endDate` — optional ISO 8601 date (`2026-11-01`) or date and
  time (`2026-11-01T09:00:00Z`); they bound the search by when each meeting was
  created. A date alone covers the whole day in UTC, and a time without an
  offset is read as UTC. A value that is not a date is refused, naming the
  argument, and so is a `startDate` later than the `endDate`, naming both. A
  start and end on the same day are accepted, since an end given as a date alone
  covers that whole day.

  The dates are matched against the creation time that the summary step writes
  into each meeting's knowledge base metadata (`CreatedAtEpochSeconds`). Meetings
  summarized before that key was added have no such value, so a search given
  either date does not find them; a search without dates still does. To make an
  older meeting findable by date, press **Regenerate** on its summary, which
  writes its knowledge base files again; the next knowledge base sync (every 15
  minutes) picks them up. LMA does not rewrite the older files for you.

### `get_meeting_transcript`

- `meetingId` (required) — the meeting `CallId`
- `format` — `text` (default), `json`, or `srt`
- `nextToken`, `maxSegments` (default 500, at most 2000), `includeAssistant` —
  with `format: json` the transcript is returned page by page, also while the
  meeting runs; see [Reading a Transcript Page by Page](mcp-api-key-auth.md#reading-a-transcript-page-by-page)

### `get_meeting_summary`

- `meetingId` (required)
- `includeActionItems` — default `true`
- `includeTopics` — default `true`

### `list_meetings`

- `startDate` / `endDate` — ISO 8601
- `participant` — matches a name in a participant list stored on the meeting
  record, which LMA itself does not write, so it matches no meeting LMA recorded
- `status` — `ALL` (default), `IN_PROGRESS` (meetings that are running: `STARTED`
  or `TRANSCRIBING`), `STARTED`, `TRANSCRIBING`, `ERRORED`, or `ENDED`. The value
  is not case sensitive, and a blank value means `ALL`; any other value is refused
  with the list of accepted ones
- `limit` — a whole number from 1 to 1,000, default 20 (a number such as `20.0`
  or the text `"20"` is accepted; a larger number is read as 1,000, a smaller one
  as 1, and anything that is not a whole number is refused with "limit must be an
  integer"). A call never looks at more than 1,000 meetings, so it cannot return
  more
- `labels` — an object of label key to value; only meetings with every one of
  them are listed. `audience` — `internal` or `external`
- `updatedSince` / `endedSince` — ISO 8601; meetings changed, or ended, at or
  after that time. See [MCP Tools Reference › list_meetings](mcp-tools-reference.md#list_meetings)
  for how they relate to the date range

You see the meetings you own and the ones shared with you (an Admin sees every
meeting), as on the meeting page. Your access and `status` are applied while the
meetings are read, so `limit` counts only the meetings you can see that match:
other people's newer meetings, or a `status` that fits an older meeting, no
longer leave the list short or empty. At most 1,000 of the most recent meetings
in the date range are looked at: a call that filters, as every call by a
non-admin does, reads at least one page of 100 meetings, and up to ten pages
(1,000) when few of them match. The first read of each page asks only for the few
fields the filters need, which makes the response smaller; DynamoDB still reads
whole items, so the read capacity used is that of the meetings read. When that
limit ends the search with older meetings still in the range, the answer carries
`truncated: true` and a `note` saying that older matching meetings may not be
listed; narrow the date range to see them. If some meetings could not be read,
the `note` says so ("Some meetings could not be read; try again."), and if the
search itself stopped early because the date index could not be read, it says
"The search could not be completed; try again." The sentences are joined when
more than one applies. `truncated` and `note` are absent otherwise.

### `schedule_meeting`

- `meetingName`, `meetingPlatform` (Zoom/Teams/Chime/Webex/Google Meet), `meetingId`
  (numeric), `scheduledTime` (ISO 8601), `meetingPassword` (optional)
- `meetingPassword` is the passcode the invitation text shows (for example
  `Passcode: 1234 5678`), not the `pwd=` value of a join link. For Zoom,
  `meetingId` may instead be the full join link, which is the most reliable
  option; see [Zoom passcodes and join links](virtual-participant.md#zoom-passcodes-and-join-links)
  for what the tools accept and refuse
- `agenda` (optional) — the meeting agenda, one item per line, for example the
  agenda from the calendar invite. It is stored on the meeting record when the
  meeting starts; see [Meeting Agenda](meeting-agenda.md)
- `labels`, `audience`, `context`, `checklist`, `shareWith` (optional) — the
  meeting's preparation and the people to share it with once it starts; see
  [MCP Tools Reference › schedule_meeting](mcp-tools-reference.md#schedule_meeting)
- `participants` (optional) — the invite's attendees, each `{name, email}`, put
  on the meeting as its [participant list](virtual-participant.md#participant-list)
  (with the deployment's Meeting Sharing setting on, the default, the meeting
  is shared, read-only, with each person listed)
- The answer's `meetingId` is the LMA meeting, `null` until the Virtual
  Participant has started it; the meeting ID or link given here is
  `platformMeetingId`

### `start_meeting_now`

- `meetingName`, `meetingPlatform`, `meetingId`, `meetingPassword` (optional), as for
  `schedule_meeting`
- `useStoredZoomCredentials` — default `true`; when the user has stored Zoom
  credentials in LMA, the VP signs in with them rather than joining as a guest
- `agenda`, `labels`, `audience`, `context`, `checklist`, `shareWith`,
  `participants` (optional) — as for `schedule_meeting`

### `get_virtual_participant_status`

- `virtualParticipantId` (required) — the id returned by `start_meeting_now`
- Poll every 5–10 seconds for ~2 minutes after `start_meeting_now` to detect
  `MANUAL_ACTION_REQUIRED` (CAPTCHA / 2FA / SSO) — surface the
  `manualActionMessage` and `virtualParticipantUrl` to the user so they can
  complete the challenge in the LMA viewer

---

## Troubleshooting

### Cannot connect to MCP server

**Quick Suite (OAuth):**
- Verify `EnableMCP=true` on the LMA stack
- Confirm the `MCPServerEndpoint` is reachable: `curl -I <MCPServerEndpoint>`
- Check that `MCPServerTokenURL` and `MCPServerAuthorizationURL` match your
  AWS region

### Tool calls return `403` naming the API key endpoint

LMA scopes every tool result to the calling user, so it answers a request that
does not resolve to a user with `403` rather than serving it. Every tool call
through the OAuth endpoint (`MCPServerEndpoint`) gets this answer, because the
gateway passes no caller identity; on the API key endpoint a request gets it
when it carries no key the authorizer resolved to a user.

Switch the client to the per-user API key endpoint: take
`MCPServerApiKeyEndpoint` from the stack outputs, generate a personal key on the
**MCP Servers Configuration** page in the LMA UI (Hosted MCP Access tab), and
supply it as `Authorization: Bearer <key>` or `x-api-key: <key>`. The tools and
their behaviour are identical; only the endpoint and the credential change. Full
steps are in [Path B](#path-b-quick-desktop-api-key), and the two paths are
compared in
[MCP API Key Authentication › Connecting with a User Identity](mcp-api-key-auth.md#connecting-with-a-user-identity).
Whether Quick Suite itself exposes a field for a static key is the unverified
point noted under [Step 1](#step-1-gather-lma-mcp-server-configuration); Quick
Desktop, Claude Desktop and `curl` all work on this endpoint today.

**Quick Desktop (API key):**
- Confirm the endpoint URL is the **MCP API Endpoint** (the API Gateway URL),
  not the BedrockAgentCore Gateway URL
- Verify the API key hasn't been revoked (check **MCP Servers Configuration**
  in the LMA UI)
- Confirm the connection type is **REMOTE** and the key is supplied via an
  `x-api-key` header (or a Bearer-token field, if your Quick Desktop version
  offers one instead)

### Authentication failed / Invalid credentials

**Quick Suite:** Double-check Client ID, Client Secret, Token URL, and Auth
URL from CloudFormation outputs. OAuth scopes (`openid email profile`) are
pre-configured by LMA — no manual scope changes needed.

**Quick Desktop:** Regenerate the API key and try again. Old keys are
revoked when a new one is generated (one key per user).

### Access denied / Permission denied

LMA enforces UBAC:
- **Non-admin users** can only access their own meetings — verify the meeting
  `Owner` matches the authenticated user
- **Admin users** can access all meetings — verify the user is in the
  Cognito **Admin** group (matches the `AdminEmail` stack parameter)

### Tool not found / Unknown tool

- **Quick Suite:** Refresh the integration — **Integrations** → select LMA →
  **Actions** → **Refresh tools**
- **Quick Desktop:** Disconnect and reconnect the MCP integration to
  rediscover tools
- Verify the `MCPServerAnalytics` Lambda has the expected env vars
  (`CALLS_TABLE`, `TRANSCRIPT_KB_ID`, `MODEL_ARN`) and check
  `/LMA/lambda/MCPServerAnalytics` CloudWatch logs

### Operation timeout / HTTP 424

Quick Suite has a 60-second tool-call timeout. For large result sets:
- Reduce `maxResults` in search queries
- Use date filters to narrow `list_meetings` results
- Request specific meeting IDs rather than broad searches

The underlying Lambda has a 900-second timeout, so if Quick Suite times out
the call may still complete server-side — but Quick won't see the result.

### No meetings found / empty results

- Confirm meetings exist via the LMA UI
- For semantic search, allow 15–30 minutes after a meeting ends for
  Bedrock Knowledge Base indexing
- Verify date filters use ISO 8601 with explicit timezone
  (e.g. `2026-05-01T00:00:00Z`)
- Re-check UBAC scope (see "Access denied" above)

### Invalid meeting ID format

Meeting IDs in LMA are UUIDs (`abc123-def456-ghi789`). Get them from:
- LMA UI meetings list — copy the `CallId`
- The `list_meetings` tool response

For `schedule_meeting` / `start_meeting_now`, the `meetingId` is the
**platform's numeric meeting ID** (e.g. Zoom `123456789`), not LMA's UUID. For
Zoom it may also be the meeting's full join link.

### Virtual participant tools fail

- Confirm the Virtual Participant stack is deployed (look for
  `LMA-VIRTUALPARTICIPANTSTACK` in CloudFormation)
- Supported platforms (case-insensitive): `Zoom`, `Teams`, `Chime`, `Webex`, `Google Meet`
- Numeric meeting ID only — no platform prefixes (for Google Meet, the meeting code such as `abc-defg-hij`, or the meeting link)

### Custom HTTP headers not supported (Quick Suite)

Quick Suite does not support arbitrary custom headers. Tool calls are answered
on the API key endpoint only, which takes the key as `Authorization: Bearer
<key>` as well as `x-api-key`; whether Quick Suite offers a field for a static
key is the unverified point noted under
[Step 1](#step-1-gather-lma-mcp-server-configuration).

---

## Manual OAuth testing (Quick Suite)

Useful when debugging the OAuth path:

```bash
# 1. Get authorization code (open in browser)
https://<lma-domain>.auth.<region>.amazoncognito.com/oauth2/authorize\
?client_id=YOUR_CLIENT_ID\
&response_type=code\
&scope=openid+email+profile\
&redirect_uri=YOUR_CALLBACK_URL

# 2. Exchange the code for tokens
curl -X POST https://<lma-domain>.auth.<region>.amazoncognito.com/oauth2/token \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "grant_type=authorization_code" \
  -d "client_id=YOUR_CLIENT_ID" \
  -d "client_secret=YOUR_CLIENT_SECRET" \
  -d "code=AUTHORIZATION_CODE" \
  -d "redirect_uri=YOUR_CALLBACK_URL"

# 3. Test the MCP endpoint with the access token
curl -X POST https://<gateway-id>.bedrock-agentcore.<region>.amazonaws.com/mcp \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

`tools/list` answers with the seven tools. A `tools/call` through this
endpoint returns the `403` described under
[Path A](#path-a-quick-suite-oauth); that is the expected answer, not a fault.

---

## Manual API-key testing (Quick Desktop)

```bash
./utilities/test-mcp-api-key.sh <your-api-key> [api-gateway-url]
```

Tests `initialize`, `tools/list`, `tools/call` (`list_meetings`), `ping`,
and bad-key rejection over both `Authorization: Bearer` and `x-api-key`
headers.

---

## Security Best Practices

- **Protect secrets** — never commit the MCP app client's secret or LMA API
  keys to version control
- **HTTPS only** — both OAuth and MCP transport must be HTTPS
- **Rotate** — periodically rotate Cognito client secrets and API keys
- **Limit scope** — keep OAuth scopes at `openid email profile` (LMA default)
- **Revoke when leaked** — API keys can be revoked instantly from the LMA UI
- **UBAC enforcement** — non-admin users can only see their own meetings;
  the API key's user context drives this on every call

---

## Reference

- [MCP Servers Overview](mcp-servers.md)
- [MCP API Key Authentication](mcp-api-key-auth.md) — full architecture for
  the API-key path
- [Quick Desktop: LMA Workflows](amazon-quick-desktop-integration.md) —
  conversational workflows and scheduled agent recipes for Quick Desktop
- [User-Based Access Control](user-based-access-control.md)
- [Model Context Protocol Specification](https://modelcontextprotocol.io/)
- [Amazon Quick Suite MCP Documentation](https://docs.aws.amazon.com/quicksuite/latest/userguide/mcp-integration.html)
