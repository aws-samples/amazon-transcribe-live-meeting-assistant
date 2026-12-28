---
title: "Embedding LMA Components in Your Application"
deployment: [cloud]
---

# Embedding LMA Components in Your Application

## Overview

LMA provides an **embeddable component page** that allows you to integrate individual LMA UI components directly into your own application using iframes. This enables you to offer LMA-powered meeting features — live transcription, meeting summaries, AI chat assistants, virtual participant live views, and audio streaming — all within your own product's UI, without requiring users to navigate to the full LMA application.

The embed page is a chrome-free (no navigation sidebar, top bar, or breadcrumbs) rendering of LMA components, fully controlled via **URL query parameters** and optionally via the **postMessage Web API** for cross-origin communication.

## Why Embed LMA Components?

### Use Cases

**White-Label Meeting Intelligence**
- Embed live transcription and AI summaries directly in your customer-facing application
- Offer meeting recording and analysis as a feature of your platform
- Maintain your own branding while leveraging LMA's backend

**Custom Meeting Dashboards**
- Build dashboards that combine LMA meeting data with your own application data
- Show only the components relevant to your users (e.g., transcript only, or chat only)
- Control layout and visibility to match your UI design

**Virtual Participant Integration**
- Embed the VNC live view of a virtual participant in your meeting management UI
- Show real-time meeting transcripts alongside your own meeting controls
- Monitor virtual participant status from within your application

**Automated Meeting Workflows**
- Pre-populate meeting fields from your application, and start recordings automatically when LMA is framed by your page
- Control meeting lifecycle (start/stop) programmatically via postMessage
- Receive meeting events (started, stopped, errors) in your parent application

## Prerequisites

