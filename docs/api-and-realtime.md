---
title: "LMA API: REST and Realtime WebSocket"
deployment: [cloud, local]
---

# LMA API: REST and Realtime WebSocket

This page is for anyone writing a client of the LMA API: a script, an
integration, or another user interface. The web UI, the browser extension, the
Desktop Capture App, the `lma` CLI, the SDK and the LMA backends all use this
API. It has two parts:

- a **REST API** (stack output `ApiBaseUrl`) for every query and mutation;
- a **realtime WebSocket API** (stack output `RealtimeUrl`) that pushes live
  updates (new meetings, transcript segments, assistant answers, and so on) to
  subscribed clients, with a polling fallback for networks where a WebSocket
  cannot be used.

The audio streaming endpoint that the transcriber serves is a separate
WebSocket, used to send meeting audio. It is described in
[WebSocket Streaming API](websocket-streaming-api.md).

Releases before this one served the same operations through AWS AppSync. The
operation names, arguments and result shapes are unchanged, so a client that
used AppSync keeps its operations and changes only how it sends them, as this
page describes. See [Stack updates and upgrades](stack-updates-and-upgrades.md)
for the upgrade steps.

## Where the operations are defined

The API's operations are the fields of the GraphQL schema in
`lma-ai-stack/source/api/schema.graphql`. The schema is not deployed as a
GraphQL endpoint. It is the contract: each `Query` and `Mutation` field is a
REST operation, each `Subscription` field is a realtime subscription, and the
types define the arguments and the results. The roles that may call each field
are the `@aws_cognito_user_pools(cognito_groups: [...])` directives on it
(`Admin`, `User`, `Participant`), and `@aws_iam` marks the fields that backends
call with AWS credentials.

How the API serves each field is listed in
`lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json`.
`python3 scripts/api/generate_api_specs.py --check` keeps that file and the
other generated specifications in step with the schema.

## REST API

### Calling an operation as a user

```
POST <ApiBaseUrl>/op/<field>
Authorization: <Cognito ID token>          (or "Bearer <Cognito ID token>")
Content-Type: application/json

{"arguments": { ... }}
```

- `<ApiBaseUrl>` is the stack output, for example
  `https://abc123.execute-api.us-east-1.amazonaws.com/prod`.
- `<field>` is the field name from the schema, for example `getCall`,
  `listCalls` or `shareMeetings`.
- The token is an **ID token** (not an access token) of the stack's Cognito
  user pool, issued to the web UI's app client (stack output
  `CognitoUserPoolClientId`). The user's role is read from the token, so a user
  sees exactly what they see in the web UI.
- The body is a JSON object with one key, `arguments`, holding the field's
  arguments as the schema names them. An empty body is the same as
  `{"arguments": {}}`. Any other key in the body is refused with 400.

Example, with a token from the stack's user pool:

```bash
curl -sS -X POST "$API_BASE_URL/op/getCall" \
  -H "Authorization: $ID_TOKEN" -H "Content-Type: application/json" \
  -d '{"arguments": {"CallId": "my-meeting-id"}}'
```

### Calling an operation from a backend (AWS credentials)

```
POST <ApiBaseUrl>/iam/op/<field>
```

Requests to the `/iam/op/` route are signed with AWS Signature Version 4
(service `execute-api`), and the caller's IAM policy must allow
`execute-api:Invoke` on that field's path:

```
arn:<partition>:execute-api:<region>:<account>:<rest api id>/prod/POST/iam/op/<field>
```

Grant one statement per field the backend needs, rather than a wildcard. The
fields a backend may call this way are those marked `@aws_iam` in the schema.
The body is the same `{"arguments": {...}}` object. The Python SDK
(`client.api`, see [LMA SDK](lma-sdk.md)) and the `lma` CLI sign these requests
for you.

### Backends that run inside the VPC

