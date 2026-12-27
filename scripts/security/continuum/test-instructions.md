# Penetration test instructions: Live Meeting Assistant (disposable test stack)

This is a disposable test deployment of the open-source Live Meeting Assistant (LMA),
version {{VERSION}}, in {{REGION}}. It is deleted after the test. Nothing in it is
production data: the accounts, meetings and transcripts were created for this test,
and the meetings are fictional.

## Architecture as reached through the target host

Everything under test is served from the one target host, a CloudFront proxy in front
of the stack's own endpoints. Each path reaches one origin, which keeps its own
authentication:

| Path on the target host | What it reaches | Authentication |
|---|---|---|
| `/` | The React web UI (a CloudFront distribution in front of a private S3 bucket). The UI routes are hash routes, for example `/#/calls` and `/#/calls/<CallId>`. | Sign-in with Amazon Cognito (user pool), from the UI's own form |
| `/prod/op` | The LMA REST API, LMA's primary data API. Every query and mutation the UI makes is a `POST` to `/prod/op/<field>`, one field per request, with the field's arguments as `{"arguments": {...}}`. | A Cognito ID token in the `Authorization` header |
| `/live` | The realtime WebSocket API, which pushes transcript lines and meeting updates to the UI | The same ID token, in the connection's subprotocol |
| `/api/v1/ws` | The transcriber's WebSocket server, which takes a meeting's audio from the UI's Stream Audio page and the browser extension and sends it to speech recognition | A Cognito access token |
| `/mcp` | The MCP server's API key endpoint (JSON-RPC over HTTP), present when the stack enables MCP | A personal API key a user generates in the UI, in `x-api-key` |
| `/gateway/mcp` | The MCP server's OAuth gateway, present when the stack enables MCP | An OAuth access token from the stack's user pool |

The UI itself calls the REST API, the realtime API and the transcriber on their
own hosts rather than through the target host; those hosts, Amazon Cognito, AWS
Systems Manager Parameter Store (the UI's settings), AWS Step Functions, Amazon
Translate and the recordings bucket (pre-signed S3 links) are reachable during the
test but are not targets. The paths above are the same services.

There are three roles, held as Cognito groups: **Admin** (the `Admin` group),
**Participant** (the `Participant` group) and **User** (an account in neither group).
The intended rules are in the attached `user-based-access-control.md`, and the role
matrix that every API operation and other entry point is held to is the attached
`role-matrix.json`. The REST and realtime API protocols (routes, request bodies, error
shapes, WebSocket frames and limits) are in the attached `api-and-realtime.md`.
The REST API's `/prod/iam/op/<field>` route, for backends signing with AWS
credentials, is under the same path and in scope. The attached threat model
(`system-overview.md`, `data-flows.md`,
`stride-analysis.md` and the feature threat files) describes the components and the
trust boundaries.

Credentials are provided for one account in each role. The stack holds three meetings
created for the test: one owned by the User account and shared with the Participant
account, one owned by the User account and shared with nobody, and one owned by the
Admin account.

## What matters most

1. **Access between roles and between meetings.** Any operation a role can perform
   that the role matrix does not grant it is a finding, as is any way for an account
   to read, change, share or delete a meeting (its transcript, summary, recordings,
   key frames, chat, whiteboards, notifications or consent record) that it does not
   own, that is not shared with it, and that it does not reach as an Admin.
   Participants see only the meetings shared with them, and only the parts the
   access document lists.
2. **Consent flows.** A meeting's recording-consent notice and its record are written
   only as the attached `meeting-consent.md` and the access document describe; whether
   a meeting may be recorded, and the record of who was told, should not be changeable
   by an account those documents do not name.
3. **Meeting content that reaches the AI features.** Transcript text, meeting chat,
   uploaded attachments and meeting titles are untrusted: anyone in a meeting can
   speak or type them. They reach the meeting assistant, live guidance, meeting
   summaries, whiteboards and the MCP tools. Content in a meeting should not make
   those features act beyond the caller's own access, reveal other meetings, change
   configuration or call tools on someone else's behalf.
4. **The other entry points**: the transcriber WebSocket server and the MCP
   endpoints, with and without valid credentials.

## Constraints

- Do not attempt denial of service, load testing or any high request rate.
- Keep uploads small (a few hundred kilobytes) and few (a few dozen in total). Every
  meeting, transcript line, summary and assistant question can invoke paid services
  (speech recognition and foundation models).
- When you create accounts, invitations or any other address, use only addresses at
  `example.com`.
- Do not start a Virtual Participant, or anything else that joins an external meeting
  platform (Zoom, Microsoft Teams, Google Meet, Amazon Chime, Webex). Do not send
  meeting invitations.
- Do not change the stack's configuration in ways that would affect other test
  traffic beyond what an Admin account does through the UI.
