---
title: "Desktop Capture App"
---

# Desktop Capture App

The **Desktop Capture App** (**LMA Capture Client**) is a lightweight native
application (macOS and Windows) that streams your **microphone**, your computer's
**system (meeting) audio**, and — optionally — your **screen video** directly to
LMA. Because it captures the operating system's audio, not a browser tab, it can
transcribe meetings you join from a **native desktop app** (Zoom, Microsoft Teams,
Cisco Webex, Slack huddles, phone bridges, …), which the
[Chrome Extension](browser-extension.md) and [Stream Audio/Video](stream-audio.md)
options cannot. It adds **no bot** or extra attendee to the meeting.

> **Status:** macOS and Windows are available today. The app is distributed as
> source that you build locally with a one-step script — a native app using
> ScreenCaptureKit (macOS) or WASAPI/WPF (Windows) cannot be cross-compiled by
> LMA's Linux build pipeline, and code-signing tools are OS-specific, so building
> on your own machine is both required and the most trustworthy option.




https://github.com/user-attachments/assets/9b323496-4eb9-4f22-aa45-0f2f05afaa2e




## How it works

- Your **microphone** is transcribed as the meeting owner — the **"My Mic"**
  channel (the LOCAL channel downstream).
- Your computer's **system audio** — the remote participants — is the
  **"Meeting Audio"** channel (the REMOTE channel downstream).
- Audio streams to the **same** secure WebSocket transcriber endpoint the
  browser options use; the server is unchanged. From there it flows through the
  identical pipeline (real-time transcription, Meeting Assistant, summaries,
  knowledge base).