The WebSocket transcriber and the Virtual Participant run in the stack's VPC,
and they do not call the REST API. Each one invokes a function of its own with
`lambda:InvokeFunction` and its task role: the AI stack's
`TranscriberBackendApiFunction` and `VirtualParticipantBackendApiFunction`
(its outputs `TranscriberBackendApiFunctionArn` and
`VirtualParticipantBackendApiFunctionArn`). The function runs the same
dispatcher as the REST API and returns the same answers (status, body and
error shape) that `/iam/op/<field>` returns. The event is
`{"field": "<name>", "arguments": {...}}`. Each function serves a fixed list
of fields, set in its configuration: the transcriber's covers the meeting read
at START and the meeting consent operations, and the Virtual Participant's
covers every IAM field except the administrators' mutations.

The tasks use this path because of how a VPC resolves API Gateway's names. When
a VPC has an `execute-api` interface VPC endpoint with private DNS turned on,
every `execute-api` hostname resolves to that endpoint from inside the VPC, and
API Gateway accepts requests through the endpoint only for private APIs. A
request from such a VPC to a `REGIONAL` API is answered `403 Forbidden` (see
[Private APIs](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-private-apis.html)
in the API Gateway documentation). Invoking a Lambda function does not depend
on that endpoint, so the transcriber and the Virtual Participant reach the API
in a VPC with or without one.

The tasks need a network path to the AWS Lambda API, just as they need one to
the other AWS services they call. LMA's own VPC has NAT gateways, which provide
it. In an existing VPC (`UseExistingVPC`), the private subnets need either a
NAT gateway or a `lambda` interface VPC endpoint, and an endpoint policy on
that endpoint must allow the tasks to invoke these functions. The tasks set
`LMA_API_TRANSPORT=lambda` and `LMA_API_FUNCTION`. The client code
(`lma-api.ts`) still has a `rest` transport, used by the Virtual Participant's
local test script, but the stacks grant the task roles nothing on the IAM
route.

### Successful answers

A successful call answers HTTP 200 with the field's value as the whole JSON
body: an object, a list, a scalar, or `null`. It is not wrapped in a `data`
envelope. The value is reduced to the fields of the schema's return type.

Arguments of the AWS scalar types (`AWSDateTime`, `AWSEmail`, `AWSURL`,
`AWSPhone`, `AWSIPAddress`, `AWSJSON` and the others) are checked for their
format before the operation runs. An `AWSJSON` value is sent and returned as a
string that holds JSON.

### Errors

Every error body has the same shape, whichever part of the API answered:

```json
{"errors": [{"message": "…", "errorType": "…"}]}
```

Some errors carry a `data` member as well. Clients should decide what to do from
`errorType`; the HTTP status follows it:

| Status | When | Typical `errorType` |
|---|---|---|
| 400 | Invalid arguments (including a `nextToken` the API did not issue, an unknown configuration id, or an `ID` argument longer than 900 bytes, 1,024 for a key field such as `ListSK`), a malformed body, or a condition the request did not meet | `BadRequest`, `ValidationError`, `Lambda:Unhandled`, or none (`null`) |
| 401 | No ID token, or one that is not valid for this API (expired, from another app client, altered) | `UnauthorizedException` |
| 403 | The token is valid but the caller's role may not call the field, the item is not shared with them, the change is to a configuration profile the deployment manages, or the Virtual Participant is not one the caller may view | `Unauthorized` (message `Not Authorized to access <field> on type <Type>`), `Lambda:Unhandled` |
| 403 | An `/iam/op/` request that is not SigV4-signed, or a path or method the API does not have | `MissingAuthenticationTokenException` |
| 404 | A field the API does not serve, one whose feature the stack does not deploy, or a meeting, Virtual Participant (for an Admin), MCP API key, or configuration revision or profile that does not exist or is not retained | `FieldUndefined`, `NotFound`, `MeetingNotFound`, `Lambda:Unhandled` |
| 409 | A conflicting change, such as a sharing list that changed since it was read, a save against a superseded configuration record, a configuration profile name already taken, or a second MCP API key | `Conflict`, `SharingListChanged`, `Lambda:Unhandled` |
| 429 | Throttled by API Gateway | `THROTTLED` (API Gateway's response type) |
| 500 | The operation failed | `InternalError`, `Lambda:Unhandled` |
| 504 | The operation did not finish in time | `Timeout` |

A 401 or 403 with `errorType` `UnauthorizedException` means the token itself
was refused, so a client should refresh the token and try once more. A 403 with
`Unauthorized` is about the field and the caller, and a new token does not
change it. An error that a Lambda-backed operation raised has the `errorType`
`Lambda:Unhandled` and keeps the operation's own message. ARNs and account IDs
in messages are replaced with `<arn>` and `<account>`.

5xx answers may be retried with backoff. 4xx answers should not be retried
unchanged, except a 429.

### Limits

- **Timeout:** an operation must answer within 29 seconds, the API Gateway
  integration limit. Long-running work (summaries, exports, troubleshooting
  jobs) is started by one operation and read by another.
- **Throttling:** the REST API's stage allows 1,000 requests a second with a
  burst of 2,000. API Gateway's account-level quota for the Region is shared
  with the WebSocket API and every other API in the account.
- **Payload:** API Gateway accepts request bodies of up to 10 MB, and Lambda
  limits a response to 6 MB.

## Realtime WebSocket API

### Connecting

Open a WebSocket to `RealtimeUrl` (`wss://<api id>.execute-api.<region>.amazonaws.com/prod`)
and offer two subprotocols in the `Sec-WebSocket-Protocol` header:

```
Sec-WebSocket-Protocol: lma-realtime, lma-realtime.id-token.<Cognito ID token>
```

The token is never sent in the URL. The server accepts the handshake with the
`lma-realtime` subprotocol alone. A handshake that does not offer
`lma-realtime`, or whose token is missing or not valid, is refused.

An optional query parameter names the kind of client, for the logs:
`?client=ui`, `ext`, `desktop` or `embed` (any other value is recorded as `ui`).

In a browser:

```js
const ws = new WebSocket(`${realtimeUrl}?client=embed`, ['lma-realtime', `lma-realtime.id-token.${idToken}`]);
```

All three roles may connect. What each may subscribe to is decided for each
subscription.

### Client frames

Every client frame is a JSON text frame of at most 16 KB:

| Frame | Meaning |
|---|---|
| `{"action": "subscribe", "id": "<subId>", "field": "<field>", "args": {…}}` | Subscribe to a `Subscription` field. `id` is chosen by the client, unique on the connection, and matches `[A-Za-z0-9_.:-]{1,64}`. `args` holds the field's arguments (for example `{"CallId": "…"}`). |
| `{"action": "unsubscribe", "id": "<subId>"}` | End a subscription. |
| `{"action": "ping"}` | Keep the connection alive. |

### Server frames

| Frame | Meaning |
|---|---|
| `{"type": "ack", "id", "cursor"}` | The subscription is open. `cursor` marks the current end of its journal (see [Catching up](#catching-up-after-a-reconnect)). |
| `{"type": "data", "id", "seq", "data"}` | One message for subscription `id`. `data` is the item, with the fields of the subscription's return type. |
| `{"type": "data", "id", "batch": [{"seq", "data"}, …]}` | Several messages for one subscription, in order. Deliver them one by one. |
| `{"type": "stub", "id", "seq", "ref"}` | A message too large to send. `ref` holds the item's keys (for example `CallId`, `WhiteboardId`). Read the item again with the matching query: `onUpdateCall` → `getCall`, `onMeetingWhiteboard` → `getMeetingWhiteboard`, `onUpdateMeetingConsent` → `getMeetingConsent`. `changesSince` answers whiteboard and consent changes this way too (see [Catching up](#catching-up-after-a-reconnect)). |
| `{"type": "error", "id"?, "errors": [{"message", "errorType"}]}` | A subscribe or frame was refused. `id` is present when the error is about one subscription. |
| `{"type": "complete", "id", "reason"}` | The subscription has ended. `reason` is `unsubscribed` (the client asked), `revoked` (the meeting is no longer shared with the caller) or `deleted` (the meeting was deleted). |
| `{"type": "pong"}` | The answer to `ping`. |
| `{"type": "reauth"}` | The token has expired. The server closes the connection after it; open a new one with a fresh token and subscribe again. |

`seq` is an opaque string, unique per message and ordered by time within a
journal. Use it to drop duplicates.

### Subscription fields

The subscription fields and the roles that may use them are in the
`Subscription` type of the schema. For example, `onUpdateCall(CallId)`,
`onAddTranscriptSegment(CallId, Channel)`, `onSendChatMessage(CallId)` and
`onAddChatToken(CallId, MessageId)` deliver one meeting's changes. Meeting
fields need `CallId`, and the caller must be able to read that meeting.
`onCreateCall`, `onShareMeetings`, `onDeleteCall`, `onUnshareCall` and the
Virtual Participant fields deliver list-level changes for the meetings the
caller can see. A Participant uses `onAddParticipantTranscriptSegment(CallId)`
for a meeting shared with them, and `onAddChatToken` for their own questions.

A meeting shared with a user after they subscribed arrives through
`onShareMeetings`. Subscribe to the meeting's fields then.

### Catching up after a reconnect

The API keeps a 24-hour journal of what it published to each meeting and to
each user's lists. The `changesSince` query reads it:

```
POST <ApiBaseUrl>/op/changesSince
{"arguments": {"CallId": "…", "Since": "<cursor>", "Fields": ["onAddTranscriptSegment"]}}
```

Pass `CallId` for a meeting, or `"Scope": "list"` instead for the list-level
fields. The answer is `{"items": [{"field", "seq", "data" | "stub"}], "cursor", "more"}`
(`data` and `stub` are JSON strings). Ask again from the returned `cursor` at
once while `more` is `true`. `Since: null` answers only the current cursor.

To reconnect without gaps or duplicates:

1. Open a new connection and subscribe again.
2. On each `ack`, call `changesSince` with the cursor of the last message you
   received for that subscription (or its previous `ack`).
3. Deliver the items, dropping any `seq` you have already delivered. Results
   overlap by a few seconds on purpose, so remember the recent `seq` values of
   each subscription (the web UI keeps the last 2,000).

Transcript partials (`IsPartial: true`) and the tokens of an assistant answer
that is still streaming are sent live but not journaled. The final segment and
the complete answer are.

#### What the journal holds

The journal stores references and reads current data, so deleted transcripts
are never returned. Each entry records which item changed (for example the
meeting's `CallId`, a segment's `CallId` and `SegmentId`, a Virtual
Participant's `id`), the owner and sharing it was published with, and the
entry's sequence number; it does not hold the message. When `changesSince`
answers, it reads each item from its table at that moment and shapes it as the
live message was shaped:

- **Meeting updates, transcript segments, key frames, notifications and
  Virtual Participants** are read from their tables. An item that has been
  deleted since (with its meeting, by the transcript deletion, by
  `deleteTranscriptSegment`, by the Virtual Participant's removal) is left
  out, and so is one whose own retention period has passed even if DynamoDB
  has not removed it yet. A meeting in a list is answered only to the users it
  is shared with now. An item that changed several times in one page is
  answered once, as it is now, at the last of its entries.
- **Whiteboards and the consent record** are answered as a `stub`; read them
  with `getMeetingWhiteboard` and `getMeetingConsent`, which apply their own
  access checks. A whiteboard's deletion is answered as a message holding only
  its keys and `Deleted: true`.
- **Meetings created, deleted, shared and unshared** are kept as they were
  published: they hold identifiers and user names only.
- **An assistant answer's completion marker** carries the whole answer, which
  the page uses to show an answer whose last chunks were not delivered. It is
  kept for 15 minutes, and is not answered once the
  meeting's transcript has been deleted.

A meeting that has been deleted is refused (`Unauthorized`), as subscribing to
it is. An entry is removed by DynamoDB's TTL some time after its expiry; it is
never answered after that expiry, whether or not it has been removed.

An item larger than 64 KB is answered as a `stub`, and an answer stops before
it would pass 4 MB, with `more: true`, so the next page continues from there.

### Connection limits

| Limit | Value | What a client does |
|---|---|---|
| Idle timeout | 10 minutes without a frame (API Gateway) | Send `ping` every 4 minutes. |
| Connection lifetime | 2 hours (API Gateway) | Open a new connection before then (the web UI does so at 1 h 50 m, or 2 minutes before the ID token expires), subscribe and catch up on it, then close the old one. |
| Client frame | 16 KB | Larger frames are refused with an `error` frame. |
| Subscriptions | 50 per connection | A further subscribe is refused with `LimitExceeded`. |
| Subscription argument | 900 bytes (UTF-8) per string argument | A longer argument is refused with `ValidationError`. |
| Server message | Frames are kept under 120 KB; larger single items arrive as `stub` | Read the item with its query. |
| Throttling | 1,000 messages a second with a burst of 500, per stage | Back off and reconnect. |

## Polling mode

Where a WebSocket cannot be used, the same subscriptions are served by polling
`changesSince`. The web UI does this:

- when the stack's web UI configuration sets the realtime mode to `poll`, which
  it does when `ApiEndpointVisibility` is `PRIVATE` (the WebSocket API cannot
  be private);
- when the browser's `localStorage['lma.realtimeMode']` is `'poll'`;
- automatically after three connection attempts in a row fail (for example
  behind a proxy that blocks WebSockets). It tries the WebSocket again every
  5 minutes.

It polls every 2 seconds for each open meeting and every 10 seconds for the
lists, and pauses while the tab is hidden. Because polling reads the journal,
transcripts show final segments only (no partial lines), and an assistant's
answer appears when it is complete rather than token by token. A whiteboard or
consent change costs the page one more read, of the item itself.

## Private endpoints and AWS WAF

- **`ApiEndpointVisibility`** (`REGIONAL` by default): `PRIVATE` makes the REST
  API reachable only through the `execute-api` interface VPC endpoints listed
  in **`ApiVpcEndpointIds`**. The web UI and the capture clients then work only
  from networks that reach those endpoints, and the web UI polls. If you change
  only `ApiVpcEndpointIds` on an existing stack, the new list takes effect when
  the API's `prod` stage is next deployed (API Gateway console, **Deploy API**).
- **`ApiAllowedIPv4Ranges`** (`0.0.0.0/0` by default): any other value creates
  a regional AWS WAF web ACL that allows only those IPv4 ranges and associates
  it with the REST API. The realtime WebSocket API cannot be associated with
  AWS WAF.

See [Infrastructure & Security](infrastructure-and-security.md#lma-rest-and-realtime-websocket-apis)
for the full list of the APIs' controls.

## Logging

API Gateway access logs for the REST and WebSocket APIs are **off by default**
(`EnableApiGatewayAccessLogs` is `false`). Without them every request is still
recorded: the dispatcher function logs one line per request (the field, the
auth mode, the caller, the status and the duration), the WebSocket handler one
per connection, and the authorizer one per decision, with refusals counted in
the `ApiAuthorizerDenials` metric. No log line holds a token, a header or an
argument.

To turn access logs on:

1. Make sure the Region's API Gateway account setting names a CloudWatch Logs
   role. This setting is shared by every API in the account and Region, and
   LMA neither creates nor changes it. If a role is already set there, it is
   used as it is. Otherwise create a role that `apigateway.amazonaws.com` can
   assume, with the AWS managed policy `AmazonAPIGatewayPushToCloudWatchLogs`,
   and set it in the API Gateway console under **Settings**, or with
   `aws apigateway update-account --patch-operations op=replace,path=/cloudwatchRoleArn,value=<role ARN>`.
2. Update the stack with `EnableApiGatewayAccessLogs` set to `true`. The update
   fails if no role is set.

Removing the account's role later stops log delivery for every API in the
Region that writes access logs, not only LMA's.

## Deprecated parameters

`EnableAppSyncApiCache`, `AppSyncApiCacheInstanceType` and
`AppSyncFieldLogLevel` are still accepted, so existing parameter files and
update commands keep working, but they have no effect. They will be removed in
a later release.

## Running the API locally

For development, `make local-api` runs the same dispatcher and realtime handler
on your machine, bound to `127.0.0.1`. See [Local mode](local-mode.md).

## Related

- [LMA SDK](lma-sdk.md): `client.api` calls the REST API from Python.
- [LMA CLI](lma-cli.md)
- [WebSocket Streaming API](websocket-streaming-api.md): the transcriber's audio
  streaming protocol.
- [Infrastructure & Security](infrastructure-and-security.md)
- [Monitoring](monitoring.md)
