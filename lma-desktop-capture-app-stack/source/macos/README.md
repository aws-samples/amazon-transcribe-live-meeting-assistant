# LMA Capture Client (macOS)

Streams **microphone + system audio** — and, optionally, **screen video** — from
a Mac directly to the LMA WebSocket transcriber, so a user can transcribe a
meeting they joined from a **native desktop app** (Zoom / Teams / Meet / Slack
huddle / phone bridge) — no Chrome tab sharing, no Virtual Participant bot.

> **The app is namespaced per LMA stack.** The `.app` name, bundle id, settings,
> and macOS privacy grants all include the stack this package was downloaded
> from (from `stackName` in `lma-config.json`), so the clients for several LMA
> deployments can be installed side by side. Commands below use
> `LMACaptureClient-<slug>.app`; run `ls build` after building to see the exact
> name (a copy built with no `lma-config.json` is plain `LMACaptureClient.app`).

> ✅ **Status: builds, runs, and streams on macOS.** First brought up on macOS
> 26 / Swift 6.3 (2026-07). The SCK/AVFoundation code compiled unchanged; the
> one real bug was **auth** (see below). Audio pipeline verified end-to-end at
> the byte level (per-channel WAV tee + RMS): ch0=system, ch1=mic, correctly
> separated, aligned, and not swapped. Still **pending: a live meeting** through
> a native Zoom/Teams client to confirm transcript segments in the LMA UI.
>
> **AUTH — not a header.** The original spike sent the Cognito token in an
> `Authorization: Bearer` header. That yields **401** here: the transcriber sits
> behind a CloudFront distribution whose origin request policy forwards only a
> fixed list of headers, which does not include `Authorization`. The client
> offers the tokens as **WebSocket subprotocols** instead
> (`lma-transcriber`, `lma-transcriber.access-token.<token>`,
> `lma-transcriber.id-token.<token>`), and uses the query string
> (`?authorization=Bearer%20...&id_token=...`) only when the transcriber's
> capabilities document (`/api/v1/capabilities`) answers 401, as a transcriber
> from before subprotocols does. A connection that fails is not retried with
> the tokens in the URL. The Node CLI at `utilities/websocket-client` uses headers only
> because it hits the origin directly, bypassing CloudFront. See
> `TranscriberAuth.swift`.

---

## Why this is the right approach

The browser "Stream Audio" tab gets incoming meeting audio from
`getDisplayMedia({video:true, audio:true})` — Chrome/Edge-only, and it can only
hear audio playing **inside a browser tab**. It cannot hear a native Zoom/Teams
client. macOS **system-audio loopback** (ScreenCaptureKit) captures whatever is
playing on the machine regardless of the source app — exactly what screen
recorders use. That removes the browser dependency entirely.

The server side needs **no changes**: the transcriber is a plain WebSocket that
takes a JSON `START` frame then raw interleaved 16-bit PCM binary frames. We're
just a third client (alongside the browser and the existing Node reference
client at `utilities/websocket-client/`).

## The wire protocol (what this client implements)

1. `wss://<cloudfront-domain>/api/v1/ws`, Cognito **access and id tokens** as
   WebSocket subprotocols, answered with `lma-transcriber` (the query string
   only for a transcriber that predates them; see the AUTH note above).
2. One JSON text frame: `{callId, agentId, fromNumber, toNumber, samplingRate, callEvent:"START"}`.
3. Raw **16-bit LE PCM, 2-channel interleaved**, ~100 ms binary frames.
   **ch0 = meeting/system audio (→ REMOTE), ch1 = mic (→ LOCAL).**
4. JSON `{..., callEvent:"END"}`, then close.

**Meeting consent:** when the deployment's consent mode is Notify or Opt-in, the
client asks the transcriber for the settings (`CONSENT_SETTINGS`, on a
short-lived socket of its own), shows the consent step, sends what the user
confirmed in a `consent` field of START, and can send `CONSENT_OBJECTION` and
`CONSENT_EVIDENCE` (a JPEG of the selected screen-video source). The server
answers with `CONSENT_STATE`; one with `captureAllowed: false` means it ended the
meeting, and the client stops without END and does not reconnect. See
`docs/websocket-streaming-api.md` (Meeting Consent Frames) and
`docs/meeting-consent.md`.