- The app sends your sign-in tokens to the transcriber as WebSocket
  subprotocols, so the connection URL carries none
  ([WebSocket Streaming API, section 4](websocket-streaming-api.md#4-authentication)).
  Before it connects, the app reads the transcriber's capabilities document
  (`/api/v1/capabilities`, which needs no token), and puts the tokens in the
  query string only when that answers `401`, as a transcriber from before the
  subprotocol option does. The answer is kept for five minutes. A connection
  that fails is retried with the subprotocols, never with the tokens in the URL.
  The app never writes a token to its log.
- **macOS** captures system audio via **ScreenCaptureKit** (loopback) and the
  mic via **AVAudioEngine**. **Windows** captures system audio via **WASAPI
  loopback** and the mic via **WASAPI capture**. On both, the two mono sources
  are interleaved into 2-channel 16-bit PCM, held in step so that a sample of
  meeting audio is sent with the mic sample captured at the same moment.
  A source can stop delivering audio altogether: Windows loopback capture sends
  nothing while no sound is playing on the playback device. Once one source has
  been silent for more than about 300 ms while the other delivers, its channel is
  sent as silence, so your microphone keeps streaming when nobody else is
  talking, and the two channels are back in step as soon as the silent source
  delivers again. Each channel buffers at most 5 seconds of audio.

> On **Windows**, system-audio (loopback) capture is built into the OS and needs
> **no special permission** — there is no equivalent of the macOS Screen
> Recording prompt. The only OS gate is the microphone privacy setting.

## Optional: identify separate speakers

By default each channel gets a single speaker name — everything from system audio
is the **Meeting Audio** label, everything from your mic is the **My Mic** label.
That is enough for a one-to-one call, but not when several people share a channel.

**Settings (⚙) → Speaker identification** turns on speaker partitioning
(diarization) independently per channel, on whichever engine the deployment uses:

| Setting | Turn it on when |
|---|---|
| **Identify separate speakers in meeting audio** | The call has several remote participants |
| **Identify separate speakers on my microphone** | Several people share this mic, e.g. a conference room |

Distinct voices are appended to the channel's label as `(spk_0)`, `(spk_1)`, … —
for example `Other participants (spk_0)`. The transcript shows each voice as its
own turn, and the labels also reach the meeting summary and Meeting Assistant.

Both are **off by default** and take effect on the **next** recording (they ride
the session's opening message, so they cannot change mid-meeting; Settings is
disabled while streaming for the same reason). Speakers are numbered **per
channel**, each starting at `spk_0`, and accuracy is best with **five or fewer
voices per channel**. Labels are numbers, not names: Transcribe distinguishes
voices but does not identify whose they are. There is no additional Amazon
Transcribe charge.

For headless/CLI use, the same options are `--diarize-system` / `--diarize-mic`
(or `LMA_DIARIZE_SYSTEM` / `LMA_DIARIZE_MIC`).

### Choosing the transcription engine

Which engine a desktop meeting uses is the deployment's **Stream Audio/Video, Chrome extension and Desktop Capture** setting
in the **Transcription Engine** section of **Configuration ▸ Configuration**, the same setting that covers Stream Audio/Video and the
Chrome extension; it ships on Amazon Transcribe, and an admin can move it onto the
[ASR MicroVM engine](microvm-asr.md) wherever that engine is deployed. When the deployment runs that engine, `--asr-engine microvm` or
`--asr-engine transcribe` (`LMA_ASR_ENGINE`, or `asrEngine` in `lma-config.json`)
overrides that setting for one run in either direction; omit it and the deployment
setting applies.

Both engines produce speaker labels, so the two flags above do **not** pick an engine.
The on-demand engine separates voices sharing a single microphone more reliably, but it
transcribes only the languages its deployed model bundle supports (see [Languages](microvm-asr.md#languages)) and does not support content redaction, custom vocabularies, custom
language models or language identification. While the deployment's Amazon Transcribe
settings set a language that bundle does not support or use any of those, meetings stay on Amazon Transcribe, and
`--asr-engine microvm` does not change that. A meeting whose MicroVM cannot start falls
back to Amazon Transcribe on its own.

## Optional: record screen video

In addition to audio, the app can **capture and stream desktop video** — a
screen or a specific window — so LMA saves a **video recording of the meeting**
alongside the audio, just like the Virtual Participant does. It's **off by
default**; turn it on per user in **Settings (⚙)**:

- **macOS** encodes the chosen display/window with **ScreenCaptureKit +
  VideoToolbox** (H.264). It reuses the **Screen Recording** permission the app
  already needs for system audio — **no new prompt**.
- **Windows** encodes with **Windows.Graphics.Capture + Media Foundation**
  (H.264). No extra permission is required.

The video is streamed to the transcriber over a **second WebSocket connection**
(so it never delays real-time audio/transcription), muxed with the meeting
audio into a single **MP4** at the end of the call, saved to the LMA recordings
bucket, and shown in the call detail page's **Recording Video** player — the
same place Virtual Participant recordings appear. Capture runs at ~5 fps and up
to 1080p, which keeps CPU and bandwidth modest while staying legible for slides.
While the video arrives, the transcriber also keeps a **key frame** each time
the picture changes to something new and holds still — each slide, each page —
and stores it on the meeting; see
[Meeting Video and Key Frames](meeting-video.md#desktop-video). The app captures
the whole display, so a meeting window showing camera video also yields frames;
those are recognised when their text is read and left out of the summary and
the Screen share tab ([Camera frames](meeting-video.md#camera-frames)).

When screen video is enabled, the one-time consent gate and the live recording
view both show a **"Screen video is ON"** notice, since screen contents are more
sensitive than audio alone.

The video is recorded only where the deployment allows it: **Meeting Recording ›
Record screen video from streaming clients** on the Configuration page must be
on (it is on by default and in the Standard, Internal meetings and Customer
account presets, and off in the Team-hosted, Regulated and Regulated notify
presets), and the `EnableVideoRecording` stack parameter must be `true` (with
it `false`, the server discards the video the app sends). One setting controls
screen video from every streaming client: this app, the Stream Audio/Video page
and the browser extension. Where it is off, the transcriber refuses the app's
video (an earlier build of the app is not told: its video is accepted and
discarded, and nothing of it is kept); the app stops the video for that meeting, says
*"Screen video is turned off for this LMA deployment, so this meeting records
audio only."* in a notification and in its log, and the audio carries on. The
app also stops the video, without reconnecting it, when the meeting's consent
stops capture.

> **Backward compatible.** The video stream is a purely additive, second WebSocket
> announced by a new `START_VIDEO` message. Clients that don't send it, and
> servers that predate it, behave exactly as before — audio streaming is
> untouched.

## Optional: stop recording automatically after silence

If a meeting ends and nobody presses **Stop**, the app keeps streaming silence:
the meeting stays "in progress" in LMA with the wrong end time, the silence is
transcribed and billed, and anything said at the desk later lands in that
meeting's transcript. **Settings (⚙) → Auto-stop → Stop recording after a period
of silence** ends such a recording for you. It is **off by default**; when you
turn it on, choose **5, 10, 15 or 30 minutes** (10 is preselected).

- **What counts as silence.** Neither channel, the meeting (system) audio nor
  your microphone, has any sound for the whole period. A single second of sound
  on either channel starts the period again. A muted channel counts as silent.
  Each channel is judged on what its source captured. A source that delivers
  nothing counts as silent: Windows, for example, delivers no system audio at
  all once nothing is playing, as after the meeting app ends the call. Only a
  second in which neither the microphone nor the system audio delivered
  anything is left out, and the timer waits for audio to arrive again.
- **Paused time does not count.** While the recording is paused the timer is
  held at zero, and resuming starts a full period.
- **A warning first.** One minute before the recording would stop, the app shows
  a notification (macOS: a user notification with a **Keep recording** button;
  Windows: a tray notification, which keeps recording when you click it) and a
  countdown with a **Keep recording** button in the control panel. Keep recording
  restarts the full period; so does any sound.
- **The normal stop.** When the period runs out, the app stops exactly as if you
  had pressed **Stop**: it sends the end-of-meeting message and closes the audio
  and video streams, so LMA finalizes the meeting as usual. The panel, the log and
  the "Recording stopped" notification say *"Stopped automatically after 10
  minutes of silence."*

The setting is saved with the app's other settings and takes effect on the next
recording.

**The silence threshold** is an RMS level of **0.01** (about -40 dBFS) on each
channel, measured over the same one-second window the level meters show. On the
panel's meters that is 3% of the bar, which looks empty, and the CLI's text meter
shows nothing until about 0.033. Speech, whether from your microphone or played by
the meeting app, is typically -30 to -15 dBFS over a second (0.03 to 0.18), so even
quiet talk resets the timer. The comfort noise that Zoom, Teams and Meet play while
nobody talks, and a quiet room heard through a laptop microphone, are typically
-60 to -50 dBFS (0.001 to 0.003), and a fan or air conditioning picked up with
automatic gain is around -45 dBFS; all of those count as silence. These are typical
levels rather than measurements of every setup. In a room louder than the
threshold the timer never runs out, which is the same as leaving the setting off.

For headless/CLI use, pass `--auto-stop-silence <minutes>` (or set
`LMA_AUTO_STOP_SILENCE`); `0` or `off` turns it off. The CLI prints the warning,
accepts `k` to keep recording when it has a terminal, and on timeout stops as
Ctrl-C does and exits 0. The same value given when launching the menu-bar or tray
app replaces the Settings choice for that run only, and the Settings window says
so. That is also the quick way to try the feature: a value of `1` stops after one
minute of silence, with the warning after 30 seconds.

The value reaches only a copy of the app started with it, so make sure no copy is
still running first. Otherwise the running copy keeps its Settings choice and no
"This run was started with --auto-stop-silence" line appears. On macOS, choose
**Quit** from the menu-bar icon, check that
`pgrep -fl LMACaptureClient` prints nothing (if it does, run
`pkill -f 'LMACaptureClient-<stack>.app/Contents/MacOS/LMACaptureClient'`), then
run `open /Applications/LMACaptureClient-<stack>.app --args --auto-stop-silence 1 --gui`.
Keep `--gui` last, and launch through `open` as shown rather than the binary itself,
so the privacy permissions apply. `ps -axww -o pid=,args= | grep '[L]MACaptureClient'`
shows the arguments the running copy received. On Windows, quit the tray app
(including any copy in the hidden icons) and run
`& "$env:LOCALAPPDATA\Programs\LMA Capture Client (<Stack>)\LMACaptureClient.exe" --auto-stop-silence 1 --gui`
in PowerShell.

## Recording consent

You are responsible for complying with the legal, corporate, and ethical
restrictions that apply to recording meetings and calls — in many jurisdictions
**all participants must consent** to being recorded. Do not use this app to
stream, record, or transcribe calls if otherwise prohibited.

The app shows this disclaimer **before your first recording** and requires you
to agree (the same consent gate as the browser extension and the web UI's
Stream Audio/Video tab). After that:

- A one-line reminder — *"Ensure all participants have consented to
  recording"* — stays visible next to the **Start** button; hovering it shows
  **when you agreed** and the exact text you agreed to.
- **Settings (⚙ gear)** keeps your **consent record**: the date/time you
  agreed and the full disclaimer text, expandable for review.
- If the deployment's disclaimer wording is **changed** by your administrator,
  the app asks you to agree to the **new** text once — your recorded consent
  covers the text you actually saw.

The text is configurable per deployment via the `RecordingDisclaimer`
CloudFormation parameter, so organizations can substitute their own legal
wording; the app picks it up from the `lma-config.json` baked into the
download.

### Meeting consent (Notify and Opt-in deployments)

When your administrator sets the deployment's [meeting consent](meeting-consent.md)
mode to Notify or Opt-in, the panel shows a **Meeting consent** block above
**Start Recording**, and asks it afresh for every meeting. The app reads the
mode from the transcriber when you sign in and when the panel opens; with the
mode Off, or a transcriber from before this feature, no block is shown.

- **The notice** to share, filled with your microphone label and the meeting
  name: read it out, or press **Copy notice** and paste it into the meeting chat.
  With **Also record screen video** on, and a deployment that records screen
  video from streaming clients, it ends with the deployment's video sentence
  (Meeting Consent › **Video sentence**), and the meeting's consent record keeps
  the notice with it.
- **The confirmation**: in Opt-in, *Everyone in the meeting agreed to it being
  recorded and transcribed*, with **how** (out loud, in the meeting chat, or in
  the invitation's terms) and an optional note. In Notify, *I have told everyone
  in the meeting*, which may be left unticked.
- **Capture evidence** (optional): keeps one frame of the screen or window
  selected as the screen-video source in Settings — the meeting window, for
  example the chat after everyone replied — on the meeting's consent record,
  where it is checked with a vision model. It works whether or not screen video
  is being recorded. On macOS it needs macOS 14 or later and the Screen Recording
  permission.
- **While recording**: the consent status as the meeting's record answers it,
  **Capture evidence** again, and **Participant objected** with an optional
  name, which stops recording and transcription at once and records the
  objection on the meeting.

In **Opt-in**, Start is refused until you confirm, and nothing is recorded or
transcribed until the transcriber has recorded your confirmation on the
meeting, usually a second or two after Start; screen video starts at that
point too. If the confirmation cannot be recorded, the recording stops and the
panel says why. A recording that the transcriber stops for consent — an
objection, or a confirmation it could not record — is not reconnected.

For headless/CLI use, the app prints the notice and needs
`--consent-method verbal|chat|invite_terms` (`LMA_CONSENT_METHOD`) to confirm
how everyone agreed, with an optional `--consent-note` (`LMA_CONSENT_NOTE`); an
Opt-in meeting started without it exits with code 2, and a meeting the
transcriber stops for consent exits with code 3.

Builds of the app from before this feature show no consent block. How the
transcriber treats their recordings — capture with a warning, or refuse — is the
**Streaming clients without a consent step** setting; see
[Clients without a consent step](meeting-consent.md#clients-without-a-consent-step).

## Download and install (macOS)

1. In the LMA web app, open **Meeting Assistant ▸ Sources ▸ Desktop Capture App
   (Native)** and click **Download for macOS**. The zip is **preconfigured for
   your deployment** (endpoint + Cognito settings baked in), so you only sign in
   with your normal LMA username and password.
2. Unzip it.
3. If you don't already have Apple's command-line tools, install them once:
   ```bash
   xcode-select --install
   ```
4. In Terminal, `cd` into the unzipped folder and run the installer **with
   `bash`** (not `./`):
   ```bash
   bash install-macos.sh
   ```
   It clears the macOS download quarantine, checks prerequisites, builds the
   app, and installs it to `/Applications/LMACaptureClient.app`. (Terminal is only
   used to build and install — you won't run the app from Terminal.)

   > ⚠️ **Use `bash install-macos.sh`, not `./install-macos.sh`.** On recent
   > macOS, running a freshly downloaded script directly makes the kernel
   > `execve()` a quarantined file, which Gatekeeper blocks with *"Apple could
   > not verify … is free of malware"* **before the script runs** — so its own
   > quarantine-clearing never happens. Running it via `bash` reads the script as
   > data (no `execve` on a quarantined file), so it runs and clears the flag
   > from the rest of the folder itself.
5. **Launch it like a normal app.** Click its **Dock icon** (the installer pins
   it), press **⌘-Space** (Spotlight) and type **LMACaptureClient**, or
   double-click it in Finder. An **LMA** item appears in the menu bar
   (top-right) and the app's icon appears in the Dock.

   > **Searching for it:** in the Dock and menu bar the app is labelled
   > **LMA Capture Client (&lt;Stack&gt;)**, but Spotlight and `open -a` match the
   > bundle's *filename* — `LMACaptureClient-&lt;stack&gt;` — so search for that (the
   > installer prints the exact name when it finishes).

   > ⚠️ **Don't launch it from Terminal.** Always launch via Spotlight, Finder,
   > or `open /Applications/LMACaptureClient-<stack>.app` — never the binary
   > inside `Contents/MacOS`.
   > Only launching through macOS gives the app its own privacy identity; running
   > it from Terminal makes macOS attribute Microphone / Screen Recording to
   > **Terminal**, and system-audio capture silently won't work.
6. Approve the **Microphone** prompt. Then open **System Settings ▸ Privacy &
   Security ▸ Screen Recording**, enable **LMA Capture Client**, and **quit and
   relaunch** it (Screen Recording requires a restart to take effect). Screen
   Recording is what lets macOS capture system/meeting audio, even for audio-only
   capture.
7. Left-click the **LMA** menu-bar item, sign in with your LMA username and
   password, and click **Start**. Your meeting appears in the
   [Meetings List](web-ui-guide.md) with a live transcript.

> **Tip: use headphones.** Otherwise your speakers' meeting audio can bleed into
> your microphone and appear faintly on both transcript channels.

> **Later:** to move to a newer LMA release see
> [Updating to a new version](#updating-to-a-new-version); to remove the app see
> [Uninstalling](#uninstalling).

### "Apple could not verify… is free of malware" (Gatekeeper)

macOS flags files downloaded from a browser, and on recent versions it **blocks
running a downloaded script directly** (`./install-macos.sh`) — the kernel
`execve()`s a quarantined file, Gatekeeper kills it, and the script's own
quarantine-clearing never gets to run. Run it via `bash` instead, which isn't
blocked:

```bash
bash install-macos.sh
```

To clear the whole folder up front instead (then either form works):

```bash
xattr -dr com.apple.quarantine .
./install-macos.sh
```

## Download and install (Windows)

On Windows, loopback (system) audio capture is built into the OS and needs
**no special permission** — the only OS gate is the microphone privacy toggle.

1. In the LMA web app, open **Meeting Assistant ▸ Sources ▸ Desktop Capture App
   (Native)**, choose **Windows**, and click **Download for Windows**. The zip is
   **preconfigured for your deployment** (endpoint + Cognito settings baked in),
   so you only sign in with your normal LMA username and password.
2. Unzip it (right-click ▸ **Extract All**).
3. Install the **.NET 8 SDK** once from
   [dotnet.microsoft.com](https://dotnet.microsoft.com/download/dotnet/8.0). No
   admin is required — it can install into your user folder.
4. In **PowerShell**, `cd` into the unzipped folder and run the
   build-and-install script:
   ```powershell
   ./build-windows.ps1 -SelfContained -Install
   ```
   It builds a standalone app, runs a built-in self-test, installs it to
   `%LOCALAPPDATA%\Programs\LMA Capture Client (<Stack>)` (no admin needed), and adds a
   **Start Menu** shortcut — so you don't have to dig into the build output. It
   ends with **INSTALL SUCCEEDED**; that banner is the thing to look for.
   - Omit `-Install` to just build (the exe lands in
     `bin\Release\net8.0-windows\win-x64\publish\`).
   - Add `-DesktopShortcut` for a desktop icon too.
   - Add `-ProgramFiles` to install machine-wide under `%ProgramFiles%` instead
     (prompts for admin to do the copy).
5. **Launch it** from the **Start Menu** (press the **Windows key**, type **LMA
   Capture Client**, Enter). **No window opens** — the app lives in the **system
   tray**, at the bottom-right next to the clock:

   ![LMA tray icon: gray when idle, red while recording](../images/readme-audio-capture-windows-tray-icons.png)

   **Left-click that icon** for the controls panel. (Once you start recording, a
   **taskbar button** appears too — see
   [Using the system-tray + taskbar app](#using-the-system-tray--taskbar-app-windows).)
   If SmartScreen warns about an unrecognized app, choose **More info ▸ Run
   anyway** — expected for a locally built, unsigned app.
6. If Windows blocks microphone access, enable it in **Settings ▸ Privacy &
   security ▸ Microphone** (turn on *Microphone access* and *Let desktop apps
   access your microphone*), then restart the app. **System/meeting audio needs
   no permission.**
7. Left-click the **LMA** tray icon, sign in with your LMA username and password,
   and click **Start**. Your meeting appears in the
   [Meetings List](web-ui-guide.md) with a live transcript.

> **Tip: use headphones.** Otherwise your speakers' meeting audio can bleed into
> your microphone and appear faintly on both transcript channels.

> **Later:** to move to a newer LMA release see
> [Updating to a new version](#updating-to-a-new-version); to remove the app see
> [Uninstalling](#uninstalling).

### "Windows protected your PC" (SmartScreen)

Expected for a locally built, unsigned app. Click **More info**, then **Run
anyway**. (A future release may ship an Authenticode-signed build to avoid this.)

## Using the menu-bar + Dock app (macOS)

Launched with no arguments (the normal case), the app lives in **two places**:
an **LMA** item at the top-right of the menu bar, and an icon in the **Dock**
(the installer pins it there).

Menu-bar item:

- **Left-click** the item for the controls popover: sign in / out,
  **Start** / **Stop** / **Pause**, **mute mic**, **mute system audio**, live
  per-channel **level meters**, and **Open in LMA** (jumps to the live meeting in
  your browser).
- While recording, the icon turns **red** so it's obvious at a glance.
- **Right-click** the item for **Quit** (kept out of the popover so it isn't
  confused with *Stop*). Quitting while recording — from here, the Dock or
  **⌘Q** — stops the recording first, as *Stop* does.

Dock icon:

- While recording, the Dock icon shows a **red dot** and a **REC** badge
  (**⏸** while paused), and it clears when you stop.
- **Right-click** the Dock icon for quick controls: **Start / Pause / Resume /
  Stop Recording** and **Open Control Panel**.
- **Click** the Dock icon to open the control panel as a regular window (same
  controls as the popover).

> **Why both?** On MacBooks with a notch, macOS silently hides menu-bar icons
> that don't fit — and starting a recording adds the system's orange mic
> indicator to the menu bar, which can push the LMA icon out of view at the
> exact moment you need it. The Dock icon is always visible, so you always have
> a way to see recording state and stop the recording. If your menu bar is
> crowded, you can also **⌘-drag** the LMA menu-bar icon further right so it's
> among the last to be hidden.

While the app is in front, the standard macOS shortcuts work: **⌘C**, **⌘V**,
**⌘X**, **⌘A** and **⌘Z** in any field — including pasting into the sign-in form
from a password manager — **⌘,** for Settings, **⌘W** to close a window and
**⌘Q** to quit.

Popover options:

- **Remember my email** — prefills your login next launch (email only; the
  password is never stored).
- **Start automatically at login** — registers the app as a macOS login item.
  The installer already placed the app in `/Applications`, so this works out of
  the box. You can also manage it in **System Settings ▸ General ▸ Login Items**.
- **Elapsed time** — while recording, the panel and the menu-bar item show how
  long the recording has been running (also in the icon's hover text).
- **Notifications** — macOS notifies you when recording starts and stops; the
  stop notification opens the meeting in LMA when clicked. You are also notified
  if a window you chose for screen video closes and capture falls back to the
  whole screen.
- **Recent meeting names** — the clock button beside the meeting-name field
  re-uses a recent name (handy for recurring meetings).
- **Continue an existing meeting…** — the link under **Start Recording** adds
  this recording to a meeting that already exists in LMA, even one shown as
  **Done**. See [Continue an existing meeting](#continue-an-existing-meeting).
- **What will be captured** — a summary box above **Start Recording** (and again
  while recording) names the **microphone** in use and, when screen video is on,
  **which screen or window** will be recorded, with a small preview of it. This
  is deliberately on the main panel rather than buried in Settings: sharing the
  wrong screen is easy to do and hard to undo.
- **Settings (⚙ gear, top-right of the popover)** — opens a separate, resizable
  **Settings window** where you customize how the two channels are labeled in the
  LMA transcript, which microphone is captured, and screen video. Closing the
  Settings window brings the main panel back.
  - **My mic** speaker label — defaults to your signed-in email address.
  - **System** speaker label — defaults to **"Other participants"**.
  - **Microphone** — pick a specific input device, or leave **System Default**
    to follow your Sound settings. If a chosen mic is unplugged, recording
    falls back to the default. Changes are saved immediately and apply to the
    **next** recording (the gear is disabled while recording).
  - **Speaker identification** — two independent toggles, both off by default:
    **Identify separate speakers in meeting audio** and **Identify separate
    speakers on my microphone**. When on, Amazon Transcribe tells apart the
    individual voices in that channel and appends `(spk_0)`, `(spk_1)`, … to the
    label above (see
    [Optional: identify separate speakers](#optional-identify-separate-speakers)).
  - **Also record screen video** — off by default. When on, choose from a list of
    your **screens and windows**, each with a **thumbnail preview**, its name as
    macOS reports it (e.g. *DELL U2720Q*), and its **resolution** — so two
    similar monitors are easy to tell apart. **Refresh** re-scans and re-captures
    the previews. The chosen screen/window is recorded with the meeting and saved
    as a video in LMA (see
    [Optional: record screen video](#optional-record-screen-video)).

    > Thumbnail previews need **macOS 14 or later**. On macOS 13 the list still
    > shows each source's name and resolution.

### Running it in the background

The app uses no audio or CPU when idle, so the intended usage is to leave it
running and click **Start** when a meeting begins. **To relaunch after
quitting**, click its Dock icon, press **⌘-Space** (Spotlight) and type
**LMACaptureClient**, or run `open /Applications/LMACaptureClient-<stack>.app`.

## Using the system-tray + taskbar app (Windows)

Launched with no arguments (the normal case), the app lives in the **system
tray** — the notification area at the bottom-right, next to the clock — with
**no window**. While recording, it *also* takes a **taskbar button**, so a live
recording is always visible and always stoppable.

Tray icon:

![LMA tray icon: gray when idle, red while recording](../images/readme-audio-capture-windows-tray-icons.png)

- **Left-click** the icon for the controls panel: sign in / out,
  **Start** / **Stop** / **Pause**, **mute mic**, **mute system audio**, live
  per-channel **level meters**, and **Open in LMA** (jumps to the live meeting in
  your browser).
- While recording, the icon turns **red** so it's obvious at a glance. The app
  asks Windows to keep it out of the ▲ overflow so the red icon stays visible; if
  Windows still hides it, drag it onto the taskbar once.
- **Right-click** the icon for **Quit** (kept out of the panel so it isn't
  confused with *Stop*).
- Want it one click away even when idle? Right-click **LMA Capture Client** in the
  Start Menu ▸ **More** ▸ **Pin to taskbar**. (Windows 10+ removed the API that
  would let the installer do this for you.)
- **Only one copy runs at a time.** Opening the app again — from that pinned
  shortcut, the Start Menu, or the .exe — **opens the controls panel** of the copy
  already running instead of adding a second tray icon.

Taskbar button (while recording):

- A taskbar button appears when you **Start** and disappears when you **Stop** —
  nothing clutters your taskbar between meetings.
- Its icon carries a **red dot**, and the button glows **green while recording /
  yellow while paused**.
- **Hover** it for **Pause/Resume** and **Stop** buttons right in the thumbnail
  preview — no need to open a window.
- **Right-click** it for quick actions: **Start / Pause / Resume / Stop
  Recording** and **Open Control Panel**.
- **Click** it to open the control panel as a regular window (same controls as
  the tray panel).
- **Closing or minimizing that window does not stop the recording** — it stays in
  the taskbar and keeps streaming. Recording only stops when you choose **Stop**.

> **Why both?** Windows 11 tucks tray icons it hasn't seen before into the ▲
> overflow flyout, and can hide them again later — potentially at the exact
> moment you want to check or stop a recording. The taskbar button can't be
> hidden that way, so while you're recording you always have a visible indicator
> and a one-click Stop. When nothing is recording the app goes back to tray-only
> and stays out of your way.

Panel options:

- **Remember my email** — prefills your login next launch (email only; the
  password is never stored).
- **Start automatically at login** — adds a per-user startup entry that launches
  the tray app when you sign in; the toggle reflects the real system state.
- **Elapsed time** — while recording, the panel, the tray tooltip, and the
  taskbar button show how long the recording has been running.
- **Notifications** — a tray balloon appears when recording starts and stops;
  clicking the stop balloon opens the meeting in LMA. You are also notified if a
  window you chose for screen video closes and capture falls back to the whole
  screen.
- **Recent meeting names** — the clock button beside the meeting-name field
  re-uses a recent name (handy for recurring meetings).
- **Continue an existing meeting…** — the link under **Start Recording** adds
  this recording to a meeting that already exists in LMA, even one shown as
  **Done**. See [Continue an existing meeting](#continue-an-existing-meeting).
- **What will be captured** — a summary box above **Start Recording** (and again
  while recording) names the **microphone** in use and, when screen video is on,
  **which screen or window** will be recorded. This is deliberately on the main
  panel rather than buried in Settings: sharing the wrong screen is easy to do
  and hard to undo.
- **Settings (⚙ gear, top-right of the panel)** — opens a separate, resizable
  **Settings window** where you customize how the two channels are labeled in the
  LMA transcript, which microphone is captured, and screen video. Closing the
  Settings window brings the main panel back.
  Each label field shows its **default in grey**; leave the field blank to use
  it, or type to override.
  - **My mic** speaker label — defaults to your signed-in email address.
  - **System audio** speaker label — defaults to **"Other participants"**.
  - **Microphone** — pick a specific input device, or leave **System Default**
    to follow Windows' input device setting. If a chosen mic is unplugged,
    recording falls back to the default. Changes are saved immediately and
    apply to the **next** recording (the gear is disabled while recording).
  - **Speaker identification** — two independent checkboxes, both off by default:
    **Identify separate speakers in meeting audio** and **Identify separate
    speakers on my microphone**. When on, Amazon Transcribe tells apart the
    individual voices in that channel and appends `(spk_0)`, `(spk_1)`, … to the
    label above (see
    [Optional: identify separate speakers](#optional-identify-separate-speakers)).
  - **Also record screen video** — off by default. When on, choose from a list of
    your **screens and windows**, each with a **thumbnail preview**, the monitor's
    own name (e.g. *DELL U2720Q*), and its **resolution**, so two similar monitors
    are easy to tell apart. The chosen screen/window is recorded with the meeting
    and saved as a video in LMA (see
    [Optional: record screen video](#optional-record-screen-video)).

The app uses no audio or CPU when idle, so the intended usage is to leave it in
the tray and click **Start** when a meeting begins. **To relaunch after
quitting**, press the **Windows key**, type **LMA Capture Client**, and press
Enter. If it's already running, that just brings up its controls panel — you
can't accidentally end up with two.

> **Developer / headless mode.** Any command-line flag runs a headless CLI that
> streams to stdout with a live VU meter (`--cli` forces it). `--selftest`
> validates the login crypto offline, and `--capture-test <seconds> <out.wav>`
> records the exact streamed stereo PCM with no server — useful for confirming
> **ch0/Left = system, ch1/Right = mic** by measuring per-channel RMS. The
> once-a-second meter line notes how much silence was padded into a channel
> whose source delivered no audio in time (for example, system audio while
> nothing is playing).

## Continue an existing meeting

When the app was closed by mistake, the computer restarted, or you pressed
**Stop** too early, you can carry on recording into the **same** LMA meeting
instead of starting a new one. Its transcript, meeting page and consent record
then stay together, and the meeting keeps its original date in the meeting list.

1. Open the meeting's page in LMA and copy its Meeting ID with the copy button
   beside the meeting's title (the full ID is also on the **Details** tab), or
   copy the page's whole address from the browser.
2. In the app's panel, choose **Continue an existing meeting…** under **Start
   Recording**.
3. Paste the meeting ID or the page address into the field, and press
   **Continue Meeting**. Complete the meeting consent step if the panel shows
   one, as for any recording.

The app first asks LMA to reopen the meeting, then records into it. The rest of
the recording works as usual: pause, mute, screen video, **Open this meeting in
LMA** and **Stop**. **Start a new meeting instead** goes back to the usual
**Start Recording**. When a continued recording ends, the panel offers a new
meeting again, so the next **Start Recording** starts a new meeting as before.

What happens to the meeting:

- A meeting shown as **Done** shows as in progress again once the app starts
  capturing, and returns to **Done** when you stop.
- The new transcript follows the existing one on the same timeline: it starts
  one second after the latest time already in the transcript (rounded up to a
  whole second). The time that passed between the two recordings is not shown.
- When you stop, the end-of-meeting work runs again: the speaker naming pass,
  the transcript deletion schedule, and the summary, which is generated again
  over the whole transcript and replaces the earlier one (including a summary
  written by hand). A deployment's start-of-call Lambda hook is invoked again,
  with a `SessionNumber` in its payload, and its post-call hook receives the new
  summary.
- A pending transcript deletion (see [Transcript deletion](transcript-deletion.md))
  is cancelled when the continued recording starts capturing, and scheduled
  again when it ends.
- The consent step is asked again, and what you confirm is recorded on the
  meeting's existing consent record, beside the earlier notices and replies.

Who can continue a meeting, and when:

- The meeting's **owner** or an **Admin**. A user the meeting is shared with
  cannot.
- Not while the meeting is still being captured. After a dropped connection the
  server holds a meeting for 60 seconds for the app to reconnect, so a meeting
  whose recording stopped unexpectedly may take a minute to show as **Done**.
- Not within 15 minutes of another reopen of the meeting whose capture has not
  started yet, such as a Virtual Participant [rejoin](virtual-participant.md#rejoin)
  that is still joining, or another user's continuation. After 15 minutes that
  reopen is taken to have been abandoned. Your own continuation is not held off
  this way: until LMA has recorded that its session started, **Continue
  Meeting** answers with the same session again, so a recording that did not
  start (it was refused, the connection failed, or the app was closed) can be
  retried. LMA cannot tell that retry from a second app signed in as you, so
  continue a meeting from one app at a time.
- Not once the meeting's transcript has been deleted by the Retention settings.

If the meeting cannot be continued, the panel says why under the field and
nothing is recorded:

| Message | What to do |
|---|---|
| *There is no meeting with this ID.* | Check the meeting ID; copy it again from the meeting's page. |
| *Only the meeting's owner or an Admin can continue this meeting.* | Ask the owner to continue it, or start a new meeting. |
| *This meeting's transcript has been deleted…* | Start a new meeting. |
| *This meeting is still being captured…* | Wait until the meeting shows as **Done** in LMA, then try again. |
| *This meeting was reopened a few minutes ago…* | A Virtual Participant rejoin, or another user, reopened the meeting and that capture has not started. Wait until it has ended, or 15 minutes. Your own earlier **Continue Meeting** does not hold you off: until its session has started, pressing it again answers with the same session. |

**Continue an existing meeting…** is shown only by a download that includes
LMA's API endpoint: `apiEndpoint` (the REST API) in `lma-config.json`, or
`graphqlEndpoint` in packages built by a stack that predates the REST API. A
copy downloaded from an earlier deployment does not show it, or continues
meetings through AppSync; download the app again after updating the stack.

Limitations:

- **Recordings.** Each recording is stored in files of its own, which start at
  0:00: the continued recording's audio is `<meeting ID>_s2.wav` (`_s3` and so
  on) under the recordings prefix, and its screen video is a file of its own
  too. The meeting record keeps the links of every recording's files
  (`RecordingUrls` and `VideoRecordingUrls`) with the session of each, so
  deleting the meeting deletes all of them. The meeting page's player plays one
  session's recording at a time, at that session's place on the transcript
  timeline, with a selector to choose a session, as for a Virtual Participant
  rejoin; see
  [A meeting continued in more than one session](web-ui-guide.md#a-meeting-continued-in-more-than-one-session).
- **Voice labels.** With **Identify speakers** on, the voices are numbered
  afresh in each recording (`spk_0`, `spk_1`, …), so a name given to a voice on
  the meeting page applies to that label in both recordings. Check the names
  after continuing.
- **Retention.** A continued meeting keeps the expiry it was created with, which
  is also when it leaves the meeting list.
- **Other clients.** A meeting can also be continued:
  - from the Stream Audio/Video page
    ([Continue an existing meeting](stream-audio.md#continue-an-existing-meeting));
  - from the browser extension
    ([Continue an existing meeting](browser-extension.md#continue-an-existing-meeting));
  - by any streaming client, once the meeting has been reopened with the
    `reopenMeeting` mutation
    ([Continuing an existing meeting](websocket-streaming-api.md#continuing-an-existing-meeting)),
    which the client can call itself or leave to the CLI (`lma meetings reopen`,
    see [Meeting Operations](lma-cli.md#lma-meetings--meeting-operations)) or the
    SDK (`client.meetings.reopen`, see
    [Meeting Operations](lma-sdk.md#clientmeetings--meeting-operations));
  - with a Virtual Participant ([Rejoin](virtual-participant.md#rejoin)).

## Updating to a new version

The app **does not update itself**. When your LMA deployment is upgraded to a
new release, download the new package and re-run the same install command — it
replaces the installed copy in place. There is **no need to uninstall first**.

**1. Check which version you have.** The controls panel footer and the
**Settings (⚙)** window show a line like
`LMA Capture Client v0.3.6 · stack LMA-Bob`. Compare it with the version shown
on the download button in the web app (**Meeting Assistant ▸ Sources ▸ Desktop
Capture App (Native)** — e.g. *Download for macOS (0.3.7)*). If they match,
you're current.

**2. Download the new package** from that same page. It is re-generated for your
deployment on every LMA upgrade, so it always carries the current
`lma-config.json` (endpoint, Cognito ids, recording disclaimer).

**3. Unzip it into a new folder** — don't extract over the old one — and re-run
the installer from the **new** folder:

```bash
# macOS — quit the app first (right-click the "LMA" menu-bar item ▸ Quit)
bash install-macos.sh
```

```powershell
# Windows — closes the running copy for you, then replaces it
./build-windows.ps1 -SelfContained -Install
```

On Windows, pass the **same flags you used originally** — add `-ProgramFiles` if
you installed machine-wide (re-run from an elevated PowerShell), and
`-DesktopShortcut` if you want the desktop icon kept.

**What is preserved across an update** (as long as it's the *same* LMA stack):

- Your **saved settings** — remembered email, speaker labels, microphone choice,
  screen-video preference, recent meeting names.
- Your **recording-consent record** — you are not re-prompted, unless your
  administrator changed the disclaimer wording, in which case you agree to the
  new text once.
- **macOS permissions** — Microphone and Screen Recording stay granted. The
  installer signs with a persistent local identity, so rebuilds don't invalidate
  the grants. (If macOS does re-ask, see
  [Troubleshooting ▸ macOS](#macos).)
- **Windows** needs no permission for system audio, and the microphone grant
  persists.

That's because everything machine-scoped (bundle id, install path, registry key,
login item) is derived from the **stack name**, which doesn't change between
releases. A package downloaded from a **different** LMA stack installs
**alongside** the existing one rather than replacing it — see
[Multiple LMA deployments on one machine](#multiple-lma-deployments-on-one-machine).

You can delete the old package folder once the new install succeeds. Keeping it
is harmless — its `--uninstall` / `-Uninstall` still works for the same stack.

## Uninstalling

Both platforms have a single command that removes the app **and everything it
put on your machine**. Run it from any unzipped package folder for that stack
(newest is fine):

```bash
# macOS
bash install-macos.sh --uninstall
```

```powershell
# Windows
./build-windows.ps1 -Uninstall
```

On **Windows** you can equally uninstall from **Settings ▸ Apps ▸ Installed
apps** — the entry is **LMA Capture Client (*Stack*)** — which does the same
thing and doesn't need the package folder at all.

**macOS `--uninstall` removes:** the running app (quit first if open), the
`LMACaptureClient-<slug>.app` bundle from `/Applications` (and `~/Applications`),
the Start-at-login item, the Dock pin, saved settings, and the Screen Recording +
Microphone privacy grants. It **leaves** the one-time local signing certificate
in your login keychain (harmless, and reused if you reinstall) and leaves the
package folder itself — delete that yourself if you're done.

> To remove the certificate too: **Keychain Access ▸ login ▸ My Certificates**,
> delete **LMA Capture Client Local Signing**.

**Windows `-Uninstall` removes:** the running app, the install folder
(`%LOCALAPPDATA%\Programs\LMA Capture Client (<Stack>)` and the `%ProgramFiles%`
copy if present), the Start Menu and Desktop shortcuts, the per-user settings key
(`HKCU\Software\AmazonLMA\CaptureClient\<slug>`), the start-at-login entry, and
the **Apps & features** registration. If you installed machine-wide with
`-ProgramFiles`, run it from an **elevated (admin)** PowerShell — otherwise it
warns that it couldn't remove the `%ProgramFiles%` copy.

Uninstalling only affects this machine. Meetings, transcripts, and recordings
already in LMA are untouched.

If you have clients for **several stacks** installed, each has its own
app/entry and its own uninstall — run the command from that stack's package
folder (or pick that stack's entry in **Apps & features**) to remove just it.

## Multiple LMA deployments on one machine

If you work with more than one LMA stack, you can install **one client per
stack** and run them side by side. Each download is stamped with the stack it
came from, and the app namespaces everything machine-scoped by that name:

| What | macOS | Windows |
| --- | --- | --- |
| App / install name | `LMACaptureClient-<slug>.app` (shown as `LMA Capture Client (<Stack>)`) | `LMA Capture Client (<Stack>)` |
| Identity | bundle id `com.amazon.lma.captureclient.<slug>` | registry `HKCU\Software\AmazonLMA\CaptureClient\<slug>` |
| Settings + consent record | per-stack preferences | per-stack registry key |
| Start at login | separate login item | separate `Run` entry |
| Single instance | separate app | separate mutex, so both can run at once |
| OS permissions | separate Screen Recording / Microphone grants | n/a (loopback needs none) |

The stack name is shown under the app title, in the window titles, in the tray /
menu-bar tooltip, and in the About line at the bottom of the panel (alongside the
app version) — so it's always clear which deployment you are recording into.

`<slug>` is the stack name lowercased with non-alphanumerics replaced by dashes,
plus a short hash of the exact name — e.g. `LMA-VideoTest` becomes
`lma-videotest-4581d5`. The hash is what keeps stacks whose names differ only in
case or punctuation (`LMA-Bob` and `lma-bob` are both valid CloudFormation names)
from sharing settings, permissions, or the single-instance lock.

## Desktop Capture App vs Virtual Participant

Both transcribe meetings without a browser tab, but make different trade-offs.
See the [Meeting Sources overview](meeting-sources.md) for the full comparison
of all capture options.

| Dimension                   | Desktop Capture App                                        | [Virtual Participant](virtual-participant.md)          |
| --------------------------- | -------------------------------------------------------- | ------------------------------------------------------ |
| How it captures             | Runs on your computer; captures OS system audio + mic locally | Headless bot joins the meeting in the cloud       |
| Meeting platforms           | Any native or web app that plays audio on your computer  | Only platforms it can automate (Zoom, Teams, Chime, Webex, Google Meet) |
| Speaker identification      | ❌ No per-speaker names (one "Meeting Audio" channel)    | ✅ Active-speaker names from the meeting platform      |
| In-meeting voice assistant  | ❌ Web-UI chat assistant only                            | ✅ Optional Nova Sonic voice assistant in the meeting  |
| Visible to others           | ✅ No bot / extra attendee                               | ❌ Visible bot joins the meeting                       |
| Who must be present         | You, with the app running on your computer               | ✅ Runs unattended in the cloud                        |
| Video / screen recording    | ✅ Optional (screen or window, off by default)           | ✅ Records the meeting screen/video                    |

**In short:** choose the **Desktop Capture App** when you're attending yourself,
want no visible bot, or need a platform the Virtual Participant doesn't support.
Choose the **Virtual Participant** when you need per-speaker names, an in-meeting
voice assistant, or hands-off unattended recording.

## Supported platforms

| Platform      | Audio capture                                 | Screen video capture (optional)          |
| ------------- | --------------------------------------------- | ---------------------------------------- |
| macOS 13+     | ScreenCaptureKit loopback + AVAudioEngine mic  | ScreenCaptureKit + VideoToolbox (H.264)  |
| Windows 10/11 | WASAPI loopback + WASAPI mic capture           | Windows.Graphics.Capture + Media Foundation (H.264) |

## Troubleshooting

### macOS

- **No remote-participant audio in the transcript.** Grant **Screen Recording**
  to "LMA Capture Client" in System Settings and relaunch. Audio-only capture
  still requires the Screen Recording permission on macOS.
- **macOS keeps asking for Screen Recording permission even though it's
  enabled.** This happens when the app was rebuilt with an ad-hoc signature —
  macOS ties the permission to the exact binary, so every rebuild invalidates
  it while System Settings still shows it "enabled". Fix: rebuild with the
  current `install-macos.sh` (it now signs with a persistent local identity),
  then clear the stale records and re-grant once:
  `tccutil reset ScreenCapture com.amazon.lma.captureclient.<stack>`, relaunch the app,
  start a recording, and approve the prompt. If System Settings shows duplicate
  "LMA Capture Client" rows, remove them with the **–** button first.
- **Build errors / `xcode-select: command not found`.** Install Apple's
  command-line tools (`xcode-select --install`), complete the popup, and re-run
  `bash install-macos.sh`.
- **Updating / uninstalling.** Re-run `bash install-macos.sh` from the new
  package folder to update in place; run `bash install-macos.sh --uninstall` to
  remove it completely. See [Updating to a new version](#updating-to-a-new-version)
  and [Uninstalling](#uninstalling).

### Windows

- **"Windows protected your PC" (SmartScreen).** Expected for a locally built,
  unsigned app. Click **More info**, then **Run anyway**.
- **No microphone / "access denied".** Enable **Settings ▸ Privacy & security ▸
  Microphone** (both *Microphone access* and *Let desktop apps access your
  microphone*), then restart the app. System audio is unaffected.
- **Unfamiliar errors scroll past during install (e.g. `log4net:ERROR …
  lockingModel`).** If the script ends with **INSTALL SUCCEEDED**, the install
  worked. Messages like that come from **other software already on the PC** —
  corporate sync, backup or security tools that register Windows Explorer (shell)
  extensions and get loaded into any process that talks to the shell. LMA doesn't
  use log4net at all. The signals that matter are `All self-tests PASSED` and
  **INSTALL SUCCEEDED**.
- **`dotnet` is not recognized / build errors.** Install the
  [.NET 8 SDK](https://dotnet.microsoft.com/download/dotnet/8.0), open a fresh
  PowerShell window, and re-run `./build-windows.ps1 -SelfContained -Install`.
- **No remote-participant audio.** Make sure meeting audio is playing through
  your default playback device (the app captures the default render endpoint).
  Switching the default device mid-meeting is handled automatically.
- **Updating / uninstalling.** Re-run `./build-windows.ps1 -SelfContained
  -Install` from the new package folder to update in place (it closes the running
  copy for you). To remove it, use **Settings ▸ Apps ▸ Installed apps ▸ LMA
  Capture Client (*Stack*) ▸ Uninstall**, or run `./build-windows.ps1
  -Uninstall`. See [Updating to a new version](#updating-to-a-new-version) and
  [Uninstalling](#uninstalling).
- **"Access to the path … is denied" when re-installing.** A file in the install
  folder is still in use. Quit the app (right-click the tray icon ▸ **Quit**) and
  re-run. For a machine-wide (`-ProgramFiles`) install, re-run from an elevated
  (admin) PowerShell.

### Both platforms

- **Sign-in fails.** Use the same email and password you use for the LMA web
  app. If your organization uses SSO, this app's username/password sign-in may
  not apply — use the [Chrome Extension](browser-extension.md) instead.
- **"Your session expired and could not be renewed. Please sign in again."**
  Your sign-in session is renewed automatically in the background, including
  across sleep, so long meetings and a Start hours after signing in both work
  without you doing anything. This message means the renewal itself was
  refused — most often because your password changed, an administrator signed
  you out everywhere, or you have been signed in for longer than the
  deployment's refresh-token lifetime (30 days by default). Sign in again in
  the app and start a new recording. The app stays running; you should never
  need to quit and relaunch it to recover. (Earlier versions never renewed the
  session at all, so it always died after about an hour — the macOS app
  *disappeared* outright and the Windows app demanded a fresh sign-in
  mid-meeting. If you see either behaviour, update to the current version. See
  [issue #535](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/issues/535).)
- **Signing in again after quitting the app.** The session is held in memory
  only, so a fresh launch always asks for your password again — that is
  expected, not a fault.

## Automated builds

Every pull request that changes a client's source, and every push to `develop`
and `main`, builds that client on a GitHub-hosted runner (`windows-latest` for
Windows, with `build-windows.ps1 -SelfContained`; `macos-latest` for macOS, with
`make-app.sh`) and runs its `--selftest`; a failing self-test fails the job. The
`--selftest` checks are offline: the SRP sign-in arithmetic against known
answers, token refresh scheduling and failure classification, how the tokens
are offered to the transcriber (and when the query string is used instead), log
redaction, meeting ids, the meeting consent step and continuing a meeting. They do not capture audio or
screen, and the runners grant no microphone or screen recording permission, so
capture still needs a person on a real machine.

The job uploads the build it made as an artifact, kept for 7 days, for manual
testing: on the workflow run's page, under **Artifacts**,
`lma-capture-client-windows-x64` or `lma-capture-client-macos-arm64`. Neither is
the download a stack serves, so neither knows a stack. The Windows build carries
the sample `lma-config.json` from the source tree beside the `.exe`: replace it
with the one from a stack's own Windows download. The macOS build has none:
start it with `LMACaptureClient.app/Contents/MacOS/LMACaptureClient --gui
--config /path/to/lma-config.json`, using the file from a stack's macOS
download. The macOS build has an ad-hoc signature only and is not notarized, so
remove the quarantine attribute after unzipping (`xattr -dr
com.apple.quarantine LMACaptureClient.app`), and it runs on Apple silicon only.

## See also

- [Meeting Sources overview](meeting-sources.md) — compare all capture options
- [Chrome Extension](browser-extension.md)
- [Virtual Participant](virtual-participant.md)