- LMA deployed and accessible (v0.2.23 or later)
- Your LMA CloudFront endpoint URL (found in CloudFormation Outputs as `CloudFrontEndpoint`)
- Your application's origin listed in the stack parameter `AllowedEmbedOrigins` (see
  [Allowing your application to frame LMA](#allowing-your-application-to-frame-lma)). Without it the
  browser refuses to show LMA in an iframe on any origin but LMA's own, and the embed exchanges no
  `postMessage` messages with your page.
- One of the following authentication approaches configured:
  - **Cognito login** (default) — users log in via LMA's Cognito User Pool
  - **Cognito Identity Federation** — users authenticate via your IdP, federated through Cognito
  - **Token passing via postMessage** — in addition to the sign-in inside the iframe, your app passes the
    signed-in user's Cognito tokens to the iframe, which checks them before it shows the component

## Allowing your application to frame LMA

The web UI's CloudFront distribution sends a `Content-Security-Policy` whose `frame-ancestors`
directive names the origins whose pages may show LMA in an iframe. By default it names only LMA's own
origin (`frame-ancestors 'self'`, together with `X-Frame-Options: DENY`), so a browser shows an
embedded component only on a page served from the LMA CloudFront URL itself.

To embed components in your own application, set the stack parameter **`AllowedEmbedOrigins`**
(console label *Origins Allowed to Embed the Web UI*, in the *Amazon CloudFront Configuration* group)
to the origins of the pages that will contain the iframes, and update the stack. For example:

```text
https://crm.example.com,https://portal.example.org:8443
```

- An origin is `https://`, a lowercase host name or IP address, and an optional port. It has no path
  and no trailing slash: the browser compares the embedding page's origin, never its path.
- Separate origins with commas and no spaces. The whole value may be up to 560 characters, which keeps
  the policy within CloudFront's limit on the length of the header.
- A host may start with `*.` to match every subdomain of the rest of the host:
  `https://*.intranet.example.com` matches `https://app.intranet.example.com` but not
  `https://intranet.example.com` itself, so list that separately if you need it. At least two labels
  must follow the `*.`. Prefer exact hosts: a wildcard also admits every other site served under
  that domain, including any the deployment's operator does not control. `http://` origins and
  other schemes are not accepted.
- Every page of the web UI is sent with the same policy, so the setting applies to `#/embed` and to
  the rest of the application alike.

With the parameter set, the distribution sends `frame-ancestors 'self'` followed by the listed origins,
and no longer sends `X-Frame-Options`, which cannot name a list of origins (a browser that understands
`frame-ancestors` ignores `X-Frame-Options` when both are present). Empty, the default, keeps the
headers described above. The new headers apply once the stack update finishes; a page a browser has
already loaded keeps the headers it was loaded with until it is reloaded.

The same list decides which origins the embeddable components exchange `postMessage` messages with:
LMA's own origin and the origins in `AllowedEmbedOrigins`, nothing else (see
[What the embedding page must do](#what-the-embedding-page-must-do)). The web UI is built with the list,
so a stack update that changes the parameter builds and publishes the web UI again; an embed already
open in a browser keeps the list it was loaded with until it is reloaded.

To try the hosted [demo pages](#interactive-demo-page) against your stack, add the docs site's origin,
`https://aws-samples.github.io`, to `AllowedEmbedOrigins`.

### What the embedding page must do

1. **Delegate the capture features.** A cross-origin iframe can use the microphone, the camera or
   screen capture only if the embedding page delegates them. Add an `allow` attribute naming the
   features the component needs. The stream-audio component needs the microphone and display capture;
   `camera` can be listed too:

   ```html
   <iframe
     src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=stream-audio&allowedOrigins=https://crm.example.com"
     allow="microphone; display-capture; camera"
   ></iframe>
   ```

   `allow="microphone"` delegates the feature to the iframe's `src` origin, which is what you want. If
   your own page sends a `Permissions-Policy` header, it must also allow these features for LMA's
   origin, for example `microphone=(self "https://YOUR_LMA_CLOUDFRONT_URL")`; a page whose policy says
   `microphone=(self)` or `microphone=()` cannot delegate the microphone to any iframe. LMA's own
   `Permissions-Policy` stays `camera=(self), microphone=(self), display-capture=(self)` whatever
   `AllowedEmbedOrigins` says: inside your iframe, `self` is still LMA's origin, and the allowlist in
   that header governs LMA's page and the frames LMA itself embeds, not the pages that embed LMA.

2. **Pass `allowedOrigins`.** The embed exchanges `postMessage` messages only with LMA's own origin
   and the origins in `AllowedEmbedOrigins`; the `allowedOrigins` query parameter chooses among those.
   The embed addresses every event it sends (`LMA_AUTH_READY`, `LMA_EMBED_LOADED`,
   `LMA_MEETING_STARTED` and the rest) to the first origin in `allowedOrigins` that the deployment
   lists, and accepts messages (`LMA_AUTH` tokens, `LMA_START_MEETING`, `LMA_CREATE_VP` and the rest)
   only from the origins in `allowedOrigins` that it lists. An origin in `allowedOrigins` that
   `AllowedEmbedOrigins` does not list is ignored. When the parameter is absent, or lists no origin the
   deployment lists, both are LMA's own origin. So a page on another origin that sends the embed
   messages, uses `authMode=token`, or listens for its events must be listed in `AllowedEmbedOrigins`
   and pass its own origin in `allowedOrigins`. Use the exact origin of the embedding page, for example
   `allowedOrigins=https://crm.example.com` (URL-encode it if you build the URL by hand).
   `allowedOrigins` is compared exactly and takes no wildcards; a page whose origin a `*.` entry of
   `AllowedEmbedOrigins` covers passes its own exact origin.

3. **Address messages to LMA's origin and check `event.origin`**, as in
   [Security Best Practices](#security-best-practices).

4. **Do not require cross-origin isolation for the page.** If your page sends
   `Cross-Origin-Embedder-Policy: require-corp`, the browser refuses an iframe whose document does not
   allow being embedded across origins, and LMA sends `Cross-Origin-Resource-Policy: same-origin`.

### Signing in inside an iframe

The embed's default sign-in (`authMode=cognito`) is the same form the web UI shows. It calls Amazon
Cognito directly from the page, with no redirect and no cookies, and keeps the session in the browser's
local storage for LMA's origin. Current browsers partition the storage of a cross-origin iframe by the
top-level site: Chrome, Edge, Firefox and Safari all do, and Safari also limits it further with
Intelligent Tracking Prevention. That has these consequences:

- A user who has signed in to LMA directly, at its CloudFront URL, is not signed in inside your
  iframe, and signs in once more there. The session in the iframe is then kept for your site and
  shared by the LMA iframes on your site's pages, until it expires or the user signs out in an iframe.
- Signing out of LMA directly does not sign the user out inside your iframe, and the other way round.
- A browser set to block third-party storage entirely, or a Safari session in which tracking prevention
  has removed the iframe's stored data, asks the user to sign in again.

Federated sign-in through a hosted sign-in page (see
[Option 2](#option-2-cognito-identity-federation)) sends the browser to the identity provider's pages,
and most identity providers do not allow their sign-in pages to be shown inside an iframe. For an
embedded component, let the user complete federated sign-in in a top-level window. Token passing
(`authMode=token`, [Option 3](#option-3-token-passing-via-postmessage)) does not replace the sign-in
inside the iframe: the embed still runs as the user signed in to it.

These notes describe how browsers treat storage in cross-origin iframes in general. Test sign-in in the
browsers your users have, with your origin listed in `AllowedEmbedOrigins`.

## Interactive Demo Page

A ready-to-use demo page is included that showcases the embeddable components inside a mock "Acme CRM" parent application — useful for quickly validating your deployment or for producing screenshots.

**▶ [Open the live demo](https://aws-samples.github.io/amazon-transcribe-live-meeting-assistant/embeddable-components-demo.html)** (hosted on the LMA docs site — renders directly in the browser)

Source: [`docs/embeddable-components-demo.html`](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/docs/embeddable-components-demo.html)

Enter your LMA CloudFront URL and an existing `callId`, and click **Apply**. The page demonstrates:

- A **stream-audio** widget pre-populated with meeting fields, with parent-app Start/Stop buttons that drive the iframe via `postMessage`, plus a live event log showing every `LMA_*` event the iframe emits.
- A **multi-panel dashboard** combining `summary`, `chat`, and `transcript` iframes in a CSS Grid layout — all bound to the same meeting.

### Virtual Participant Demo Page

A companion demo page showcases the **Virtual Participant** flow end-to-end: create a VP from the
parent app, watch it join a Zoom / Teams / Chime / WebEx meeting via the noVNC live view, and see
the transcript and summary panels auto-populate via realtime subscriptions — all with zero manual
refreshes.

**▶ [Open the live VP demo](https://aws-samples.github.io/amazon-transcribe-live-meeting-assistant/embeddable-vp-demo.html)**

Source: [`docs/embeddable-vp-demo.html`](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/docs/embeddable-vp-demo.html)

The VP demo is pure HTML (no SDK/auth required in the parent app): it uses a hidden
`component=vp-loader` iframe to create the VP via `postMessage`, and then renders a 2×2 grid of
dependent iframes (`vnc`, `vp-details`, `transcript`, `summary`) that all load as soon as the
backend emits the corresponding events.

## Quick Start

### 1. Basic Embed (Stream Audio)

The simplest way to get started is to embed the Stream Audio component. It streams the tab audio and the microphone; screen video is recorded only from the full [Stream Audio/Video](stream-audio.md#screen-video) page, not from the embedded component:

```html
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=stream-audio"
  width="100%"
  height="400px"
  style="border: none;"
  allow="microphone; display-capture"
></iframe>
```

> **Important**: The `allow="microphone; display-capture"` attribute is required for the Stream Audio component to access the user's microphone and screen audio.

### 1b. Upload Audio (Pre-recorded)

To let users upload an existing audio/video file instead of streaming live:

```html
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=upload-audio"
  width="100%"
  height="550px"
  style="border: none;"
></iframe>
```

> Upload Audio does **not** need the `allow="microphone; display-capture"` attribute — the file is selected from the user's device and uploaded directly to Amazon S3.

### 1c. Combined Stream / Upload Selector

To show both options with a Tiles-style switcher at the top of the form:

```html
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=select-audio"
  width="100%"
  height="600px"
  style="border: none;"
  allow="microphone; display-capture"
></iframe>
```

### 2. Pre-Populated Stream Audio

Pre-fill the meeting form fields so users just click "Start Streaming":

```html
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=stream-audio&meetingTopic=Sales+Call&participants=Customer&owner=agent@company.com"
  width="100%"
  height="400px"
  style="border: none;"
  allow="microphone; display-capture"
></iframe>
```

### 3. View a Meeting Transcript

Show the live transcript and AI chat for an existing meeting:

```html
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=call-details&callId=My+Meeting+-+2025-01-29T14:30:00"
  width="100%"
  height="800px"
  style="border: none;"
></iframe>
```

### 4. Virtual Participant with VNC Live View

Show the VNC live view and transcript for a virtual participant session:

```html
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=vp-details&vpId=abc-123-def&show=vnc,transcript"
  width="100%"
  height="900px"
  style="border: none;"
></iframe>
```

## Available Components

| Component Value | Description | Key Parameters |
|----------------|-------------|----------------|
| `stream-audio` | Stream-only: live meeting form + recording controls (mic / screen audio) | `meetingTopic`, `participants`, `owner`, `autoStart`, `diarizeSystem`, `diarizeMic` |
| `upload-audio` | Upload-only: file-picker form for pre-recorded audio / video + diarization toggle | `meetingTopic`, `participants`, `owner` |
| `select-audio` | Combined page with a top-of-page Stream / Upload mode switcher | `meetingTopic`, `participants`, `owner` |
| `call-details` | Complete call details view (transcript + summary + chat). With all three panels it is the meeting page itself, header and tabs included, with the meeting assistant's panel open beside the tabs; the selected tab is not written to the embedding page's URL | `callId`, `show`, `layout` |
| `transcript` | Live meeting transcript only | `callId` |
| `summary` | Meeting summary only | `callId` |
| `chat` | Meeting Assist Bot chat only | `callId` |
| `vp-details` | Virtual participant details with selectable panels. Any of `transcript`, `summary` or `chat` in `show` renders the full meeting panel once the Virtual Participant has a meeting: the header and the tabs (Overview, Transcript, Screen share, Details), with the recording's player on the Transcript tab after the meeting, and the meeting assistant's panel, open from the start when `show` includes `chat` and otherwise behind the header's **Assistant** button. The selected tab is held in the embed and not written to the embedding page's URL | `vpId`, `show`, `layout` |
| `vnc` | VNC live view of virtual participant only | `vpId` |
| `meeting-loader` | Blank meeting starter page (for programmatic control) | `meetingTopic`, `participants`, `owner`, `autoStart` |
| `vp-loader` | Programmatic Virtual Participant creator (accepts `LMA_CREATE_VP` postMessage) | `meetingName`, `meetingPlatform`, `meetingId`, `meetingPassword`, `autoStart` |

## Query Parameter Reference

### Component Selection

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `component` | string | `stream-audio` | Which component to render (see table above) |
| `show` | string | (auto) | Comma-separated list of panels to display: `transcript`, `summary`, `chat`, `vnc`, `details` |
| `layout` | string | `vertical` | Layout arrangement: `vertical`, `horizontal`, `grid` |

### Meeting Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `callId` | string | — | Meeting/call ID to load for transcript, summary, or chat views |
| `vpId` | string | — | Virtual participant ID for VP-related views |
| `meetingTopic` | string | — | Pre-fill the meeting topic field |
| `participants` | string | — | Pre-fill the participant label |
| `owner` | string | (user email) | Pre-fill the meeting owner field |
| `autoStart` | boolean | `false` | Start automatically when the page loads: `stream-audio` and `meeting-loader` start streaming, and `vp-loader` creates and starts the Virtual Participant. Honoured only when the embed is in a frame whose parent page is on LMA's own origin or on an origin listed in `AllowedEmbedOrigins`; anywhere else, including when the URL is opened in a tab of its own, the other parameters only pre-fill the form and the user presses its start or create button. See [Starting automatically](#starting-automatically) |
| `diarizeSystem` | boolean | `false` | Ask Amazon Transcribe to identify separate speakers in the shared tab audio. Each distinct voice is appended to the participant label as `(spk_0)`, `(spk_1)`, … See [Speaker Identification](stream-audio.md#speaker-identification). |
| `diarizeMic` | boolean | `false` | Same, for the microphone channel |

### Starting automatically

`autoStart=true` takes effect only inside a frame whose parent page's origin is LMA's own or is
listed in `AllowedEmbedOrigins` (it does not depend on `allowedOrigins`). The embed reads the
parent's origin from `location.ancestorOrigins` where the browser provides it (Chromium-based
browsers and Safari), and otherwise from the origin of `document.referrer`. When neither names an
allowed origin, for example because the embedding page sends `Referrer-Policy: no-referrer` and the
browser has no `ancestorOrigins`, or because the URL was opened as a page of its own, the embed does
not start by itself: it shows the form pre-filled from the URL, and the user presses **Start
Streaming** (which then shows the recording disclaimer), **Start Meeting** or **Create & Join**. A
page that cannot be identified this way can still start a meeting or a Virtual Participant by
sending `LMA_START_MEETING` or `LMA_CREATE_VP`, which are accepted from the origins described in
[What the embedding page must do](#what-the-embedding-page-must-do).

### Authentication

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `authMode` | string | `cognito` | Authentication mode: `cognito` (standard login) or `token` (postMessage token passing) |
| `allowedOrigins` | string | (LMA's own origin) | Comma-separated origins of the embedding page, each of which must be listed in the stack parameter `AllowedEmbedOrigins`; origins it does not list are ignored. Events are sent to the first remaining origin; messages from the parent (tokens, meeting and Virtual Participant control) are accepted only from the remaining origins. A page on another origin must be listed in `AllowedEmbedOrigins` and pass its own origin here to send messages or receive events; see [What the embedding page must do](#what-the-embedding-page-must-do) |

## Authentication Options

### Option 1: Standard Cognito Login (Default)

The simplest approach. When the iframe loads, if the user is not already authenticated, they'll see the standard LMA Cognito login form. Once logged in, the session persists across page loads.

```html
<!-- No special auth params needed — uses default Cognito auth -->
<iframe
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=stream-audio"
  width="100%"
  height="400px"
  style="border: none;"
  allow="microphone; display-capture"
></iframe>
```

**Best for**: Internal tools, admin dashboards, cases where users already have LMA accounts.

In an iframe on another origin the user signs in once inside the iframe, even if already signed in to
LMA directly; see [Signing in inside an iframe](#signing-in-inside-an-iframe).

### Option 2: Cognito Identity Federation

If your application uses its own Identity Provider (IdP), you can configure Cognito Identity Federation so your users are automatically authenticated in LMA when they're logged into your app.

**Setup Steps:**

1. In the AWS Console, navigate to your LMA Cognito User Pool
2. Add your IdP as a federated identity provider (SAML, OIDC, or Social)
3. Configure attribute mapping between your IdP and Cognito
4. Update the Cognito App Client to include your IdP
5. Users will be redirected to your IdP for login, then back to LMA

**Best for**: Enterprise SSO, organizations with existing IdP infrastructure.

Most identity providers' sign-in pages cannot be shown inside an iframe, so with an embedded component
users complete this sign-in in a top-level window.

### Option 3: Token Passing via postMessage

With `authMode=token` the embed is shown only after the embedding page has passed, with the `postMessage` Web API, a current sign-in to LMA of the user signed in to the embed. The embed still runs as that signed-in user (see [Signing in inside an iframe](#signing-in-inside-an-iframe)); token passing adds the check that the embedding page holds that user's sign-in.

The embed checks the tokens before it shows anything:

- The access token must be one Amazon Cognito accepts (the embed calls Cognito's `GetUser` with it, which checks its signature, expiry and revocation), issued by this deployment's user pool to the web UI's app client (`CognitoUserPoolClientId`), for the user signed in to the embed.
- The ID token must name the same user, user pool and app client.

Tokens that do not pass are refused with `LMA_AUTH_ERROR`, and the embed shows an authentication error. The page sending them must be on an origin listed in `AllowedEmbedOrigins` and named in `allowedOrigins` (see [What the embedding page must do](#what-the-embedding-page-must-do)).

```html
<iframe
  id="lma-embed"
  src="https://YOUR_LMA_CLOUDFRONT_URL/#/embed?component=stream-audio&authMode=token&allowedOrigins=https://YOUR_APP_ORIGIN"
  width="100%"
  height="400px"
  style="border: none;"
  allow="microphone; display-capture"
></iframe>

<script>
const iframe = document.getElementById('lma-embed');

// Listen for the iframe to signal it's ready
window.addEventListener('message', (event) => {
  if (event.data.type === 'LMA_AUTH_READY') {
    // Send authentication tokens to the iframe
    iframe.contentWindow.postMessage({
      type: 'LMA_AUTH',
      idToken: 'eyJhbGciOiJSUzI1NiIs...', // Cognito ID token
      accessToken: 'eyJhbGciOiJSUzI1NiIs...', // Cognito access token
      refreshToken: 'eyJhbGciOiJSUzI1NiIs...' // Cognito refresh token
    }, 'https://YOUR_LMA_CLOUDFRONT_URL');
  }

  if (event.data.type === 'LMA_AUTH_SUCCESS') {
    console.log('LMA iframe authenticated successfully!');
  }

  if (event.data.type === 'LMA_AUTH_ERROR') {
    console.error('LMA auth failed:', event.data.error);
  }
});
</script>
```

**Obtaining Cognito Tokens from Your Backend:**

The tokens must come from the web UI's app client, the stack output `CognitoUserPoolClientId`, which
allows the Secure Remote Password (SRP) sign-in flow and refresh tokens only; tokens from another app
client are refused. For example, with the [`pycognito`](https://pypi.org/project/pycognito/) package:

```python
from pycognito import Cognito

user = Cognito(
    'YOUR_LMA_USER_POOL_ID',
    'YOUR_LMA_COGNITO_CLIENT_ID',  # the CognitoUserPoolClientId stack output
    username='user@example.com',
    user_pool_region='us-east-1',
)
user.authenticate(password='user-password')  # pragma: allowlist secret

tokens = {
    'idToken': user.id_token,
    'accessToken': user.access_token,
    'refreshToken': user.refresh_token,
}
# Pass these tokens to your frontend, which sends them to the iframe via postMessage
```

The user these tokens are for must be the user signed in inside the iframe.

**Best for**: confirming that the embedding page holds the same user's LMA sign-in before the component
is shown.

## postMessage API Reference

The embed page communicates with the parent application via the `postMessage` Web API. This enables bidirectional control and event notification.

### Messages FROM Parent → Iframe

#### Authentication

```javascript
// Send auth tokens (when authMode=token)
iframe.contentWindow.postMessage({
  type: 'LMA_AUTH',
  idToken: '...',      // Required: Cognito ID token JWT
  accessToken: '...',  // Required: Cognito access token JWT
  refreshToken: '...'  // Optional: Cognito refresh token
}, targetOrigin);

// Refresh tokens
iframe.contentWindow.postMessage({
  type: 'LMA_AUTH_REFRESH',
  idToken: '...',
  accessToken: '...',
  refreshToken: '...'
}, targetOrigin);
```

#### Meeting Control

```javascript
// Start a meeting (for stream-audio and meeting-loader components)
iframe.contentWindow.postMessage({
  type: 'LMA_START_MEETING',
  meetingTopic: 'Optional Topic',    // Override meeting topic
  participants: 'Optional Label',     // Override participant label
  owner: 'optional@email.com'        // Override owner
}, targetOrigin);

// Stop a meeting
iframe.contentWindow.postMessage({
  type: 'LMA_STOP_MEETING'
}, targetOrigin);

// Set meeting parameters (for meeting-loader component)
iframe.contentWindow.postMessage({
  type: 'LMA_SET_MEETING_PARAMS',
  meetingTopic: 'New Topic',
  participants: 'New Participant',
  owner: 'new@email.com'
}, targetOrigin);
```

#### Virtual Participant Control (vp-loader)

```javascript
// Create & join a meeting as a Virtual Participant
iframe.contentWindow.postMessage({
  type: 'LMA_CREATE_VP',
  meetingName: 'Globex Q4 Renewal Sync',  // Required
  meetingPlatform: 'ZOOM',                // Required: ZOOM | TEAMS | CHIME | WEBEX | GOOGLE_MEET
  meetingId: '1234567890',                // Required
  meetingPassword: 'optional'             // Optional
}, targetOrigin);

// End a running VP
iframe.contentWindow.postMessage({
  type: 'LMA_END_VP',
  vpId: 'abc-123-def'
}, targetOrigin);

// Pre-fill VP form params without submitting
iframe.contentWindow.postMessage({
  type: 'LMA_SET_VP_PARAMS',
  meetingName: '...',
  meetingPlatform: '...',
  meetingId: '...',
  meetingPassword: '...'
}, targetOrigin);
```

### Messages FROM Iframe → Parent

#### Authentication Events

```javascript
window.addEventListener('message', (event) => {
  switch (event.data.type) {
    case 'LMA_AUTH_READY':
      // Iframe is ready to receive auth tokens
      break;
    case 'LMA_AUTH_SUCCESS':
      // Authentication was successful
      break;
    case 'LMA_AUTH_ERROR':
      // Authentication failed
      console.error(event.data.error);
      break;
  }
});
```

#### Embed Lifecycle Events

```javascript
window.addEventListener('message', (event) => {
  switch (event.data.type) {
    case 'LMA_EMBED_LOADED':
      // Embed page has loaded
      // event.data.component - which component loaded
      // event.data.params - all parsed query params
      break;
    case 'LMA_MEETING_LOADER_READY':
      // Meeting loader is ready for commands
      // event.data.state - current state (idle, waiting, etc.)
      break;
  }
});
```

#### Meeting Events

```javascript
window.addEventListener('message', (event) => {
  switch (event.data.type) {
    case 'LMA_MEETING_STARTED':
      // Meeting recording has started
      console.log('Meeting ID:', event.data.callId);
      break;
    case 'LMA_MEETING_STOPPED':
      // Meeting recording has stopped
      console.log('Meeting ID:', event.data.callId);
      if (event.data.reason === 'CONNECTION_LOST') {
        // The connection to LMA stayed down until LMA ended the meeting
      }
      break;
    case 'LMA_MEETING_ERROR':
      // An error occurred
      console.error(event.data.error);
      break;
    case 'LMA_PARAMS_SET':
      // Meeting parameters were updated successfully
      break;
  }
});
```

The stream-audio and meeting-loader components reconnect to LMA if their
connection drops and continue the same meeting. `LMA_MEETING_STOPPED` carries
`reason: 'CONNECTION_LOST'` when the connection could not be restored within
about a minute, so LMA ended the meeting and the component stopped streaming; it
has no `reason` when the meeting was stopped by the user or by
`LMA_STOP_MEETING`. See [Reconnection](websocket-streaming-api.md#reconnection).

#### Call Details Events

```javascript
window.addEventListener('message', (event) => {
  switch (event.data.type) {
    case 'LMA_CALL_LOADED':
      // Call details loaded successfully
      // event.data.callId - the meeting ID
      // event.data.status - meeting status (IN_PROGRESS, DONE, etc.)
      break;
  }
});
```

#### Virtual Participant Events

```javascript
window.addEventListener('message', (event) => {
  switch (event.data.type) {
    case 'LMA_VP_LOADED':
      // VP details loaded
      // event.data.vpId - VP ID
      // event.data.status - VP status
      // event.data.callId - associated call ID (if available)
      break;
    case 'LMA_VP_STATUS_CHANGED':
      // VP status changed (real-time update).
      // Emitted by vp-details/vnc and vp-loader components.
      // event.data.vpId - VP ID
      // event.data.status - new status
      // event.data.callId - associated call ID (becomes available once the
      //                     VP joins and the backend creates the call)
      break;
    case 'LMA_VP_LOADER_READY':
      // vp-loader iframe has mounted and is ready to receive LMA_CREATE_VP
      break;
    case 'LMA_VP_CREATED':
      // vp-loader has created the VP record and started the Step Function.
      // event.data.vpId - VP ID
      // event.data.status - initial status (usually INITIALIZING)
      // event.data.meetingName / meetingPlatform / meetingId
      // event.data.callId - associated call ID if available (usually null here)
      break;
    case 'LMA_VP_ERROR':
      // vp-loader failed to create or end the VP.
      // event.data.error - human-readable error message
      break;
    case 'LMA_VP_PARAMS_SET':
      // vp-loader accepted an LMA_SET_VP_PARAMS update
      break;
  }
});
```

## Example Integrations

### Example 1: Meeting Recording Widget

A compact widget that lets users start a meeting recording with one click:

```html
<!DOCTYPE html>
<html>
<head>
  <title>Meeting Recorder</title>
  <style>
    .recorder-widget {
      width: 600px;
      height: 350px;
      border: 1px solid #ddd;
      border-radius: 8px;
      overflow: hidden;
    }
  </style>
</head>
<body>
  <div class="recorder-widget">
    <iframe
      id="recorder"
      src="https://YOUR_LMA_URL/#/embed?component=stream-audio&meetingTopic=Quick+Recording&autoStart=false&allowedOrigins=https://YOUR_APP_ORIGIN"
      width="100%"
      height="100%"
      style="border: none;"
      allow="microphone; display-capture"
    ></iframe>
  </div>

  <script>
    window.addEventListener('message', (event) => {
      if (event.data.type === 'LMA_MEETING_STARTED') {
        document.title = '🔴 Recording...';
        console.log('Recording started:', event.data.callId);
      }
      if (event.data.type === 'LMA_MEETING_STOPPED') {
        document.title = 'Meeting Recorder';
        console.log('Recording stopped:', event.data.callId);
        // You could now fetch the transcript via LMA's API
      }
    });
  </script>
</body>
</html>
```

### Example 2: Live Transcript Dashboard

Show a live transcript alongside your own meeting UI:

```html
<div style="display: flex; gap: 16px; height: 100vh;">
  <!-- Your meeting UI on the left -->
  <div style="flex: 1;">
    <h2>Your Meeting Interface</h2>
    <!-- Your custom meeting controls here -->
  </div>

  <!-- LMA transcript on the right -->
  <div style="flex: 1;">
    <iframe
      src="https://YOUR_LMA_URL/#/embed?component=transcript&callId=YOUR_MEETING_ID"
      width="100%"
      height="100%"
      style="border: none;"
    ></iframe>
  </div>
</div>
```

### Example 3: Virtual Participant Monitor

Monitor a virtual participant with VNC live view and transcript side by side:

```html
<iframe
  src="https://YOUR_LMA_URL/#/embed?component=vp-details&vpId=YOUR_VP_ID&show=vnc,transcript,chat&layout=horizontal"
  width="100%"
  height="800px"
  style="border: none;"
></iframe>
```

### Example 4: Programmatic Meeting Control

Start and stop meetings entirely from your parent application:

```html
<iframe
  id="meeting"
  src="https://YOUR_LMA_URL/#/embed?component=meeting-loader&authMode=cognito&allowedOrigins=https://YOUR_APP_ORIGIN"
  width="100%"
  height="300px"
  style="border: none;"
  allow="microphone; display-capture"
></iframe>

<button onclick="startMeeting()">Start Meeting</button>
<button onclick="stopMeeting()">Stop Meeting</button>

<script>
const iframe = document.getElementById('meeting');

function startMeeting() {
  iframe.contentWindow.postMessage({
    type: 'LMA_START_MEETING',
    meetingTopic: 'Automated Meeting',
    participants: 'Team',
    owner: 'admin@company.com'
  }, 'https://YOUR_LMA_URL');
}

function stopMeeting() {
  iframe.contentWindow.postMessage({
    type: 'LMA_STOP_MEETING'
  }, 'https://YOUR_LMA_URL');
}

window.addEventListener('message', (event) => {
  if (event.data.type === 'LMA_MEETING_STARTED') {
    console.log('Meeting started! ID:', event.data.callId);
    // Now you could open a transcript view for this meeting
  }
});
</script>
```

### Example 5: Multi-Panel Meeting View

Show summary, transcript, and chat in a custom grid layout:

```html
<div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; height: 100vh;">
  <!-- Summary in top-left -->
  <iframe
    src="https://YOUR_LMA_URL/#/embed?component=summary&callId=YOUR_MEETING_ID"
    style="border: none; width: 100%; height: 100%;"
  ></iframe>

  <!-- Chat in top-right -->
  <iframe
    src="https://YOUR_LMA_URL/#/embed?component=chat&callId=YOUR_MEETING_ID"
    style="border: none; width: 100%; height: 100%;"
  ></iframe>

  <!-- Transcript spanning full width at bottom -->
  <iframe
    src="https://YOUR_LMA_URL/#/embed?component=transcript&callId=YOUR_MEETING_ID"
    style="border: none; width: 100%; height: 100%; grid-column: 1 / -1;"
  ></iframe>
</div>
```

## Layout Options

When using composite components (`call-details`, `vp-details`), you can control how panels are arranged:

### Vertical Layout (Default)
```
?layout=vertical
```
Panels stack top-to-bottom. Best for narrow containers or single-column layouts.

### Horizontal Layout
```
?layout=horizontal
```
Panels sit side-by-side. Best for wide containers. Falls back to vertical on narrow screens (< 768px).

### Grid Layout
```
?layout=grid
```
Panels arrange in an auto-fit grid (minimum 400px per column). Best for dashboards with multiple panels.

## Controlling Panel Visibility

Use the `show` parameter to control which panels appear:

```
# Show only transcript and chat
?show=transcript,chat

# Show VNC and transcript
?show=vnc,transcript

# Show everything
?show=vnc,transcript,summary,chat,details
```

**Available panels by component:**

| Component | Available Panels |
|-----------|-----------------|
| `call-details` | `transcript`, `summary`, `chat` |
| `vp-details` | `vnc`, `transcript`, `summary`, `chat`, `details` |

In `vp-details`, `transcript`, `summary` and `chat` are not separate panels: any
of them shows the whole meeting panel (header and tabs), beside or under the
`vnc` and `details` panels.

> **Note**: For single-purpose components (`transcript`, `summary`, `chat`, `vnc`), the `show` parameter is automatically set. You only need `show` when using `call-details` or `vp-details` and want to customize which panels appear.

## Troubleshooting

### Issue: Iframe shows login page instead of component

**Cause**: User is not authenticated in the LMA Cognito User Pool.

**Solutions**:
1. **Standard auth**: The user needs to log in via the Cognito form shown in the iframe
2. **Token auth**: Ensure you're sending valid tokens via postMessage (see [Token Passing](#option-3-token-passing-via-postmessage))
3. **Federation**: Verify your IdP is configured correctly in Cognito

### Issue: Microphone/screen capture not working in iframe

**Cause**: Missing iframe permissions.

**Solution**: Add the `allow` attribute to your iframe:
```html
<iframe
  allow="microphone; display-capture; camera"
  src="..."
></iframe>
```

`allow="microphone"` delegates the feature to the iframe's `src` origin; the explicit form
`allow="microphone https://YOUR_LMA_URL; display-capture https://YOUR_LMA_URL"` is equivalent. If your
page sends its own `Permissions-Policy` header, it must allow these features for LMA's origin as well;
see [What the embedding page must do](#what-the-embedding-page-must-do).

### Issue: postMessage not received by iframe

**Cause**: The parent page's origin is not in the stack parameter `AllowedEmbedOrigins` or not in the
iframe's `allowedOrigins` query parameter, or an origin mismatch or timing issue.

**Solutions**:
1. List your page's origin in `AllowedEmbedOrigins` and update the stack, and add its exact origin to
   the iframe URL, for example `&allowedOrigins=https://YOUR_APP_ORIGIN`. The embed accepts messages
   only from the origins in `allowedOrigins` that `AllowedEmbedOrigins` lists (LMA's own origin when
   there are none) and sends its events to the first of them; see
   [What the embedding page must do](#what-the-embedding-page-must-do).
2. Wait for the `LMA_AUTH_READY` or `LMA_EMBED_LOADED` message before sending
3. Verify the target origin matches the iframe's origin:
   ```javascript
   iframe.contentWindow.postMessage(data, 'https://YOUR_LMA_CLOUDFRONT_URL');
   ```
4. Check browser console for cross-origin errors

### Issue: "Meeting not found" when using callId

**Cause**: The callId doesn't match any meeting in LMA.

**Solutions**:
1. Verify the callId is correct — copy it from the LMA meetings list
2. Meeting IDs in LMA include the topic and timestamp (e.g., `Sales Call - 2025-01-29T14:30:00.000Z`)
3. URL-encode special characters in the callId:
   ```
   ?callId=Sales%20Call%20-%202025-01-29T14%3A30%3A00.000Z
   ```

### Issue: Transcript / summary / chat iframe shows nothing when the meeting is started at the same time

**Cause**: Prior to v0.2.24, if you loaded a `component=transcript` (or `summary` /
`chat` / `call-details`) iframe with a `callId` for a meeting that hadn't been
created yet — for example, the parent app started a `stream-audio` iframe and a
`transcript` iframe for the same `callId` at the same time — the transcript
iframe would show a "Meeting not found" error and you had to refresh the page
once the meeting actually started.

**Resolution**: This is now handled automatically. The transcript / summary /
chat / call-details / vp-details embed components now subscribe to the
`onCreateCall` and `onUpdateCall` realtime subscriptions. If the meeting does
not yet exist when the iframe loads, the component shows a
"Waiting for meeting to start..." spinner and auto-loads the meeting as soon as
it appears — no page refresh needed.

On successful auto-load, the iframe emits a standard `LMA_CALL_LOADED`
postMessage event to the parent, just as if it had loaded normally.

### Issue: Components appear but data doesn't load

**Cause**: Settings not loaded from SSM Parameter Store.

**Solutions**:
1. Ensure the LMA stack is fully deployed and the settings parameter exists
2. Check that the authenticated user has permission to read SSM parameters
3. Verify the `REACT_APP_SETTINGS_PARAMETER` environment variable is set correctly

### Issue: VNC viewer shows "Connection lost"

**Cause**: Virtual participant has ended or VNC endpoint is no longer available.

**Solutions**:
1. Check the VP status — VNC is only available during active sessions
2. Verify the VP's `vncReady` field is `true`
3. Ensure the VNC WebSocket endpoint is accessible from the user's browser

### Issue: VNC viewer says its address is not one this deployment serves

**Cause**: The live view address on the Virtual Participant's record is not one the web UI connects to:
`/vnc/<vpId>` for that Virtual Participant (EC2 and Fargate launch types), or a MicroVM endpoint in the
stack's own Region (`MICROVM`). See
[Where the viewer connects](virtual-participant.md#how-a-viewer-is-authorized).

The Virtual Participant publishes an address in one of these forms when it starts, so the usual
causes are an address that something other than this Virtual Participant wrote on the record (a
script or tool calling `updateVirtualParticipant` with a backend role's IAM credentials, or a write
made before the stack was updated), or a live view opened from the web UI of another deployment.

**Solutions**:
1. Open the live view from the web UI of the deployment that runs the Virtual Participant.
2. Start a new Virtual Participant; it publishes its own address when it starts.
3. If a script or tool of yours writes `vncEndpoint`, `vncPort` or `vncReady`, stop it doing so:
   only the Virtual Participant should write them.

### Issue: Cross-origin errors in browser console

**Cause**: The page's origin is not allowed to frame LMA, or your own Content Security Policy does not
allow the LMA origin in a frame.

**Solutions**:
1. A console message that the frame was refused because an ancestor violates the `frame-ancestors`
   directive means your page's origin is not in the stack parameter `AllowedEmbedOrigins`. Add it
   exactly (scheme, host and port, no path) and update the stack; see
   [Allowing your application to frame LMA](#allowing-your-application-to-frame-lma). Every page that
   contains the iframe, directly or through another frame, must be on a listed origin.
2. If using a Content Security Policy, add the LMA domain to `frame-src`:
   ```html
   <meta http-equiv="Content-Security-Policy"
     content="frame-src https://YOUR_LMA_CLOUDFRONT_URL;">
   ```

## Security Best Practices

1. **Always specify target origin** in postMessage calls — avoid using `'*'` in production:
   ```javascript
   iframe.contentWindow.postMessage(data, 'https://YOUR_LMA_CLOUDFRONT_URL');
   ```

2. **Validate message origins** in your parent app:
   ```javascript
   window.addEventListener('message', (event) => {
     if (event.origin !== 'https://YOUR_LMA_CLOUDFRONT_URL') return;
     // Process message...
   });
   ```

3. **Never expose tokens in URLs** — use postMessage for token passing instead of query parameters

4. **Use HTTPS** for both your application and the LMA iframe

5. **Limit iframe permissions** — only grant the permissions each component needs:
   - Stream Audio: `allow="microphone; display-capture"`
   - Transcript/Summary/Chat: no special permissions needed
   - VNC: no special permissions needed

6. **Token refresh** — if using token auth mode, implement token refresh:
   ```javascript
   setInterval(() => {
     iframe.contentWindow.postMessage({
       type: 'LMA_AUTH_REFRESH',
       idToken: freshIdToken,
       accessToken: freshAccessToken,
       refreshToken: freshRefreshToken
     }, targetOrigin);
   }, 45 * 60 * 1000); // Refresh every 45 minutes
   ```

## URL Builder Quick Reference

Base URL: `https://YOUR_LMA_CLOUDFRONT_URL/#/embed`

**Stream Audio (pre-populated):**
```
/#/embed?component=stream-audio&meetingTopic=My+Meeting&participants=Team&owner=me@co.com
```

**Auto-start Stream Audio** (starts by itself only in a frame on an allowed origin; see [Starting automatically](#starting-automatically)):
```
/#/embed?component=stream-audio&meetingTopic=Auto+Meeting&autoStart=true
```

**Upload Audio (pre-populated):**
```
/#/embed?component=upload-audio&meetingTopic=Client+Review&participants=Customer&owner=analyst@co.com
```

**Combined Stream / Upload selector:**
```
/#/embed?component=select-audio
```

**Full Call Details:**
```
/#/embed?component=call-details&callId=MEETING_ID
```

**Transcript Only:**
```
/#/embed?component=transcript&callId=MEETING_ID
```

**Summary Only:**
```
/#/embed?component=summary&callId=MEETING_ID
```

**Chat Only:**
```
/#/embed?component=chat&callId=MEETING_ID
```

**VP with VNC + Transcript (horizontal):**
```
/#/embed?component=vp-details&vpId=VP_ID&show=vnc,transcript&layout=horizontal
```

**VP with All Panels (grid):**
```
/#/embed?component=vp-details&vpId=VP_ID&show=vnc,transcript,summary,chat,details&layout=grid
```

**Meeting Loader (waiting for postMessage):**
```
/#/embed?component=meeting-loader
```

**Meeting Loader (with token auth):**
```
/#/embed?component=meeting-loader&authMode=token&allowedOrigins=https://YOUR_APP_ORIGIN
```

**VP Loader (waiting for postMessage):**
```
/#/embed?component=vp-loader
```

**VP Loader (pre-populated, starts on form submit):**
```
/#/embed?component=vp-loader&meetingName=Globex+Q4+Renewal&meetingPlatform=ZOOM&meetingId=1234567890
```

**VP Loader (auto-start from URL, in a frame on an allowed origin; elsewhere the form is pre-filled):**
```
/#/embed?component=vp-loader&meetingName=Globex+Q4+Renewal&meetingPlatform=ZOOM&meetingId=1234567890&autoStart=true
```

## Additional Resources

- [LMA GitHub Repository](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant)
- [LMA Main README](../README.md)
- [LMA Stream Audio Documentation](../lma-ai-stack/WebUIStreamingClient.md)
- [LMA Virtual Participant Documentation](../lma-virtual-participant-stack/README.md)
- [MDN: Window.postMessage()](https://developer.mozilla.org/en-US/docs/Web/API/Window/postMessage)
- [MDN: iframe allow attribute](https://developer.mozilla.org/en-US/docs/Web/HTML/Element/iframe#allow)

## Support

For issues or questions:
1. Check the [Troubleshooting](#troubleshooting) section above
2. Review browser console logs for error messages
3. Open an issue on the [LMA GitHub repository](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/issues)