In CLI mode, pass `--consent-method verbal|chat|invite_terms` (and optionally
`--consent-note`) to confirm the printed notice; an Opt-in meeting exits 2
without it, and one the transcriber stops for consent exits 3.

Source layout:
- `Config.swift`         — CLI/env config parsing.
- `TranscriberSocket.swift` — WebSocket + START/PCM/END framing (URLSession, no deps).
- `AudioCapture.swift`   — ScreenCaptureKit (system audio) + AVAudioEngine (mic).
- `StereoMixer.swift`    — align two mono streams → interleaved int16 chunks.
- `Consent.swift`, `ConsentSelfTest.swift` — meeting consent step (frames, notice, START payload) and its `--selftest` cases.
- `MeetingReopen.swift`, `MeetingReopenSelfTest.swift` — **Continue an existing meeting…**: the meeting ID or page link, the `reopenMeeting` request to LMA's REST API (`apiEndpoint` in `lma-config.json`, or the AppSync endpoint `graphqlEndpoint` from an older stack) and its answer, and their `--selftest` cases.
- `ConsentSettingsFetcher.swift` — reads the consent settings on a short-lived socket before Start.
- `ConsentView.swift`    — the consent block on the menu-bar panel.
- `main.swift`           — wire-up + Ctrl-C shutdown.

## Build & run (on a Mac)

Requires macOS 13+ and Xcode command-line tools (`xcode-select --install`).

> **Downloaded this from the LMA web UI?** Run **`bash install-macos.sh`** — it
> clears the macOS download quarantine, checks prerequisites, builds, and bundles
> the app in one step.
>
> ⚠️ **Use `bash install-macos.sh`, not `./install-macos.sh`.** On recent macOS,
> running a freshly downloaded script *directly* (`./…`) makes the kernel
> `execve()` a quarantined file, which Gatekeeper blocks — it kills the process
> and shows *"Apple could not verify … is free of malware"* **before line 1
> runs**, so the script's own quarantine-clearing never happens. Invoking it as
> `bash install-macos.sh` reads the script as data (no `execve` on a quarantined
> file), so it runs and then clears the flag from the rest of the folder.
> Equivalently, clear it yourself first with `xattr -dr com.apple.quarantine .`
> then `./install-macos.sh`. (Building locally means nothing is downloaded
> pre-built, so once quarantine is cleared the locally signed binary just runs.)

### Recommended: run as a `.app` bundle launched with `open` (own TCC identity)

`make-app.sh` wraps the release binary in a minimal `.app` with an `Info.plist`
(mic usage string) so privacy permissions can be attributed to **"LMA Audio
Client"**.

It signs the bundle with a **persistent self-signed identity** ("LMA Audio
Client Local Signing", created in your login keychain on first build — you may
be prompted once for your login password to trust it). This matters: an ad-hoc
signature (`codesign -s -`) pins the app's identity to a per-build hash, so
**every rebuild invalidated the Screen Recording permission** — System Settings
still showed it enabled, but macOS re-prompted on every capture. With the
certificate-backed signature the TCC grant is anchored to the cert and
survives rebuilds. Set `LMA_ADHOC_SIGN=1` to force the old ad-hoc behavior
(e.g. throwaway CI builds).

> **Critical:** launch it with **`open`** (or double-click in Finder), **not** by
> running `.../Contents/MacOS/LMACaptureClient` directly. Only `open` goes through
> macOS **LaunchServices**, which gives the app its own TCC (privacy) identity.
> Exec'ing the inner binary from a shell makes the process a **child of
> Terminal**, so macOS attributes Microphone / Screen Recording to *Terminal* —
> and system-audio capture silently won't work. (This is why `swift run` and the
> inner-binary path only ever grant Terminal the permissions.)

```bash
cd lma-desktop-capture-app-stack/source/macos
./make-app.sh                       # swift build -c release + assemble build/LMACaptureClient*.app
open build/LMACaptureClient*.app       # launches the menu-bar app with its own identity
```

