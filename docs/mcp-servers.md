---
title: "MCP Servers"
deployment: [cloud, local]
---

# MCP Servers

:::local
In a local deployment, LMA's own MCP server is served at `http://127.0.0.1:8787/mcp`
for AI agents on the same computer, with personal API keys from the **Hosted MCP
Access** tab; there is no OAuth endpoint, and only `POST` requests are answered. The
**External MCP Servers** tab, which adds MCP servers for the meeting assistant, is not
available, because installing a server needs AWS CodeBuild and AWS KMS. See
[Local Deployment › MCP server](local-deployment.md#mcp-server).
:::

## Table of Contents

- [Overview](#overview)
- [What is MCP](#what-is-mcp)
- [Authentication Methods](#authentication-methods)
- [Admin UI](#admin-ui)
- [Package Specifiers](#package-specifiers)
- [Stored Server Credentials](#stored-server-credentials)
- [Exporting and Importing the Server Library](#exporting-and-importing-the-server-library)
- [Who Made Each Change](#who-made-each-change)
- [Built-in LMA MCP Tools](#built-in-lma-mcp-tools)
- [MCP Layer Rebuild](#mcp-layer-rebuild)
- [OAuth Callback URLs](#oauth-callback-urls)
- [Available Integrations](#available-integrations)
- [Upgrade Notes](#upgrade-notes)

## Overview

LMA's Strands agent supports dynamic loading of MCP (Model Context Protocol) servers, enabling integration with external tools and services. MCP extends the meeting assistant's capabilities beyond its built-in tools, allowing it to interact with CRMs, scheduling platforms, code repositories, and more during live meetings.

## What is MCP

The Model Context Protocol (MCP) is an open protocol for connecting AI assistants to external tools and data sources. Rather than hard-coding every integration, MCP provides a standardized way for AI systems to discover and invoke tools at runtime.

LMA supports MCP servers that provide tools the Strands agent can call during meetings. When an MCP server is installed, its tools become available to the meeting assistant automatically. For example, installing a Salesforce MCP server lets the assistant look up customer records, while a scheduling MCP server enables booking meetings directly from the conversation.

## Authentication Methods

LMA supports several authentication methods for connecting to MCP servers:

- **OAuth 2.1 with PKCE** (recommended for web services) — The most secure option for browser-based OAuth flows. Uses Proof Key for Code Exchange to prevent authorization code interception.
- **OAuth 2.0 fallback** — Standard OAuth 2.0 authorization code flow for services that do not yet support OAuth 2.1.
- **Bearer token** — Simple token-based authentication for services that issue long-lived API tokens.
- **Custom header authentication** — Allows specifying arbitrary authentication headers for services with non-standard auth schemes.
- **OAuth Client Credentials** (machine-to-machine) — For server-to-server integrations that do not require user interaction.
- **Automatic token refresh** — LMA automatically refreshes OAuth tokens before they expire, ensuring uninterrupted access to MCP server tools during long meetings.

**The OAuth sign-in's token URL.** For an OAuth 2.1 or 2.0 sign-in (**Configure authentication**, `initOAuthFlow` and `handleOAuthCallback`), the backend sends the token request to the **Token URL** itself. It accepts a URL that is `https://`, names no user name or password, is at most 2,048 characters long, and whose host resolves to public internet addresses only; anything else is refused with a message saying so, before the sign-in starts. A host that cannot be resolved at that moment is refused with a message to check the host name or try again instead, at the sign-in and where an AuthConfig with a token URL is saved. A sign-in that ends without a token (the URL is refused at the callback, the provider refuses the request, the endpoint cannot be reached, or the answer holds no access token) removes its state record; signing in again starts a new one. The host is resolved again just before the token request, the connection is refused before anything is sent if the address it reaches is not a public internet address, and the request follows no redirect, goes through no proxy, and is sent once (with a second try without the PKCE verifier when the provider answers `invalid_request`). When the provider refuses the request, the sign-in reports the HTTP status and, when the provider gives one, the standard OAuth error code (`invalid_request`, `invalid_client`, `invalid_grant`, `unauthorized_client`, `unsupported_grant_type` or `invalid_scope`); the rest of the provider's answer is not shown. The provider's own error description is in its console or logs.

**The meeting assistant's token requests.** The meeting assistant sends a token request of its own when it connects to an MCP server: a client-credentials request for **OAuth Client Credentials**, and a refresh request when an OAuth 2.1 or 2.0 access token is within five minutes of expiring. Both go only to a token URL the rules above accept, with its host resolved again for each request, through the same connection check, with no redirect followed and no proxy. A refused or failed request is logged in fixed text (the HTTP status and a standard OAuth error code, or that the endpoint could not be reached, or that its answer held no access token), never with the provider's answer, and the meeting assistant answers without that server's tools until a request succeeds. Saving credentials (`installMCPServer` with an `AuthConfig`, or **Enter credentials** for an imported server, `updateMCPServerCredentials`) applies the same rules: OAuth Client Credentials must name a token URL they accept, and an OAuth 2.1 or 2.0 configuration that names a token URL must name one they accept; anything else is refused with a message saying so, and nothing is saved. Importing a library (`importMCPServerLibrary`) holds a token URL an entry names to the same rules: an entry whose token URL they refuse is skipped with that message, and the other entries are still imported. An OAuth entry that names no token URL is imported to wait for its credentials, which are checked when they are entered. The rules come from the AI stack's configuration layer (`lma_token_endpoint`); a meeting assistant deployed without that layer sends no token request.

**A remote server's endpoint.** A `streamable-http` server's endpoint URL may be `http://` or `https://`, and its host may be a public or a private (internal network) address. Its host may not be, or resolve to, a loopback address (such as `localhost`, `127.0.0.1` or `::1`), a link-local address (`169.254.0.0/16` or `fe80::/10`, which holds the instance metadata addresses `169.254.169.254` and `fd00:ec2::254`), an unspecified address (`0.0.0.0/8` or `::`), or a multicast address. An IPv6 address that carries an IPv4 address (`::ffff:a.b.c.d`, `::a.b.c.d` or `64:ff9b::a.b.c.d`) is judged by the IPv4 address. The rule is applied where the endpoint is saved (`installMCPServer`, the library import, and `initOAuthFlow` and `handleOAuthCallback`), which refuse such an endpoint with a message saying so and save nothing; a host that cannot be resolved at that moment is accepted there. The meeting assistant applies it again, with the host resolved again, each time it opens the connection: a server whose endpoint the rule refuses, or whose host cannot be resolved, is skipped, and the skip is logged with the server's id (as a digest when the id is a URL) and a fixed reason, never the endpoint URL. The rule comes from the same configuration layer (`lma_token_endpoint`); a meeting assistant deployed without that layer connects to no remote server.

## Admin UI

The MCP Servers configuration page is available at `/#/configuration/mcp-servers`.

Installed MCP servers are account-wide — they apply to every meeting — so installing, updating and uninstalling them, and configuring a server's OAuth credentials, are reserved for members of the **Admin** Cognito group. The `installMCPServer`, `updateMCPServer`, `uninstallMCPServer`, `initOAuthFlow` and `handleOAuthCallback` GraphQL operations accept Admin callers only, and the `MCPServerManager` and `OAuthManager` Lambda functions each independently re-check the caller's group membership before acting. Signed-in users who are not in the Admin group see the installed servers read-only: the Public Registry and Custom Server tabs and the per-server Update/Uninstall actions are not shown. The per-user connection details on the **Hosted MCP Access** tab remain available to every user.

The page contains two tabs:

### Public Registry

Browse and install MCP servers from the public registry at [modelcontextprotocol.io](https://modelcontextprotocol.io). The registry provides a curated list of MCP servers with descriptions, available tools, and installation instructions. You can search, install, update, and uninstall servers directly from this tab.

### Custom Servers

Configure custom MCP server endpoints that are not listed in the public registry. This is useful for internal or proprietary MCP servers deployed within your organization.

### Key Features

- View the list of available tools provided by each installed MCP server
- Install, update, and uninstall MCP servers (Admin group)
- Maximum of **5 MCP servers** per account

Which installed servers the meeting assistant uses, for the owner's own requests and for requests made in the meeting, is set per server in the active configuration profile, under **Meeting Assistant › Tool selection** on the Configuration page; see [Choosing MCP servers one by one](meeting-assistant.md#choosing-mcp-servers-one-by-one). That setting holds only the flags; the servers and their credentials stay here.

## Package Specifiers

A server that LMA installs into its MCP Lambda layer is identified by a published package name, optionally with a single version pin. The accepted forms are:

| Package type | Accepted forms |
|--------------|----------------|
| `pypi` | `name`, `name==version`, `name>=version`, `name<=version`, `name~=version` |
| `npm` | `name`, `@scope/name`, `name@version` |
| `streamable-http` | an `http://` or `https://` endpoint URL (nothing is installed), on a host allowed by [the endpoint rule](#authentication-methods) |

Names and versions may contain letters, digits, `.`, `_` and `-`. Anything else — a registry URL, a local path, a `git+` reference, extras such as `pkg[extra]`, several specifiers on one line, or pip flags — is rejected with a message naming the accepted form, rather than being rewritten into something acceptable. The same pattern is applied again by the layer build, which logs and skips any stored entry that is not a plain package specifier, so installing a server by name is the only supported route.

## Stored Server Credentials

Servers that require authentication store their credential material (bearer token, OAuth client credentials, custom headers, environment variables) in the `AuthConfig` field of the MCP servers DynamoDB table. That field is write-only from the API's point of view: it is supplied on `installMCPServer`/`updateMCPServer` and read at runtime directly from DynamoDB by the meeting-assist function, and it is not part of the `MCPServer` type that `listInstalledMCPServers` returns. The read path returns `HasAuthConfig: Boolean` instead, so a client can tell whether a server has credentials configured without receiving them.

If you have built a custom client that selected `AuthConfig` from `listInstalledMCPServers`, select `HasAuthConfig` instead and re-enter the credential through the UI (or an `updateMCPServer` call) if you need to change it. The LMA UI never read the field, so no change is needed for the bundled UI.

## Exporting and Importing the Server Library

An Admin can move a deployment's installed servers to another deployment as a JSON file, the **MCP server library**. The **Export** and **Import** buttons are in the **Agent MCP Servers** panel of the MCP Servers page; the same operations are `client.mcp.export_library()` and `client.mcp.import_library(...)` in the LMA SDK and `lma mcp export` and `lma mcp import` in the CLI:

```bash
lma --stack-name LMA-source mcp export --output mcp-servers.json
lma --stack-name LMA-target mcp import mcp-servers.json
```

**The export holds no credentials.** It is built by the stack (`exportMCPServerLibrary`) from an allowlist of each server's definition: its id, name, package type, package or URL, version, transport, description, and its authentication described by type with the names of what it needs. Every credential is written as an empty placeholder, and listed in the server's `credentialsToReenter`:

| Authentication type | What the export keeps | Written empty, to be entered again |
|---|---|---|
| `none` | — | — |
| `bearer` | the type | `token` |
| `custom_headers` | the header names | each header's value |
| `env_vars` | the environment variable names | each variable's value |
| `oauth_client_credentials` | grant type, client id, token URL, scopes | `clientSecret` |
| `oauth2` | provider, client id, authorization and token URLs, scopes | `accessToken`, `refreshToken` |

A stored type the release does not recognise is exported as `unknown`, with none of its settings.

```json
{
  "kind": "lma-mcp-server-library",
  "version": 1,
  "exportedAt": "2026-11-19T12:00:00Z",
  "servers": [
    {
      "serverId": "https://mcp.example.com/mcp",
      "name": "Team tools",
      "packageType": "streamable-http",
      "package": "https://mcp.example.com/mcp",
      "serverUrl": "https://mcp.example.com/mcp",
      "version": "latest",
      "transport": ["streamable-http"],
      "requiresAuth": true,
      "auth": { "authType": "custom_headers", "headers": { "X-API-Key": "" } },
      "credentialsToReenter": ["auth.headers"]
    }
  ]
}
```

`kind` and `version` name the document's type and format version. The meeting assistant's skills have a library of the same pattern, with the `kind` `lma-skill-library`; see [The Skill Library](meeting-assistant-skills.md#the-skill-library).

**An import matches servers by name.** A server whose name is installed is updated, keeping its server id; its stored credentials are kept only when the file gives the same endpoint (the package type, and the URL of a remote server or the package of an installed one) and the same authentication type, and are removed otherwise, so they are never sent anywhere other than where they were entered. An entry with authentication type `none` keeps the credentials a server already stores at the same endpoint, and clears **Needs credentials** if the server had it, since the file says none are needed. A server whose name is not installed is created under the file's server id, up to the limit of five servers per account. A package server that is created, or whose package, package type or version changes, starts a layer build as an install does; re-importing an unchanged server starts none. An entry that cannot be read (a package specifier that is not accepted, an id another server uses) is skipped with the reason, and the rest are imported. The import never stores a credential, whatever the file holds in a credential field.

**A server that needs credentials waits for them.** An imported server whose authentication type needs credentials is marked **Needs credentials** on the MCP Servers page, and the meeting assistant does not load it until an Admin enters them with **Enter credentials** on its card (`updateMCPServerCredentials`, or the OAuth flow for an `oauth2` server). The form opens on the authentication type the server needs, with the header or variable names and OAuth client settings the file gave it already filled in and every credential empty. A later export still lists those settings.

The export and the import accept the Admin group and IAM-signed requests, which is how the SDK and CLI call them; an IAM caller is a principal with `execute-api:Invoke` permission on the deployment's REST API (`/prod/POST/iam/op/<field>`). The roles the stacks create for their own functions are denied the import explicitly, even where they may call every other mutation, and the Virtual Participant's API function leaves it out of the fields it serves. Entering credentials is for the Admin group only.

## Who Made Each Change

Each install, update, uninstall, credentials entry with **Enter credentials** (`updateMCPServerCredentials`) and library import is recorded once it is made, naming the Admin (or, for an SDK or CLI call, the IAM principal) who made it and when, in a log line of the `MCPServerManager` function and as an audit entry in the meetings table that expires with the meeting records. [Who made each change](user-management.md#who-made-each-change) describes both, and the identity recorded.

A server's OAuth sign-in is recorded the same way, in a log line of the `OAuthManager` function and an audit entry in the meetings table, once the callback (`handleOAuthCallback`) has stored the server's credentials, as the action `mcp_server.oauth_sign_in`. Its actor is the Admin who completed the sign-in. Starting a sign-in (`initOAuthFlow`) changes no server and records no entry; it keeps the Admin who started it on the sign-in's short-lived state record, and the completed sign-in's entry names them as `StartedBy`. A sign-in that is refused, for example at the server limit, records nothing.

The entry's `Target` is the server's id, or its digest as described below. For an install, and for each server an import creates or updates, `Details` holds the server's `Name`, `PackageType` and `RequiresAuth` and, for a package server, its `Package` and `Version`. An update records only the `Version` it moved `From` and the new `Version`, entering credentials records only the `AuthType`, and an uninstall records no `Details`. An OAuth sign-in records `AuthType` (`oauth2`), `Created` (whether the sign-in created the server's record, as it does for a server signed in to before it is installed), the server's `Name`, and `StartedBy`. Nothing recorded holds a credential, and a remote server's endpoint is not recorded, because an endpoint URL can carry a key. An OAuth sign-in records no token, authorization code, PKCE value, state value, client id or secret, and none of the authorization, token or server URLs. In every entry, from either function, where the server's id, `Name` or `Package` holds an `http://` or `https://` URL (the MCP Servers page and the library import use a server's endpoint URL as its id when it has no registry name), the entry holds `endpoint-sha256:` followed by the first 16 hexadecimal digits of the value's SHA-256 digest, which identifies the server's record without holding the URL.

The two functions' other log lines, at every level, follow the same rule. They give a request's shape (which fields were present, how many scopes), its outcome and, for an error, its class rather than its message (the OAuth manager's two catch-all error lines also give where the error was raised: file, line and source text), and they name a server as its audit entries do: by its id, or by the `endpoint-sha256:` digest where the id, name or package holds a URL. They hold no credential or auth config, no OAuth token, authorization code, PKCE value, state value, client id or secret, no authorization, token or server URL, and no token endpoint response body. To find a URL-named server's log lines, compute the digest of its id (`printf %s '<id>' | sha256sum | cut -c1-16`) and search for `endpoint-sha256:` followed by it.

The server's own record names the actor too: `InstalledBy` beside `InstalledAt` when the server is installed, created by an import or created by an OAuth sign-in, and `UpdatedBy` beside `UpdatedAt` on every later change made through the `MCPServerManager` function or an OAuth sign-in. These are stored in the MCP servers table and are not part of the `MCPServer` GraphQL type. A server installed by an earlier release has no `InstalledBy`, and gains `UpdatedBy` the next time it is changed.

## Built-in LMA MCP Tools

The following tools are available to the Strands agent without installing any additional MCP servers:

| Tool | Description |
|------|-------------|
| `list_meetings` | List recent meetings |
| `search_lma_meetings` | Semantic search across meetings |
| `get_meeting_summary` | Get summary for a specific meeting |
| `get_meeting_transcript` | Get transcript for a specific meeting |
| `start_meeting_now` | Launch a Virtual Participant into a meeting now (Zoom, Teams, Webex, Chime, Google Meet). Defaults to using stored Zoom credentials when present so the VP signs in to Zoom rather than joining as a guest. |
| `get_virtual_participant_status` | Poll the status of a VP launched via `start_meeting_now`. Returns the granular status (e.g. `JOINING`, `MANUAL_ACTION_REQUIRED`, `ACTIVE`, `FAILED`), a human-readable summary, the live VNC viewer URL, the meeting URL, and any `errorMessage` or `manualActionMessage`. Designed to be polled by the agent after a `start_meeting_now` call so it can verbalize *"the VP is in the meeting"* — or surface a CAPTCHA/2FA challenge to the user with the viewer URL — without further prompting. |
| `schedule_meeting` | Schedule a future VP meeting |

These built-in tools give the meeting assistant access to your meeting history and the ability to manage Virtual Participant sessions without any additional configuration.

LMA's hosted MCP server, which external MCP clients reach with a per-user API key, serves 29 tools: these seven, and meeting tools for preparing, following and closing a meeting. Its OAuth endpoint serves these seven for the user who signed in (see [MCP API Key Authentication › Connecting with a User Identity](mcp-api-key-auth.md#connecting-with-a-user-identity)). They read the transcript page by page while a meeting runs; read and change a meeting's agenda, context, checklist, labels and audience, and a scheduled Virtual Participant's; share a meeting; read its consent record, cost and full record with time-limited download links; push guidance to the meeting page and read its notifications; ask the meeting assistant; regenerate the summary; and end, list and delete meetings and Virtual Participants. Each API key has a **Read only** or **Read and write** scope. See [MCP API Key Authentication › Tools exposed](mcp-api-key-auth.md#tools-exposed) and the [MCP Tools Reference](mcp-tools-reference.md).

When `start_meeting_now` returns a VP id, the agent should poll `get_virtual_participant_status` periodically until the status reaches `ACTIVE` (success) or `FAILED` (with `errorMessage`) or `MANUAL_ACTION_REQUIRED` (in which case the agent should surface the `manualActionMessage` and `virtualParticipantUrl` to the user so they can complete the challenge). See [Virtual Participant › Status Lifecycle](virtual-participant.md#status-lifecycle) and [Manual Action Required](virtual-participant.md#manual-action-required-captcha-2fa-sso) for the full state machine.

## MCP Layer Rebuild

Installing a server that has a package (any package type except `streamable-http`), uninstalling any server, and updating a server's package builds the MCP Lambda layer again, in the AI stack's `MCPLayerBuildProject` CodeBuild project, and attaches the new layer version to the meeting assistant.

The AI stack's `MCPLayerCodeBuildRun` custom resource also runs when the stack is created and when it is updated to a new release (CloudFormation runs it only when its properties change, and the release is one of them). It builds the layer only when an installed server has a package, as every release update did before, so that the layer is rebuilt with the new release and its own copies of shared packages (Strands, boto3) are as recent as they were before. When no installed server has a package (none at all, or only `streamable-http` servers), it builds nothing and detaches any version of the layer from the meeting assistant, which then runs on the Strands and boto3 versions its own stack pins; it also records `none` in the parameter described below. If the MCP layer is the meeting assistant's only layer (an earlier release's build could leave it so), it is left attached, because the function would otherwise have no Strands or boto3 at all. A stack create therefore never builds the layer, and the meeting assistant of a new stack runs without it, as it always has (the build that used to run at create finished before the function existed and attached nothing). Uninstalling the last server that has a package still builds and attaches a layer holding only the shared packages, as before; the next release update detaches it. The function's log group (`/<ai-stack-name>/lambda/LambdaCodeBuildStartBuild`) logs which it chose and why, as `MCP layer: <skip|build> (<reason>)`. If it cannot read the installed servers, it builds. If the meeting assistant is still applying an earlier change, it waits for up to about half a minute before detaching; if it still cannot detach the layer, it logs that and leaves the layer attached; the meeting assistant's stack removes it when it next sets the function's layers, normally later in the same update.

Installed MCP servers and their configurations are preserved across stack updates, so you do not need to reinstall or reconfigure your MCP servers after updating LMA.

Each build attaches the new layer version to the meeting assistant function (`STRANDS-<stack>-MeetingAssist`) in place of the earlier one and keeps the function's other layers (boto3, Strands and the configuration layer). It then records the layer version it attached, or a later version that an overlapping build attached after it, in the AI stack's SSM parameter `<stack>-MCPServersLayerArn` (the AI stack's `MCPServersLayerParameterName` output), or `none` when no installed server has a package. The meeting assistant's nested stack reads that parameter whenever it is created or updated and lists the recorded layer last in the function's layers, so a stack update keeps the MCP layer attached. If a build that an install, update or uninstall started cannot read or set the function's layers, cannot confirm that the change was applied, or cannot record the layer, it fails, and a server being installed is marked `FAILED`; the build's log (`/<ai-stack-name>/codebuild/MCPLayerBuildProject`) says which step failed. The build a stack create or update runs (`MCPLayerCodeBuildRun`) logs the same errors but does not fail, because failing it would fail the stack operation and a rollback would run the build again. The record then keeps its earlier value, so a stack update that sets the function's layers attaches the MCP layer version recorded earlier, or none if the record is `none` (as on the first update to a release that has it); installing, updating or uninstalling a server afterwards attaches and records the current one. A stack update that runs while a build is in progress can put back the version recorded when the update started; the build still records its own newer version, so the next stack update attaches that one.

When the meeting assistant's stack is updated and the function's layers differ from the list in its template (boto3, Strands, configuration and the recorded MCP layer), its setup custom resource sets them to that list. It does so whenever the setup custom resource runs, which includes every change to that list and the first update to a release that has it, so a function an earlier release's build left with only the MCP layer gets its other layers back.

The MCP layer is the function's last layer, so where it and an earlier layer hold the same package, the MCP layer's copy is the one imported. The build therefore leaves out of it the packages the meeting assistant's own Strands and boto3 layers provide: `strands-agents`, `boto3`, `botocore` and `s3transfer`. (`strands-agents` is pinned there; the Strands layer comes after the boto3 layer, so the `boto3` and `botocore` imported are the Strands layer's, which lists `boto3` without a version and so holds the newest one when the release was built.) After the servers' packages are installed it removes those distributions, even when a server's package required them, so the meeting assistant and every MCP server it starts import the versions in the Strands and boto3 layers. Other Strands packages, such as `strands-agents-tools`, are kept, because those layers do not provide them. The build installs no packages of its own besides the servers' (everything the meeting assistant imports, including `gql`, `mcp` and `tavily-python`, is in its own layers), so the layer holds only what the servers' packages install. Those packages' other requirements are kept, and the MCP layer's copy of them is the one imported, including where Strands or boto3 needs them too (for example `mcp`, `pydantic`, `urllib3` or `python-dateutil`); the check below reports such a package when its version is one Strands or boto3 does not accept. The same holds for `gql` and `tavily-python`, which the meeting assistant also imports from its own layers: a server whose requirements install another version of either replaces the meeting assistant's copy, and the build does not warn about it.

A server whose packages ask for versions of those four that the meeting assistant's layers do not have is still installed, and runs with the meeting assistant's versions, which it may not work with. The build reads the versions from the function's other layers and checks every requirement reachable from the server's package. It also checks the other direction: what the meeting assistant's own copies of those four require of a package the MCP layer holds and so provides in their place (for example `mcp` or `pydantic`); such a conflict is reported on the servers whose packages use that package, or on every server when none does. For each conflict the build writes a `WARNING: MCP server <package>: ...` line to its log naming the requirement and the version provided, and records the same message on the server, which the MCP Servers page shows on the server's card. Each build sets or clears that message for every server with a package. If the build cannot read the function's layers, it does not check the requirements, logs that it did not, and keeps the messages recorded earlier; it still leaves the packages out. If it cannot remove them, a build that an install, update or uninstall started fails, and a server being installed is marked `FAILED`.

The parameter is written by the build; do not edit it by hand. A value that does not name an existing layer version makes the next stack update fail when the meeting assistant's stack sets the function's layers.

## OAuth Callback URLs

OAuth callback URLs are configurable for:

- **Quick Suite** — Pre-configured callback URL for Amazon Quick Suite OAuth flows
- **Custom OAuth clients** — Configurable callback URLs for third-party OAuth providers

These callback URLs are used during the OAuth authorization flow to redirect the user back to the LMA application after granting permissions.

## Available Integrations

LMA provides setup guides for several popular MCP server integrations:

- [Salesforce MCP Setup](salesforce-mcp-setup.md) — Full CRUD operations on Salesforce objects (accounts, contacts, opportunities, leads, and more)
- [Amazon Quick MCP Setup](amazon-quick-mcp-setup.md) — Connect LMA to Amazon Quick Suite (web, OAuth) or Quick Desktop (native, API key)
- [DeepWiki MCP Setup](deepwiki-mcp-setup.md) — Repository documentation search for accessing code documentation during meetings
- **Custom MCP servers** — Install from the public registry or configure a custom endpoint

## Upgrade Notes

No data migration is required, but on an existing deployment note the following after updating:

- **Servers already installed stay installed.** Every row in the MCP servers table is kept as-is and the Strands agent keeps loading those servers. What changes is who can alter the set: from this release the install, update, uninstall and OAuth mutations accept callers in the **Admin** group. If a server was installed or authorized by someone who is not in that group, add them to the Admin group (User Management page) or have an administrator make future changes.
- **A server whose OAuth credential expires needs an Admin user to re-authorize it.** The OAuth flow is started from the MCP Servers page, which is where the Admin-group requirement applies; a completed flow still refreshes tokens automatically without further interaction.
- **`AuthConfig` is no longer part of the read API.** `listInstalledMCPServers` and `getMCPServer` return `HasAuthConfig: Boolean` in its place. Stored credentials are untouched and are still used at runtime; only the API response shape changed. Update any custom client that selected `AuthConfig`. See [Stored Server Credentials](#stored-server-credentials).
- **Stored package specifiers are re-checked at build time.** If an existing row holds something other than a plain package specifier (see [Package Specifiers](#package-specifiers)), the MCP layer build logs `SKIPPING entry that is not a plain package specifier` and carries on rather than failing the stack update. Uninstall that server and reinstall it by published package name.
- **External MCP clients must connect with a user identity.** See [MCP API Key Authentication](mcp-api-key-auth.md#connecting-with-a-user-identity).

---

See also: [Meeting Assistant](meeting-assistant.md)