Then use the **"LMA" menu-bar item** (top-right) to sign in and Start — see
[Menu-bar (tray) app](#menu-bar-tray-app) below.

#### Headless / CLI mode (dev + debugging only)

Running the inner binary directly (or `swift run`) with `--flag`s runs the
**headless CLI**. This is useful for scripted testing and the `--debug-wav` tee,
but macOS attributes Mic/Screen-Recording to **Terminal** in this mode, so grant
Terminal those permissions if you use it for real capture.

```bash
export LMA_WS_ENDPOINT="wss://<your-cloudfront-domain>/api/v1/ws"
export LMA_ACCESS_TOKEN="<cognito-access-token>"
export LMA_ID_TOKEN="<cognito-id-token>"
export LMA_CALL_ID="Native Mac test $(date +%H:%M)"
export LMA_DEBUG_WAV="/tmp/lma-debug.wav"   # optional: tee streamed PCM for offline verify

./build/LMACaptureClient*.app/Contents/MacOS/LMACaptureClient --cli   # headless (grants Terminal identity)
```

### Menu-bar + Dock app

Launched with **no CLI flags**, the app runs as a **regular GUI app** with both
a menu-bar item and a Dock icon. (The Dock presence exists because notched
MacBooks silently hide menu-bar icons when the bar is crowded — worst of all at
the moment recording starts, when the system's orange mic indicator appears and
can push the LMA icon out of view. The Dock icon shows a red dot + **REC**
badge while recording, its right-click menu has Start/Pause/Stop, and clicking
it opens the control panel as a window; the installer pins it to the Dock.)
Any `--flag` runs the headless CLI instead, so the two modes coexist in one
binary.

```bash
open build/LMACaptureClient*.app          # or double-click it in Finder
```

An **"LMA"** item appears in the menu bar (top-right). **Left-click** it for the
popover: sign in, start/stop/pause, mute mic, mute system audio, live level
meters, and **Open in LMA**. While recording, the icon and label turn **red
(`●REC`)**. **Right-click** the item for **Quit** (kept out of the popover so it
can't be confused with *Stop*).

Options in the popover:
- **Remember my email** — prefills your login next launch (email only; never the
  password).
- **Start automatically at login** — registers the app as a macOS login item
  (`SMAppService`). For this to work the app must live in a stable location, so
  **move it to `/Applications` first**:
  ```bash
  cp -R build/LMACaptureClient*.app /Applications/
  open /Applications/LMACaptureClient*.app
  ```
  Toggle it off in the popover, or in **System Settings ▸ General ▸ Login Items**.

**Run it in the background.** It uses no audio/CPU when idle, so the intended
usage is: sign in once, enable *Start at login*, and leave it in the menu bar —
click **Start** when a meeting begins. **To relaunch after quitting**, press
**⌘-Space** (Spotlight) and type the bundle's filename —
`LMACaptureClient-<stack-slug>` (or just `LMACaptureClient` for a dev build) —
or run `open /Applications/LMACaptureClient-<stack-slug>.app`. Spotlight and
`open -a` match the FILENAME, not the "LMA Capture Client (<Stack>)" display
name you see in the Dock.

### Live controls & diagnostics
- **Per-channel VU meters** print ~1×/sec: `ch0 meeting [##--] rms .. | ch1 mic
  [###-] rms ..` — confirms both channels are live and not swapped. A
  `⚠️ no audio drained` line means one source is dead.
- **Mic mute:** `kill -USR1 <pid>` toggles mute (or press `m`+Enter on a TTY).
  Muting streams true digital silence on ch1 while keeping channels aligned.
- **Reconnect:** on any WS drop the client reopens with capped backoff and sends
  a **fresh START** (the server has no session resume).
- **Device changes:** switching the default input/output mid-meeting rebuilds
  the mic tap automatically.
- **`--debug-wav` / `LMA_DEBUG_WAV`:** writes the exact streamed stereo PCM to a
  WAV so you can verify channels offline (`ch0`=Left=system, `ch1`=Right=mic).
- **`--auto-stop-silence <minutes>` / `LMA_AUTO_STOP_SILENCE`:** stops the
  recording (END, then teardown, as Ctrl-C) after that many minutes in which
  neither channel had sound; `0`/`off` (the default) turns it off, and `k`+Enter
  keeps recording after the warning. With `--gui` (put it last) it replaces the
  Settings choice for that run. See
  [docs/desktop-capture-app.md](../../../docs/desktop-capture-app.md#optional-stop-recording-automatically-after-silence).
- **Token refresh (issue #535):** Cognito access tokens last ~1 h; the server
  401s an expired one. `TokenStore` keeps the token alive for the life of the
  session — a proactive timer renews it ~5 min before `exp` (on a wall-clock
  deadline, so it survives sleep), `connect()` renews on demand when a token is
  already past that window (covers wake-from-sleep and a Start an hour later),
  and a rejected handshake triggers one refresh-and-retry before it counts
  toward the fatal threshold. Only when the refresh token itself is rejected is
  auth fatal: the **menu-bar app stays alive** and re-shows the sign-in form
  (mirroring the Windows client's `OnFatalAuth`); the headless CLI exits
  non-zero. The pure scheduling/classification logic is pinned by `--selftest`.

### Getting a token for the spike

Fastest path: log into the LMA web UI in Chrome, open DevTools → Application →
Session/Local Storage, and copy the Cognito **access token** and **id token**
(keys under `CognitoIdentityServiceProvider.<clientId>.<user>.accessToken` /
`.idToken`). Paste into `--token` / `--id-token`. Access tokens expire in ~1 hour;
to let a pasted-token session renew itself, also copy the **refresh token**
(`.refreshToken`) into `LMA_REFRESH_TOKEN` (preferred — a refresh token is a
long-lived credential, ~30 days, and anything on the command line is visible to
other local users via `ps`; `--refresh-token` exists for parity) — with it the
client refreshes proactively before `exp` and retries once after a 401 (see
"Token refresh" below). The in-app `--username` login captures the refresh token
automatically, so it never needs this flag.

### Permission prompts during the spike (important)

A bare `swift run` executable has **no app bundle / Info.plist**, so macOS
attributes its Microphone and Screen Recording access to the **parent process —
i.e. Terminal.app (or iTerm)** — not to "LMACaptureClient". Practical consequence:
grant **Terminal** both Microphone and Screen Recording in
System Settings › Privacy & Security, relaunch Terminal, then re-run. If SCK
still fails, wrap the binary in a minimal `.app` bundle (with the usage-string
`Info.plist`) so it gets its own TCC identity — that's what the production build
does anyway. This is a spike-only wrinkle, not a design problem.

### Verifying it works

Start a meeting in the **native Zoom/Teams app**, run the client, and watch the
LMA web UI meeting list — a new meeting (your `--call-id`) should appear with
live transcript segments, with your speech on the LOCAL channel and the remote
participants on the REMOTE channel. Also check the transcriber's CloudWatch logs
for the `START` event and Transcribe session.

---

## Production plan

Rough phasing; each builds on the prior.

### Phase 1 — Core capture app (the spike, hardened)
- Fix any first-build SCK/AVFoundation API issues; handle device changes
  (default output/input switching mid-meeting), sample-rate mismatches, and
  under/overflow when one source stalls.
- Robust reconnect: on WS drop, re-open and send a **fresh START** (server does
  not support client session resume). Buffer briefly during reconnect.
- Mic-mute toggle; VU meters so users can confirm both channels are live.

### Phase 2 — Auth (replaces pasted tokens)
- **OAuth Authorization Code + PKCE** against the Cognito Hosted UI: open the
  system browser, catch the redirect on `http://127.0.0.1:<port>` (or a custom
  URL scheme), exchange the code for tokens.
- **Refresh-token handling**: access tokens expire (~1 h); refresh before
  reconnect. ✅ *Done (issue #535):* `TokenStore` refreshes proactively before
  `exp` and reactively on a 401 via Cognito `REFRESH_TOKEN_AUTH`. Still TODO:
  persist the refresh token in the **macOS Keychain** so it survives an app
  restart (today it lives only in memory, so a relaunch needs a fresh sign-in).
- Fetch `WSEndpoint` + Cognito App Client ID / Hosted-UI domain from a small
  bootstrap config (today those live in SSM; expose a tiny unauthenticated
  config endpoint or ship a downloadable `.lmaconfig` file from the LMA site).

### Phase 3 — App shell & UX
- Menu-bar app (tray) with: sign-in, endpoint/config, meeting name, start/stop,
  mute, live status + VU meters, "recording in progress" indicator.
- Recommended stack: **native Swift + SwiftUI** (keeps the SCK/Core Audio path
  first-class and the bundle small). Avoid Electron — it re-imports the exact
  Chromium `getDisplayMedia` limitation we're escaping.
- First-run permission wizard (Microphone + Screen Recording) with deep links
  into System Settings and clear "why we need this" copy.

### Phase 4 — Distribution
- **Developer ID signing + Apple notarization** (see below) — mandatory for a
  downloadable app.
- Auto-update (Sparkle) or "check for updates" against the LMA site.
- Offer both a signed `.dmg`/`.pkg` download **and** buildable source.
- Windows counterpart later: WASAPI loopback (built into the OS — easier than
  macOS), same protocol client; Authenticode signing.

### Cross-platform note
If a shared codebase becomes a priority, a **Rust core** (`cpal` for WASAPI
loopback on Windows; a thin ScreenCaptureKit shim on macOS) with per-OS UI is
the natural consolidation. For a macOS-first launch, native Swift is faster.

---

## macOS code signing & notarization — what you're signing up for

This is the biggest non-code cost of shipping a downloadable Mac app. Summary:
**an unsigned/un-notarized app is effectively undistributable** — Gatekeeper
will block it with "cannot be opened because the developer cannot be verified"
and, for quarantined downloads, users can't even right-click-open it cleanly on
recent macOS. To distribute outside the Mac App Store you need the full chain.

### The chain

1. **Apple Developer Program membership** — $99/year. Gives you the ability to
   create signing certificates and notarize.

2. **Developer ID Application certificate** — this is the identity you sign the
   app with for **outside-the-App-Store** distribution. (The "Apple
   Development" / "Mac App Store" certs are different and won't work for a
   website download.) Created in the Apple Developer portal or via Xcode;
   the private key lives in your login Keychain / CI keychain.

3. **Sign the app bundle** with `codesign`, using the **hardened runtime**
   (`--options runtime`) — notarization *requires* hardened runtime:
   ```bash
   codesign --deep --force --options runtime \
     --entitlements LMACaptureClient.entitlements \
     --sign "Developer ID Application: Your Org (TEAMID)" \
     LMACaptureClient.app
   ```

4. **Entitlements** — the hardened runtime blocks capabilities unless you
   declare them. For this app you need at least:
   - `com.apple.security.device.audio-input` (microphone)
   - Screen Recording is **not** an entitlement — it's a **TCC user consent**
     prompt driven by an `Info.plist` usage string (see below).
   - If you later sandbox for other reasons, more entitlements apply; a plain
     Developer ID app does **not** have to be sandboxed.

5. **Info.plist usage-description strings** — required or the app crashes when
   it hits the API instead of prompting:
   - `NSMicrophoneUsageDescription` — "LMA needs the microphone to transcribe
     your side of the meeting."
   - **Screen Recording**: there is no dedicated plist key; the prompt is
     triggered by ScreenCaptureKit at runtime. You should still explain it in
     onboarding because audio-only capture confusingly requires the *Screen
     Recording* permission on macOS.

6. **Notarization** — upload the signed app to Apple's notary service; Apple
   scans it for malware and returns a ticket, usually within minutes:
   ```bash
   # Zip or wrap in a signed .dmg/.pkg first, then:
   xcrun notarytool submit LMACaptureClient.zip \
     --apple-id you@org.com --team-id TEAMID --password <app-specific-pw> \
     --wait
   ```
   Use an **app-specific password** (or an API key) — not your Apple ID password.

7. **Staple the ticket** so the app validates offline (users may run it with no
   network on first launch):
   ```bash
   xcrun stapler staple LMACaptureClient.app     # or the .dmg / .pkg
   ```

8. **Package for download** — ship a `.dmg` or `.pkg`. Sign **and** notarize the
   container too (staple the outer artifact), not just the inner `.app`.

### Ad-hoc signing vs notarization — and "can users sign it themselves?"

There's a local/self-signing command — **ad-hoc signing** — but it solves a
*different* problem than notarization, so it does **not** let you skip the chain
above for a polished download.

```bash
codesign -s - /path/to/LMACaptureClient    # "-s -" = ad-hoc: no cert, no Apple account
```

Two separate problems, and ad-hoc only fixes the first:

| | Ad-hoc `codesign -s -` | Developer ID + notarization |
|---|:---:|:---:|
| Makes an **arm64** binary executable at all | ✅ | ✅ |
| Passes **Gatekeeper** on a downloaded file | ❌ | ✅ |
| Suppresses "developer cannot be verified" | ❌ | ✅ |

Key facts:
- On **Apple Silicon, a signature is mandatory** — arm64 code won't run unsigned.
  `swift build` applies an ad-hoc signature automatically, which is why a
  locally-built binary "just runs".
- What actually blocks a *downloaded* file is the **`com.apple.quarantine`**
  extended attribute Gatekeeper adds to browser downloads. A user's ad-hoc
  signature does **not** remove it and is **not** a substitute for Apple
  notarization.

So the "ship unsigned, user signs after download" idea works only as this
two-command dance the user runs post-download:

```bash
xattr -dr com.apple.quarantine ~/Downloads/LMACaptureClient  # strip download quarantine
codesign -s - ~/Downloads/LMACaptureClient                   # ad-hoc sign (if shipped unsigned on arm64)
```

That's acceptable for a **CLI aimed at technical users** (many OSS Mac CLIs ship
this way). It's poor, slightly alarming UX for a **GUI app aimed at
non-technical users** — pasting `xattr`/`codesign` from a website is exactly
what notarization exists to avoid.

### ⚠️ The existing LMA CodeBuild pipeline cannot build this

`publish.sh` / the LMA CodeBuild pipeline is **Linux** (SAM, Docker, npm). A
native macOS Swift app using ScreenCaptureKit **cannot be cross-compiled from
Linux**, and `codesign` / `notarytool` are **macOS-only** tools. Therefore:
- The current Linux CodeBuild **cannot produce this artifact at all** — signed
  or unsigned. "Build unsigned in CodeBuild during deploy" is not a small tweak.
- Building it requires a **macOS build lane**: EC2 Mac, a CodeBuild macOS fleet,
  a GitHub Actions macOS runner, or a developer's Mac.

### Distribution options, ranked

1. **Build-from-source on the user's Mac (recommended for prototype / v1).**
   User runs `swift build`. The toolchain ad-hoc-signs automatically and there's
   no quarantine attribute (nothing was downloaded), so it *just runs* — no
   `xattr`, no Apple account, no CI changes, $0. Only cost: users need Xcode
   command-line tools. Fits "buildable/downloadable from the LMA site" directly.

2. **Prebuilt in a macOS lane, shipped unsigned/ad-hoc; user strips quarantine.**
   Add a macOS runner, build, upload to the site/S3 bucket. User runs the two
   `xattr`/`codesign` commands above. Fine for a CLI + technical users; weak for
   a GUI.

3. **Prebuilt + Developer ID + notarization (best UX, real cost).**
   Same macOS lane plus the $99/yr Apple account, Developer ID cert, and notary
   credentials in CI secrets (`codesign --options runtime` → `notarytool submit`
   → `stapler staple`). Users double-click, no warnings. The only pleasant path
   for non-technical users — but requires standing up macOS build infra separate
   from the existing Linux pipeline.

**Recommendation:** option 1 for the prototype and first internal release
(zero infra, zero cost, sidesteps signing entirely); optionally add option 2 as
a convenience prebuilt. Move to option 3 only for a public, non-technical-user
release.

### Gotchas
- **Sign inside-out**: sign nested frameworks/helpers/dylibs before the outer
  bundle, then the `.dmg`/`.pkg` last.
- **CI signing** needs the Developer ID cert imported into a temporary keychain
  and unlocked; store the cert (`.p12`) and notary credentials as CI secrets.
- **Certificates expire** (Developer ID Application: ~5 years) and depend on
  active membership — a lapsed $99 renewal breaks your ability to notarize new
  builds (already-notarized builds keep working).
- **Timestamping**: `codesign` uses Apple's secure timestamp by default; keep it
  (needed so signatures stay valid after the cert expires).
- **First-launch permission dance**: Screen Recording usually requires the user
  to toggle the app in System Settings and **relaunch** — build that into
  onboarding; you can't fully script it away.
- **`spctl -a -vvv LMACaptureClient.app`** and `codesign -dv --verbose=4` are your
  verification tools before publishing.

### Windows (for later)
Analogous but simpler audio (WASAPI loopback is built in). Signing uses an
**Authenticode** code-signing certificate; modern practice is an **OV/EV cert
on a hardware token or cloud HSM** (CAs stopped issuing file-based certs).
EV certs clear SmartScreen reputation faster. Budget ~$100–400/yr for the cert.
