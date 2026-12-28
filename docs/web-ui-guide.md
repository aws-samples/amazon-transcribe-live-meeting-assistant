---
title: "Web UI Guide"
deployment: [cloud, local]
---

# Web UI Guide

## Table of Contents

- [Overview](#overview)
- [Navigation](#navigation)
- [Meeting List / Dashboard](#meeting-list--dashboard)
- [Manual Action Alerts](#manual-action-alerts)
- [Virtual Participant Pages](#virtual-participant-pages)
- [Meeting Detail Page](#meeting-detail-page)
- [Sentiment Analysis](#sentiment-analysis)
- [Transcript Downloads](#transcript-downloads)
- [Meeting Sharing](#meeting-sharing)
- [Meeting Deletion](#meeting-deletion)
- [Live Translation](#live-translation)
- [Admin Configuration Pages](#admin-configuration-pages)
- [Deployment Info](#deployment-info)

## Overview

The LMA web UI is a React application hosted on Amazon S3 and served via Amazon CloudFront. Authentication is handled by Amazon Cognito, which manages user sign-up, sign-in, and access control. The UI provides real-time meeting transcription, an AI-powered chat assistant, meeting management, and administrative configuration.

## Navigation

**Skip to main content** is the first thing the keyboard reaches on every page
(press **Tab** once): it moves the focus past the top navigation and the
sidebar to the page's content.

**Light, dark or the browser's setting.** The page follows the browser's light
or dark preference. **Theme** in the user menu at the top right chooses
**Light**, **Dark** or **System** (the browser's preference, followed as it
changes); the choice is remembered for you in this browser. The meeting
assistant chat follows the page.

A meeting's page (`#/calls/<Meeting ID>`, and a Participant's
`#/shared-meetings/<Meeting ID>`) opens with the sidebar closed, so that on a
laptop the width goes to the transcript and the Live panel. Open it with the
menu button at the top left; whether it is open on meeting pages is then
remembered for you in this browser, separately from the other pages.

The left sidebar organizes the application into the following sections:

### Sources
- **Virtual Participant** — Join meetings via a virtual participant bot
- **Stream Audio/Video (from Mic+Browser)** — Stream audio directly to LMA from any Chrome tab (meetings, softphones, YouTube, audio/video playback), optionally with the shared screen as video. **Continue an existing meeting…** streams into a meeting that already exists, even one shown as Done, as a further session on its transcript (see [Continue an existing meeting](stream-audio.md#continue-an-existing-meeting))
- **Chrome Extension** — Information, download, and install instructions for the LMA Chrome browser extension (see [Browser Extension](browser-extension.md))

### Meetings
- **Meeting List** — View and manage all accessible meetings
- **Meetings Query Tool** — Advanced search and filtering across meetings

### My consents
- **My consents** — Every role's own consents given before meetings, and withdrawing them (see [Consent given in advance](meeting-consent.md#consent-given-in-advance)). An Admin also has a switch in its header, **My consents | All consents (admin)**: the **All consents** view lists, filters and exports everyone's consents given in advance, withdraws one on a person's behalf, and permanently deletes a person's consent records (`/#/consents?view=all`; see [Administering consents given in advance](meeting-consent.md#administering-consents-given-in-advance))

### A Participant's navigation
A [Participant](user-based-access-control.md#participant) sees none of the sections above. Their navigation has four entries, or three where voice enrollment is off:
- **Home** — What the Participant's account is for
- **Shared meetings** — The meetings shared with them, each opening the [Meeting Detail Page](#meeting-detail-page) read-only (a link to a meeting's own page, `#/calls/<Meeting ID>`, opens this page of it, `#/shared-meetings/<Meeting ID>`): the header, the Summary, Transcript (with Auto-scroll and, once the meeting has ended, the player) and Details tabs, and the meeting assistant panel beside them, without the owner's panels and controls (see [The shared meeting's page](user-based-access-control.md#the-shared-meetings-page))
- **My consents** — The consents they gave before meetings, and withdrawing them (see [Consent given in advance](meeting-consent.md#consent-given-in-advance))
- **Voice enrollment** — Enrolling their own voice, and deleting it (see [Voice Enrollment](voice-enrollment.md)); listed, as **Enroll My Voice** is for the other roles, only when `EnableVoiceEnrollment` is `true`

Their pages have the same frame as every other page: this navigation, the breadcrumbs, the notifications and the help panel at the right.

### Troubleshooting (admin only)
- **Troubleshooting** — Ask the AI troubleshooting agent why something in the deployment failed; it reads the deployment's logs, Virtual Participant records and stack parameters and answers with a root cause and its evidence (see [AI Troubleshooting Agent](troubleshooting-agent.md#the-troubleshooting-page))

### Configuration (admin only)
- **View / Edit Configuration** — The configuration profiles, and every runtime setting of the one open in one place: summary prompts, chat buttons, Nova Sonic, transcription engine, meeting cost prices and more, with each profile's saved revisions to view, compare, label and restore (see [Configuration Guide](configuration-guide.md))
- **MCP Servers** — Install and manage MCP server integrations
- **User Management** — Create and delete LMA users (see [User Management](user-management.md))

### Deployment Info
- Stack name, build date, and version information

## Meeting List / Dashboard

The meeting list provides a searchable dashboard of all meetings you have access to.

- **Columns**: Meeting Topic, Date/Time, Duration, Status, Owner, Shared With
- **Status indicators**: In Progress, Ended
- **Multi-select**: Check multiple meetings for batch operations (share, delete)
- **Configurable time range**: Use the **Load** dropdown to choose a preset window (2 hrs, 4 hrs, 8 hrs, 1 day, 2 days, 1 week, 2 weeks, 30 days) or pick **Custom…** to open a modal with explicit Start date + Start time (UTC) + End date + End time (UTC) inputs (±365-day window). The selected range is persisted in `localStorage` and the list header shows both the number of loaded meetings and the RBAC-filtered server-side total (e.g. `42 loaded of 127` or `500+` when the count is truncated). The meeting list is served by a DynamoDB GSI (`TypeDateIndex`) and a Lambda resolver that paginates a single date-range query, so performance scales to thousands of meetings without scans.

Use the search bar to filter meetings by topic or other attributes.

## Manual Action Alerts

A **persistent Flashbar**, shown below the top navigation bar on every page that has one and kept in view as the page scrolls, surfaces any of your Virtual Participants currently in the `MANUAL_ACTION_REQUIRED` state — a CAPTCHA, 2FA prompt, SSO redirect, unknown consent dialog, or other Zoom verification step that needs human input. Each alert links directly to the affected meeting detail page where you can open the live VNC viewer and complete the challenge.

- Alerts arrive in real time through a realtime WebSocket subscription, with a one-time backfill on page load so anything fired while the tab was closed still shows up.
- Each alert is **dismissible** — dismissed alerts are remembered in `localStorage` (per VP id) so they don't reappear on every refresh after you've dealt with them.
- If you grant the **browser notification permission** in the LMA UI, you also get a desktop notification + audio chime when a new MANUAL_ACTION fires — useful when you're tabbed-away or in another window. Most browsers prompt for this permission on first sign-in; deny and it falls back to in-page alerts only.

See [Troubleshooting › VP Stuck at MANUAL_ACTION_REQUIRED](troubleshooting.md#vp-stuck-at-manual_action_required) for how to resolve specific challenge types.

## Virtual Participant Pages

The Virtual Participant section of the UI has two views.

### Virtual Participant List

The **Virtual Participants** sidebar entry opens a list of your in-flight and recent VPs, with status, owner, meeting platform, and meeting name. New VPs appear in the list **without a page refresh** — the list subscribes to `onCreateVirtualParticipant` GraphQL events. Those events, like the list itself, show a VP to its owner, the users it is shared with, and Admins.

### Create Virtual Participant modal

The **Create Virtual Participant** button opens a modal where you enter meeting details and launch the VP. When **Zoom** is selected as the platform, the modal includes a **Zoom account** card:

- ✅ **Signed in as user@example.com — [Update] [Remove]** — your stored Zoom credentials are present. Tick **"Sign in with my stored Zoom account when joining this meeting"** to use them; the VP signs in to Zoom before navigating to the meeting URL.
- ⚠ **Not configured. The VP will join as a guest. [Add Zoom credentials]** — no credentials stored. Click to open a sub-modal with username + password fields. Credentials are stored in AWS Secrets Manager scoped to your Cognito sub; the plaintext password is never returned to the UI.

For the full sign-in flow, join-reliability notes, and operational caveats, see [Zoom Sign-in & Join Reliability](zoom-credentials-and-join-reliability.md).

The modal has a **Meeting playbook** choice: the configuration profile's default, no playbook, or a [meeting playbook](meeting-playbooks.md), which sets the meeting up with whiteboards, live guidance checks and chat quick actions when it starts. A playbook the meeting name or agenda suggests is shown with the reason and **Use it**; it is never chosen by itself. **What … does** lists what the chosen one makes and turns on, and its estimated cost.

The modal also has an optional **Agenda** field, one item per line. **Paste Meeting Invitation** fills it from the invitation when the invitation lists an agenda. The agenda is stored with the VP and placed on the meeting record when the meeting starts, for meetings started now and scheduled ones alike. See [Meeting Agenda](meeting-agenda.md).

### Virtual Participant detail page

Click a VP from the list to open its detail page. The page shows:

- **Connection details** — platform, meeting ID, duration, status (with the granular status lifecycle described in [Virtual Participant › Status Lifecycle](virtual-participant.md#status-lifecycle)).
- **Action banner** above the VNC viewer when the VP is in `MANUAL_ACTION_REQUIRED` — describes what challenge needs solving (CAPTCHA, 2FA, SSO, etc.).
- **Live Virtual Participant View** — embedded noVNC viewer of the VP's Chrome window. Toggle **View Only** off to interact with the VP's browser (type a 2FA code, solve a CAPTCHA, click through SSO).
- **Troubleshooting** card — when a VP fails, the human-readable `errorMessage` written by the VP backend is displayed here, along with common solutions for that error class.
- **Status history** with timestamps for each state transition.
- **Diagnose** in the page header — runs the AI troubleshooting agent's diagnosis of this Virtual Participant: whether it joined, and if it failed or ended early, why. Shown to Admins only; see [AI Troubleshooting Agent › The Diagnose button](troubleshooting-agent.md#the-diagnose-button).
- **Join again** in the **Actions** section — shown to the VP's owner and Admins. Opens the Create Virtual Participant modal, titled **Join again** and filled in from this VP, with a choice at the top: **Continue meeting** sends the same VP back in and adds to the same LMA meeting (a rejoin; joins now, with the VP's saved settings), and **Start a new meeting** starts a new VP and a new meeting. Continue is the default when the meeting can still be continued; otherwise it is greyed out with the reason. Editing the platform or meeting ID switches to a new meeting. The saved meeting password is used without being entered again. See [Virtual Participant › Join again](virtual-participant.md#join-again).

## Meeting Detail Page

Clicking a meeting from the list opens the meeting detail page: a compact
header with what the meeting was, and its tabs under it: **Summary**,
**Transcript**, **Live** (running the meeting: its playbook, live guidance and
whiteboards), **Screen share** for a meeting whose shared screen was captured,
and **Details**. The selected tab is
part of the page's address (`#/calls/<Meeting ID>?tab=summary`), so a link or
a reload opens the same tab. A link without one opens a live meeting on its
**Transcript** tab, which is where it is followed, and an ended meeting on its
**Summary** tab, which is what a visit afterwards is mostly for; a meeting that
ends while its page is open stays on the tab shown. A Participant's page of a
meeting does the same. A
link saved when the **Summary** tab was called **Overview** (`?tab=overview`)
still opens it, and `?tab=whiteboards` also opens the **Live** tab. A Participant's page has no **Live**
tab; a link to it opens the default tab there.
Switching tabs keeps each tab as it was, including a summary or agenda being
edited and the transcript's translation and scroll position. The **Live
panel** (the meeting's guidance, its status and the meeting assistant) is beside
the tabs, on every tab; see [The Live panel](#the-live-panel).

### Meeting header

- **Title** — the meeting's name, without the date and time its source added to
  the Meeting ID (for example `Weekly sync` for
  `Weekly sync-2026-11-03-14-05-09-123`). The full Meeting ID is in the title's
  tooltip, the copy button beside it copies it, and the **Details** tab shows it.
  A Meeting ID without a recognised date and time is shown as it is.
- **Status, start time and duration** — the start time is shown in your own time
  zone, with the stored UTC value in its tooltip. The duration is the longer of
  the meeting's stored duration and the time the loaded transcript reaches (see
  [Duration](#duration)).
- **Platform** — when a Virtual Participant joined the meeting, the platform it
  joined (Zoom, Microsoft Teams, Amazon Chime, Webex).
- **Consent** — the consent setting that applied to the meeting and where it
  stands, such as *Consent Opt-in · granted*, or *Consent enforcement off* when
  consent was off (or never started) for it. Selecting it opens the consent
  record, or the consent setting, on the **Details** tab. The consent setting
  and the estimated cost keep their place in this line from the moment the page
  opens, so the line does not move or wrap again when they arrive. While a meeting with
  consent in notify or opt-in mode is live and recording and transcription are
  withheld, a warning above the tabs says that transcription is paused until
  consent is recorded, or that a participant objected, once the meeting has run
  for 30 seconds (the time a notice normally takes to be posted and answered);
  **Show the consent record** opens the record.
- **Transcription paused** — while a live meeting's transcription is paused
  because someone typed `LMA pause` to its Virtual Participant in the meeting
  chat, a warning above the tabs says so, since when and, when the platform's
  chat shows the sender, by whom, and that typing `LMA start` in the meeting
  chat resumes it. It goes when transcription resumes or the meeting ends. A
  meeting paused for consent as well shows both warnings. See
  [In-meeting Chat Commands](virtual-participant.md#in-meeting-chat-commands).
- **Owner** and **Speakers** — the people heard in the meeting, by the names
  the transcript shows for them: a name shown as
  [one person](transcription-and-translation.md#one-person-or-several-people)
  is listed once however many voices it has, and a name shown as several
  people is listed once per voice (`ConfRm_1 · Voice 1`, or the name given to
  that voice). The list follows a renamed voice or a changed choice at once.
  Selecting a speaker opens that speaker's voice in the Speakers panel on the
  **Details** tab, with its name field ready for typing; **Name speakers** opens
  the panel itself.
- **Est. cost** — the meeting's estimated cost. Select it to see the itemised
  estimate; see [Meeting Cost Estimate](meeting-cost-estimate.md).
- **Live panel** — opens and closes [the Live panel](#the-live-panel). A dot
  on the button means guidance arrived, or an answer finished, while the panel
  was closed. On a Participant's page the button is **Assistant** and opens the
  meeting assistant alone, when the deployment has it enabled.
- **Share**, **Download** and the **⋮** menu — **Share** is offered to the
  meeting's owner and Admins, who are the ones the server lets share it; a user
  it is shared with gets **Download** and the **⋮** menu without **Delete
  meeting**. The **⋮** menu has **Copy link to this meeting**, which copies the
  address of the meeting's page (a Participant who opens it is taken to their
  own page of the meeting), and, for the owner and Admins, **Delete meeting**.
  **Download** is the one place a
  meeting is taken away from. Its groups open to the side:
  - **Summary** and, once the meeting has ended, **Transcript**, each as **Word
    (.docx)**, **PDF (.pdf)**, **Web page (.html)**, **Markdown (.md)** and
    **Plain text (.txt)**, the transcript also as **Excel (.xlsx)**, and each
    copied to the clipboard as Markdown (**Copy to clipboard (Markdown)**; the
    header confirms the copy). The transcript's entries are disabled, with the
    reason, once the Retention settings have deleted it.
  - **Recordings** — the **Audio** and **Video** recordings, one entry per
    session for a meeting the Virtual Participant joined again
    ([Join again](virtual-participant.md#join-again)). Each opens through a link the server issues when it is chosen, as
    **Open file** on the **Details** tab does.
  - **Screen share** — **Slides (PDF)**, the deck **Export slides (PDF)** on the
    **Screen share** tab prints, and **Key frames (.zip)**, every key frame's
    picture.
  - **Whiteboards (PDF)** — every whiteboard of the meeting as one PDF file,
    built in the browser; see
    [Meeting Whiteboards › As a PDF](meeting-whiteboards.md#as-a-pdf).
  - **Chat attachments** — each stored attachment, read again for a fresh link
    and saved rather than opened, and **All attachments (.zip)**.
  - **Meeting pack (PDF files)…** — the Summary, Slides and Whiteboards PDFs
    together, as one .zip or as separate files; see
    [Meeting pack and Email participants](#meeting-pack-and-email-participants).
  - **Email participants…** — the same dialog, which prepares an email to the
    addresses on the meeting's
    [participant list](virtual-participant.md#participant-list), with those PDF
    files attached and the summary as its text; see
    [Meeting pack and Email participants](#meeting-pack-and-email-participants).
    It is disabled, with the reason, until the meeting has a summary.
  - **Meeting export (.json)** — the [meeting export](meeting-export.md), one
    structured record of the meeting, prepared on the server like the archives
    and offered as a link valid for ten minutes.
  - **Everything (.zip)** — see [Everything as one archive](#everything-as-one-archive).

  An entry with nothing behind it is disabled, and says why. See
  [Transcript Downloads](#transcript-downloads). **Delete
  meeting** is in the **⋮** menu. Share and Delete open the same dialogs as on the
  meeting list; on the meeting's page the Share dialog closes once the meeting is
  shared, and the header says what the share did for a few seconds.
- **Diagnose** — runs the AI troubleshooting agent's diagnosis of this meeting:
  whether it was captured and transcribed from start to end, and if anything
  failed, why. Shown to Admins only; see
  [AI Troubleshooting Agent › The Diagnose button](troubleshooting-agent.md#the-diagnose-button).

#### Duration

The stored duration (`TotalConversationDurationMillis`) is written as transcript
segments are processed. For meetings recorded with this version or later it is
the latest end time of all the meeting's final speech segments, and the meeting
list, the summary download and the MCP tools read it. Meetings recorded with an
earlier version keep the value they were stored with, which is the end time of
whichever final segment was written last rather than the latest one, and can be
shorter than the meeting.

So that those older meetings also read correctly, the page shows the longer of
the stored value and the end of the last final transcript segment it has loaded;
when the two differ, the **Details** tab gives the stored value as well. Both are
measured on the transcript's clock, from when transcription started, so a
recording that began before transcription can be longer than either.

### Summary tab

- **Meeting Summary** — the summary from the configured prompt templates, with
  **Regenerate** and **Edit**; its downloads are in the header's **Download**
  menu. Each section of the summary (**SUMMARY**, **DETAILS**, **ACTIONS**,
  **SCREEN SHARE SUMMARY** and so on, one per prompt template) opens and closes
  on its own. The sections are listed in the
  [reading order](#summary-section-order) the downloads use. A line of links above them opens a section and moves to it, with
  **Expand all** and **Collapse all** beside it; after the summary's own, the
  line links the tab's other sections that the meeting has (**Chapters**,
  **Agenda**, **Meeting context**, **Checklist** and **Meeting Sentiment
  Analysis**), in the order they appear on the page. **SUMMARY** starts open and the
  others closed; the sections you open or close are remembered in your browser,
  by section name, for every meeting. A summary edited by hand is split into
  sections at its headings (a Markdown heading, or a bold line in capitals such
  as `**ACTIONS**`).
- **Pictures of the shared screen** — the key frames named in the **SCREEN SHARE
  SUMMARY** section (**SLIDES PRESENTED** in a summary written by a 0.4.0
  pre-release) are shown as their thumbnails, read only once the section is
  opened. Selecting one opens the **Screen share** tab at that frame (or, for a
  meeting whose frames have not loaded on the strip, the full-size picture); a
  frame that can no longer be read shows as its caption. The **CHAPTERS**
  section is shown once, as the **Chapters** list beside the summary, and the
  **AGENDA COVERAGE** section under the agenda it describes. Every download and
  copy of the summary still includes every section, these two and any custom
  section among them. See
  [Transcript Summarization](transcript-summarization.md).
- **Chapters** — the meeting's chapters; selecting one opens the **Transcript**
  tab at its time and, after the meeting, plays the recording from there in the
  [player](#the-recording-player). See
  [Meeting Video and Key Frames](meeting-video.md#chapters).
- **Agenda** — the meeting's agenda, who last changed it, and its coverage. A
  meeting without an agenda shows one line with **Derive agenda** and **Add
  agenda** for those who can change it. The agenda is also at the top of the
  **Transcript** tab. See [Meeting Agenda](meeting-agenda.md).
- **Sentiment** charts, when sentiment analysis is enabled; see
  [Sentiment Analysis](#sentiment-analysis).

### Transcript tab

The tab a meeting opens on. Real-time transcription displayed with:
- **Agenda and Checklist**, at the top of the tab. While the meeting is live they
  are folded into one line, so the newest transcript lines stay in view on a
  laptop: each part gives its progress and what comes next (*Agenda · 4 items ·
  1. Sprint goal*, or *2 of 4 covered · Next: Risks* once the summary's coverage
  pairs a line with each item; *Checklist · 1 of 3 covered · Next: Every story
  has an owner*, the next being the first open or partly covered **must** item,
  else the first open or partly covered one). Clicking a part opens it in full in its place, with
  its **Edit** controls, and folding the full section puts the part back. Which
  of the two you keep open is remembered for you in this browser. A live meeting
  without an agenda or checklist shows its part, with **Add an agenda** or **Add
  a checklist**, to those who can change it. Once the meeting has ended they are
  no longer on the Transcript tab: the agenda, with its coverage (*Covered*,
  *Partly covered*, *Not covered*) once the summary has been written, and the
  checklist are on the **Summary** tab. A Participant's page has the agenda only. See
  [The agenda on the Transcript tab](meeting-agenda.md#the-agenda-on-the-transcript-tab)
- Speaker names and timestamps for each segment; select a name to rename that
  voice (see [Naming the voices](transcription-and-translation.md#naming-the-voices))
- In a meeting where more than one language was identified (by Amazon
  Transcribe, or by the ASR MicroVM engine from each row's text), a
  short language code beside each segment's time (**EN**, **ES**, or the full
  code such as **EN-GB** when two of the languages share one), whose tooltip
  names the language, *Spanish (United States)*. A meeting in one language shows
  none. See [Detected languages](transcription-and-translation.md#detected-languages)
- Sentiment indicators per segment
- Color-coded entries by channel for easy visual distinction between speakers
- **Auto-scroll**: while the meeting runs it keeps the newest segment in view;
  after the meeting, with a recording, it keeps the segment being played in
  view. Scrolling away pauses it, and **Resume** returns to the newest segment
  or to the one being played
- **Translate**, with the language chosen beside it; see
  [Live Translation](#live-translation). **Auto-scroll** and **Translate** are at
  the right of the search, in the toolbar's first row, so the lines have more of
  the window
- **Search the transcript** and the speaker filter; see
  [Searching and filtering](#searching-and-filtering)
- Messages typed in the meeting chat, where a Virtual Participant added them;
  see [Meeting chat messages](#meeting-chat-messages)

The transcript keeps its own scroll area, which reaches from where it starts on
the page to the foot of the window (never less than 200 pixels tall), so
following a live meeting keeps the newest segment in view without scrolling the
page, at 1280x800 as on a large screen, while you can still scroll back. It is
measured again when the window, or what lies above it (the header, the agenda
opened in full), changes size.

#### The recording player

Once a meeting has ended and its recording has been stored, a player sits above
the transcript. It plays the video recording when the meeting has one (the video
file carries the meeting's audio as well) and otherwise the audio recording; a
meeting with both has a **Video** / **Audio only** switch, which keeps the
place. When the browser cannot decode a video recording, which happens with
some screen recordings made by the browser extension in Chrome on macOS, the
player switches to that capture session's audio recording at the same place,
playing if the video was, and says *"The video could not be played, so the audio
recording is playing instead."* **Video** can still be chosen again. A video
with no audio recording beside it says the recording could not be loaded.
During a live meeting there is no player, because neither recording
exists until the meeting ends. The player stays at the top of the window when
the page is scrolled.

The player, **Open file** on the **Details** tab and the recording entries of
the **Download** menu play and download each recording through a link the
server issues after checking that you can open the meeting. A link lasts 15
minutes; when it lapses during playback the player asks for a new one and
carries on from the same place. A browser tab that had the web UI open before a
stack update cannot play recordings until it is reloaded. See
[Recording Playback](user-based-access-control.md#recording-playback).

- **Controls** — play/pause, the time, the seek bar, the speed (0.75x to 2x),
  mute and, for video, full screen. Each has an accessible name, and the seek
  bar is a slider that the keyboard moves.
- **Chapters and screen shares on the seek bar** — the seek bar carries two
  kinds of mark. Each of the meeting's [chapters](meeting-video.md#chapters)
  (from the summary's **CHAPTERS** section) is a dark vertical bar, and each
  [key frame](meeting-video.md) of the shared screen that the **Screen share**
  tab shows is a small pink dot. Hovering over or focusing a mark shows its time
  and what it is — *Chapter: Budget review*, or *Screen share: Q3 plan* (just
  *Screen share* for a frame without a title) — and selecting it plays from
  there. A legend under the bar names the two kinds and how many of each there
  are, for example *2 chapters* and *5 screen shares*. The two counts usually
  differ: a chapter is a change of topic, chosen by the model writing the
  summary, and a screen share is a change of what was on screen, so one chapter
  can span several slides and a chapter can begin with no change of slide. The
  dots are the frames the **Screen share** tab counts, so repeated frames and
  camera frames are not marked, and with more than a hundred frames only the
  ones loaded so far are. The chapter being played is named under the bar.
- **The transcript follows the recording** — the segment being heard is
  highlighted, and kept in view while **Auto-scroll** is on. Scrolling the
  transcript while it plays stops it following (a notice says so, with
  **Resume**); playing from a segment, a chapter or the seek bar follows again.
- **Playing from a segment** — after the meeting, each segment's time is a link:
  selecting it plays the recording from the start of that segment. Only the
  time is a link, so the segment's text can still be selected and copied and its
  speaker renamed.
- **Keyboard** — with the Transcript tab open and the focus not in a text field,
  **Space** plays or pauses and **Left** / **Right** move 5 seconds. Space is
  left to a focused button or link, which it presses, and the arrows to a
  focused slider.
- **Only one thing plays** — opening another tab pauses the player. The
  **Details** tab has no player of its own: its recordings have **Play**, which
  opens this tab and plays, and **Open file**.

From the other tabs, a time selected moves the player as well as the
transcript:

| Selected | Tab shown | Player |
|---|---|---|
| A chapter in the Overview's **Chapters** list | Transcript | plays from the chapter |
| A thumbnail on **Screen share** | stays on Screen share | moves to the frame, paused |
| **Show in transcript** on Screen share | Transcript | moves to the frame, paused |
| **Play recording from here** on Screen share | Transcript | plays from the frame |
| A key-frame link in the summary's **SCREEN SHARE SUMMARY** | Screen share, at the frame | moves to the frame, paused |

The ones that only move the player are for looking at something rather than
listening to it; the player is then ready at that point when the Transcript tab
is opened.

##### A meeting continued in more than one session

A meeting that was continued, by a Virtual Participant's
[Continue meeting](virtual-participant.md#rejoin), is captured in more than one
*session*. The transcript holds every session on
one timeline, each after the one before, while each session is recorded in a
file of its own that starts at 0:00. The player plays one session's recording
at a time, at that session's place on the transcript's timeline:

- **Session selector** — beside the other controls, *Session 1 (from 0:00)*,
  *Session 2 (from 5:17)* and so on, one per session that has a recording, with
  where each starts on the transcript. Choosing one plays that session's
  recording from its start. A meeting captured in one session has no selector,
  and its player works as described above.
- **Playing from a segment, a chapter or a key frame** — plays the recording
  of the session the time falls in, from that time less the session's start.
- **Playing on** — when a session's recording ends, the next session's starts
  playing.
- **The transcript follows the recording** — the segment highlighted is the
  one being heard, on the transcript's timeline, in whichever session is
  playing.
- **The seek bar** — is the playing session's recording, so it carries the
  chapters and screen shares within that session.
- **Details tab** — lists each session's recordings (*Audio recording, Session
  2 (from 5:17)*), each with **Play**, which plays it from its session's start,
  and **Open file**.

A session with no recording (the Virtual Participant was not admitted, or the
recording failed) is left out, and the session before it plays on into the one
after. Each session's video is lined up with the transcript on its own key
frames, as below.

##### Lining the recording up with the transcript

Transcript times are on the transcript's clock, which starts when transcription
of the meeting starts; a recording has its own, from the start of its file. The
player converts between them:

| Source | Audio recording | Video recording |
|---|---|---|
| Virtual Participant | Starts with transcription: the same clock. A pause (`LMA pause`) is kept in it as silence, because the transcript's clock runs on through a pause too | Starts before the Virtual Participant is admitted, so it is ahead of the transcript by the time spent joining and in the lobby, and by more after each reconnection of its transcription (the video records through the gap; the transcript and the audio recording skip it). Lined up from the key frames, as below |
| Stream Audio/Video | Starts with transcription. When the page reconnects within the 60 seconds the transcriber holds a dropped meeting, the recording and the transcript continue together; audio the page could not send meanwhile is missing from both (the page buffers about the last 3 seconds of an outage and sends them after reconnecting) | With **Also record screen video** on, its file is built with the audio recording as its sound and the video placed against it, from the offset the page reports between the start of the audio (or, in opt-in, the consent grant) and the start of the video, so it starts on the same clock. The page keeps recording through a dropped video connection and sends what it recorded after reconnecting (up to about two minutes), so after a reconnect of the audio connection the video and its key frames can be ahead of the audio and the transcript by the audio that was lost |
| The browser extension | Starts with transcription | None |
| Desktop Capture App | Starts with transcription. When the app reconnects within the 60 seconds the transcriber holds a dropped meeting, the recording and the transcript continue together. Audio the app could not send meanwhile is missing from both (the app buffers about the last 3 seconds of an outage and sends them after reconnecting) | Its file is built with the audio recording as its sound and the video placed against it, so it starts on the same clock. The app keeps recording video through a dropped connection and sends it after reconnecting, so after a reconnect the video, and the transcript times of its key frames, are ahead of the audio and the transcript by the audio that was lost. Key frames from a video stream the app restarted afresh are placed at the audio received so far, which is on the transcript's clock |
| Upload Audio | The uploaded file itself, which is what was transcribed | None |

Each [key frame](meeting-video.md) records both its time in the transcript and
its place in the video recording, so the player lines the video up using the key
frame nearest before each time; this follows a Virtual Participant's video
across its pauses as well. A Virtual Participant meeting whose video has no key
frames therefore starts on the audio recording, which lines up with the
transcript: the player says why, and so does the video recording on the
**Details** tab. **Video** still plays the video, as if it started with
transcription, which plays each point earlier in the meeting than the
transcript line it was started from, by the time the Virtual Participant took
to join. The choice is made once the key frames have loaded, so the player can
change to the audio a moment after the page opens. The video of any other
source has no such offset and plays without key frames. A video stored without sound (when a
Virtual Participant's audio was not ready as its recording started, or when the
desktop app's video could not be combined with the audio) plays silently, and
**Audio only** plays the sound. With more than a hundred key frames, only the
ones loaded so far (the first hundred, more as the Screen share strip is
scrolled) are used. Small differences are expected where the transcription
engine places a word a little early or late. A Desktop Capture App meeting
whose connection dropped for longer than the transcriber holds it (60 seconds),
or that reconnected to a different transcriber task, has a second transcript
session that starts again from zero; see
[Reconnection](websocket-streaming-api.md#reconnection).

#### Meeting chat messages

When a Virtual Participant adds the meeting chat to the transcript (see
[Meeting Chat in the Transcript](virtual-participant.md#meeting-chat-in-the-transcript)),
each message is its own line among the speech, at the time the VP read it. It
is set apart from what was said by a chat icon, a tinted background, and the
label *Alice · chat* in place of a speaker's name. Two messages in a row from
one sender are never joined into one line, as two spoken segments can be.

A message is shown exactly as it was typed, line breaks included. Nothing in it
is formatted: `**bold**` stays as typed, and HTML is shown as text. Each web
address in it (one starting `http://`, `https://` or `www.`) is shown as code
with a copy button beside it, and is never a link the page follows; copy it and
paste it where you choose. Other kinds of address, such as `javascript:` or
`data:`, are left as plain text.

The sender is the name the meeting's chat showed, or *Unknown sender*. Naming a
voice does not rename a chat sender, and a chat sender is not offered as a
speaker to name. Chat messages have no sentiment and are left out of the
sentiment charts.

When the Virtual Participant also stored the message's attachments (see
[Chat Attachments](virtual-participant.md#chat-attachments)), each is shown
under the message: an image as a thumbnail, a file as a file chip with its
size, each with its AI title and summary. Clicking one downloads it. An
attachment that was not stored is shown by name, with the reason.

With a recording, a chat message's time plays the recording from there, as a
spoken line's does. The highlight and the scrolling that follow the recording
pass over chat messages, since they were typed rather than heard.

#### Searching and filtering

- **Search the transcript** marks every segment that holds all the words typed,
  in any order, ignoring case and accents (the same rule as the search of the
  shared screen's text), and highlights the words. The first match is shown at
  once; **Enter** or **Next match** moves to the next, **Shift+Enter** or
  **Previous match** to the previous, and the count shows which match is shown.
  Moving between matches while the recording plays stops the transcript
  following it, as scrolling does. Matches are
  marked rather than the other segments hidden, so each is read with what was
  said around it. The search reads the segments as transcribed, not their
  translations.
  Chat messages are searched too, and their matching words highlighted. The
  search reads only the lines shown, so with **Speech only** or **Chat only**
  (below) it finds matches in the speech or in the chat alone.
- **Speakers** — one multiselect on the toolbar's second row, under the search, which shows **All speakers**
  until you choose some. Choosing speakers shows only their segments (and hides
  the assistant's answers); **All** beside it, or clearing the choice, shows
  everything again. The search works within the speakers chosen.
- **Names** — beside the filter, for those who can name the meeting's speakers,
  and wherever speaker separation gave a name voice labels: opens a row under
  the toolbar with each speaker's name, grouped by the name the meeting platform
  showed, for naming them in place (below). **Names** again closes it.
- **One person or several people** — in the **Names** row the names are grouped by the name the
  meeting platform showed, and a name that speaker separation gave a voice
  label to (one is enough) has a small icon toggle beside it: a person icon while the name is
  shown as one person, a group icon while it is shown as several people.
  Clicking it switches to the other. Its tooltip, on hover or keyboard focus,
  says which mode the name is in, why, and what a click does. **One person** shows every line under
  the name alone (`Bob Strahan`, not `Bob Strahan (spk_0)` and `(spk_1)`);
  **Several people** gives each voice a chip of its own — `ConfRm_1 · Voice 1`,
  `Voice 2` — with a pencil to name that voice in place, which renames every line
  it spoke. The field opens empty, with *ConfRm_1 · Voice 1* as its placeholder;
  **Enter** or moving away saves the name, **Escape** cancels, and clearing a
  name goes back to *Voice N*; **More options** opens the speaker's dialog. The
  same toggle is beside the name in the Speakers panel. LMA picks a default for
  each name — several people for a
  room or a room device, or when its voices were given different names, and one
  person otherwise, however many voices it has — so the toggle is only needed
  where that guess is wrong; see
  [One person or several people](transcription-and-translation.md#one-person-or-several-people).
  The choice is saved with the meeting and applies to the downloads, the summary
  and the Meeting Assistant too. It can be changed by the same people who can
  name speakers.
- **Naming a speaker from the Names row** — for those who can name the meeting's
  speakers (its owner, an Admin, and anyone it is shared with), the pencil
  beside a name opens that speaker's dialog: give the voice a name (which
  renames every segment it spoke, earlier ones included), say it is the **Same
  person as** another voice on its channel, or **Separate** a voice combined
  into it. **Same person as** lists the other speakers by the names the
  transcript shows, once each. When two separate voices are shown under one
  name (two voices both named *Bob* without being combined, say), it can
  combine them into one person; the voices of a name shown as one person are
  already one speaker, so it does not offer that for them. It writes the same names as the **Speakers** panel on the
  **Details** tab, which remains the place to paste an attendee list, confirm
  or reject a suggested name, or lock a name.
- **Speech and chat / Speech only / Chat only** — shown after the speaker
  filter when the transcript holds meeting chat messages, and chooses which
  lines are shown:
  - **Speech and chat** (the default) shows every line.
  - **Speech only** hides every chat message and shows everything else.
  - **Chat only** shows the chat messages alone, in time order, each with its
    sender, time, attachments and copyable links as in the full transcript.
    The spoken lines and the assistant's answers are hidden.

  The view works on its own, whichever speakers are chosen: with a speaker
  chosen and **Speech and chat**, the transcript shows that speaker's segments
  and all the chat. In **Chat only** there is no speaker filter (the names can
  still be edited from the **Names** row), and the speakers chosen before apply
  again on switching back. The search finds matches only
  in the lines the view shows. The choice lasts while the meeting page is
  open; it is not saved, so the page opens on **Speech and chat**. The
  downloads in the page header's **Download** menu always hold the whole
  transcript, chat included, whichever view is chosen.

During a live meeting with a Virtual Participant, the VP's **live view** (a
real-time VNC viewer of the VP's browser) appears at the top of this tab when it
is opened from the Live panel's settings menu (**Open VP Live View**) or by
the assistant. Opening it from another tab switches to this one. You can see and
control what the VP sees in the meeting.

### Live tab

Running the meeting, from the top. Not on a Participant's page.

- **Meeting playbook** — which [meeting playbook](meeting-playbooks.md) the
  meeting runs, what it set up (its whiteboards, the live guidance checks and
  the quick actions in the assistant chat) and when, with any note on what it
  could not apply. For the meeting's owner and Admins, **Choose a playbook** (or
  **Change**) lists the playbooks with the suggested ones marked, what each
  makes, turns on and may cost, and applies one; **Remove** takes it off. With no
  playbook, a playbook the meeting's name or agenda suggests is shown with
  **Review**. A user the meeting is shared with sees it read-only.
- **Live guidance** — the switch that turns [live guidance](live-guidance.md) on
  or off for the meeting while it is in progress, **Mute it for me on this
  meeting** and **on every meeting** (your own view only; guidance and its cost
  go on), the checks it runs (the playbook's, or, without one, the
  [default checks](live-guidance.md#the-checks-a-meeting-runs)), **Digest so far**, and,
  for an Admin, a link to the deployment's live guidance settings on the
  Configuration page.
- **Whiteboards** — the meeting's [whiteboards](meeting-whiteboards.md#on-the-meeting-page),
  with **Assistant keeps whiteboards updated**, **Update now** and **New
  whiteboard**. While the assistant keeps any of them up to date in a meeting in
  progress, the tab's label carries a green dot.

The same controls open in place from the Live panel's status line (below), so a
meeting can be run without leaving the tab you are on.

### The Live panel

The Live panel is where the people running a meeting (its owner, the users it
is shared with, and Admins) follow it while it is in progress, and look back on
it afterwards. It sits on the right of the page on every tab, and holds, from
the top:

1. **The title and the status line.** A green dot beside **Live panel** while
   the meeting is in progress (after the meeting the title stays **Live panel**,
   without the dot). Under it, one line says what is running for the
   meeting, and each part opens its control in place, under the line, so a
   meeting can be run without leaving the panel:
   - the **playbook** the meeting runs, or **No playbook** for its owner and
     Admins while the meeting is in progress: what it set up and its notes, with
     **Change**, **Choose a playbook** and **Remove** for the owner and Admins,
     which open the same dialogs as the Live tab (with the same version check
     and cost estimate). After a change made there, a line under the status
     line says what the change did (*Playbook applied. Its whiteboards are on
     the Live tab.*, or what of it the meeting did not get) and fades after
     about four seconds (ten for a partial apply), without covering the
     guidance, and the focus goes back to the playbook part. A user the meeting is shared with sees it read-only;
   - the **whiteboards**: **N whiteboards, assistant on** while the assistant keeps
     whiteboards up to date, **N whiteboards** otherwise, or **Whiteboards on**
     / **Whiteboards off** while a meeting in progress has none yet: the
     assistant's switch, for those who can change the meeting;
   - **Guidance on** or **Guidance off** while the meeting is in progress: the
     switch, for those who can change the meeting, and **Mute it for me on this
     meeting**;
   - the **estimated cost so far**, which leads to the cost estimate on the
     **Details** tab (read again every two minutes while the meeting is in
     progress and the panel is open).

   Each control has a link to its place on the **Live** tab. **Escape**, the
   control's **✕**, a click elsewhere or moving the focus out of it closes it;
   **Escape** and **✕** put the focus back on its part, and the panel stays
   open. **Escape** does so after a switch in it has been turned too, while the
   change is saved. A part with nothing to say is left out.
2. **Guidance.** The meeting's [live guidance](live-guidance.md#on-the-meeting-page)
   (questions to ask, topics not yet covered, things to clarify, risks, actions
   without an owner or a date, time checks, digests), its
   [fact checks and lookups](live-guidance.md#fact-checks-and-lookups), and the
   notes an AI assistant pushed over MCP, as compact cards. See
   [Guidance in the Live panel](#guidance-in-the-live-panel) below.
3. **The meeting assistant's chat**, when the deployment has the meeting
   assistant enabled; see [The assistant chat](#the-assistant-chat). When the
   meeting runs a playbook, its **quick actions** are the first buttons in the
   chat's row of buttons at the box you type in, set apart from the
   [chat buttons](#chat-buttons) after them; each sends its question to the
   assistant, and its tooltip names the playbook.

**Opening, closing and sizing it.** **Live panel** in the header opens and
closes it, as do the panel's **✕** and **Escape** while the keyboard focus is in
it (an open menu in the panel closes first). Opening it puts the focus in the box where you type a question.
**/** (when you are not typing in a field) opens the panel if it is closed and
puts the focus in that box, on any tab; on a Participant's page it does the
same for the **Assistant** panel. It is not offered where the deployment has no
meeting assistant chat.

- **Open or closed is remembered** for you in this browser, for every meeting,
  once you have opened or closed it. Until then it is open where the page is
  wide enough for it to sit beside the tabs, and closed where it would lie over
  them. A live meeting you have not opened before starts with the panel open;
  after that it is as you last left it.
- **Its width** is about 30% of the page until you drag its left edge (or focus
  the edge and use the arrow keys); the width you choose is remembered for you
  in this browser. It never takes so much that the tabs have less than about
  600 pixels.
- **The divider** between the guidance and the chat is dragged (or moved with
  the arrow keys) to give either more room, and is remembered for you. Until
  you move it, guidance may take 70% of the panel while nothing has been asked
  in the chat, and 40% once something has, which leaves the chat room for a
  short answer; the chat's welcome is kept short.
  Guidance takes only the room its cards need, up to that share.
- **Where the page is narrow** (a small window, the meeting list's split panel
  at the side, a narrow embed, or the Notifications drawer open beside it), the
  panel lies over the right of the tab's content instead of beside it, starting
  below the row of tabs, so the tabs stay in view; as the page scrolls, the row
  of tabs sticks below the top navigation and the panel below the row. Choosing
  a tab, or a link that shows something on the page, closes it there.
- It stays in view while the page scrolls, and fills the window below the top
  navigation once it sticks there.

#### Guidance in the Live panel

- **Order.** When the page opens, urgent and warning cards (a time check that is
  due, a claim the sources contradict) from the last ten minutes come first,
  and every other card follows, newest first. While the page is open a card
  keeps its place, so nothing moves while you read; a new card arrives at the
  top, marked **New**, and a card live guidance updates stays where it is,
  marked **updated**.
- **After the meeting.** When a meeting ends, live guidance reads it once more
  (see [How often it runs](live-guidance.md#how-often-it-runs)). The cards that
  final pass raises, such as an action agreed in the last minute with no owner,
  are shown first, under an **After the meeting** heading, and the cards raised
  while the meeting was in progress follow under **During the meeting**.
- **A card** shows its kind (**Question to ask**, **Next question**, **Fact
  check**, **Lookup**, **Time check**, and so on, or **Note** for one an AI
  assistant pushed), how long ago it arrived, its title and its text, with an edge in the colour of
  its severity. A long card is cut to three lines until **Show more**. A card
  that arrives while the page is open is marked **New** for two minutes. A fact
  check is headed by what the sources say (for example *A Lambda function runs
  for up to 15 minutes.*), with its verdict (**Possibly inaccurate**, **Worth
  checking**) beside **Fact check**; the claim as it was said, the sources and
  the confidence are under **Show more**.
- **Its buttons:**
  **Ask** (asks the assistant, with the card as the next question's context),
  **Whiteboard** (adds the card to a whiteboard), the card's own (**Mark covered**, **Copy question**, **Copy**),
  and **✕** to dismiss it. Dismissing changes only your own view; **Show
  dismissed**, in the **⋮** menu of the Guidance heading, lists them again with
  **Restore**.
- **Folding.** Select **Guidance** to fold the list to its heading, which then
  counts what arrived since. Folded or not is remembered in this browser.
- **The ⋮ menu** also asks for a **Digest so far** (see
  [The digest](live-guidance.md#the-digest)), which arrives as a card, mutes
  guidance for you on this meeting or on every meeting (and shows it again),
  and goes to the **Live guidance** panel on the **Live** tab. Muting changes only your own view;
  live guidance, and its cost, go on until it is turned off for the meeting.
- **When there is nothing to show** it says why: you muted guidance; live
  guidance is off for the meeting (**Guidance is off for this meeting**, with
  **Turn it on** for someone who may change the meeting) or for the deployment;
  it is on and no run has read the meeting yet (**Waiting for enough of the
  meeting to read**); it is on and has nothing to flag (**Listening · last checked
  0:45 ago · nothing to flag yet**, the time since a run last read the meeting,
  read again every 45 seconds); or the meeting has ended without guidance.
- **Without a playbook**, while live guidance is on, a line above the cards says
  **No playbook, so the default checks run**, with **Choose a playbook** (which
  opens the meeting's playbook on the **Live** tab) and **✕**, which dismisses
  the line for every meeting in this browser.

The meeting's other notifications (that its summary is ready, that someone
asked to be added to the participant list, and any other category a feature or
an MCP client publishes) are in the **Notifications** drawer, not in the Live
panel; see [Meeting Notifications](meeting-notifications.md#on-the-meeting-page).

#### The assistant chat

- **The conversation is kept** when you switch tabs or close and reopen the
  panel, and when the page is reloaded: it is kept in the browser tab's session
  storage, for you and this meeting, until the tab is closed or you sign out.
  Opening another meeting starts a conversation about that meeting.
- **What it offers:** answers streamed as the Strands agent writes them, and
  [chat shortcut buttons](#chat-buttons) for common requests (Summary, Action
  Items, Topic and more), in one row above the box you type in, after the
  meeting playbook's quick actions. The row stays on one line: the buttons that
  do not fit the panel's width are listed in the **More** menu at its end (the
  chat buttons go there first, the quick actions last, under the playbook's
  name). They are not repeated under the answers. While an answer is still
  arriving the row's buttons are dimmed, with **Available when the current
  answer has finished** as their tooltip, and pressing one does nothing; they
  are available again when the answer finishes. A button sends its own
  question only: what you have typed in the box, and anything attached with
  **Ask**, are left there for you to send.
- **The newest answer is shown from its start.** As an answer arrives the chat
  follows it down, but never past its first line, so a long answer is read from
  the top; what was asked before is a scroll up. At 1440x900 a short answer is
  in view whole.
- **It follows the page's light or dark mode.**
- **Frames of the shared screen** in an answer open full size when selected.
  Under the full-size frame, **Show in transcript** opens the **Transcript**
  tab at that moment and moves the [player](#the-recording-player) there,
  paused. Where the panel lies over the page, it closes to show the transcript.
- **Whiteboards.** Ask it to "put the options on a whiteboard" or "add this to
  the open questions", and it makes or changes the meeting's
  [whiteboards](meeting-whiteboards.md#asking-the-assistant) as you; under an
  answer that did, **Open "<whiteboard>"** shows it on the **Live** tab.
  Under every answer, **Pin to whiteboard** adds the answer to a whiteboard you
  choose (see [Adding to a whiteboard](meeting-whiteboards.md#adding-to-a-whiteboard)).
  Neither is offered on a Participant's page, and **Pin to whiteboard** only to
  someone who can change the meeting.
- **Asking about something on the page.** **Ask the assistant** on a guidance
  card, and the **Ask the assistant about** button on a whiteboard panel, open
  the panel with that card or panel shown above the box you type in. **Send**
  with the box empty asks what it means; or type your own question. The card or
  panel is sent with the question as quoted context, and **✕** drops it.
- **Settings menu** (administrators, in the Lambda assistant mode): **Edit Chat
  Buttons**, **Open VP Live View** / **Close VP Live View**, and **MCP
  Servers**.

Where the deployment does not have the meeting assistant enabled, the Live
panel shows the status line and the guidance without the chat. On a
Participant's page the panel is the meeting assistant's chat alone, titled
**Assistant** as its header button is, with no guidance, status line or quick actions, and only
where the meeting assistant is enabled. In the embeddable components, a
`call-details` embed and a `vp-details` embed whose `show` includes `chat` start
with the panel open; see [Embeddable Components](embeddable-components.md).

### Screen share tab

Shown for a meeting whose shared screen was captured, with the number of key
frames in its label. A strip of thumbnails of the shared screen: one for each
slide, page or view, with the time it went up and a short title, growing while
the meeting runs. Frames that show only the meeting's camera video are left
out. Selecting one shows it large and moves the transcript and the
[player](#the-recording-player) to that time; **Show in transcript** opens the
**Transcript** tab there, and after the meeting **Play recording from here**
opens it and plays the recording from there. **Find text on the
shared screen** searches the slides' text and **Export slides (PDF)** prints them
as a deck. See [Meeting Video and Key Frames](meeting-video.md#on-the-meeting-page).

### Details tab

- **Meeting attributes** — the full Meeting ID, status, duration, the start and
  last-update times in UTC (with your local time under each), platform, owner,
  who the meeting is shared with, and, once the meeting has ended, its audio
  and video recordings: **Play** opens the **Transcript** tab and plays it in the
  [player](#the-recording-player), and **Open file** opens the file in a new
  browser tab, to watch or save.
- **Capture and processing** — how the meeting was captured and what happened
  to it, from the meeting record and what the page has loaded:
  - **Captured with** — *Virtual Participant* (with the platform, and a link to
    the Virtual Participant), *Stream Audio/Video*, *Browser extension*, *Desktop
    Capture App*, *Uploaded recording*, or another client of the streaming API,
    as the meeting recorded it when it started.
  - **Join method** — for a Teams Virtual Participant once it is admitted:
    *Azure Communication Services*, *Browser*, or *Browser, after Teams refused
    the Azure Communication Services join (subCode …)* when it fell back to the
    browser join (see [Teams ACS SDK Join](teams-acs-sdk.md#which-method-joined)).
  - **Transcription engine** — *Amazon Transcribe* or *ASR MicroVM* (a meeting
    that fell back from the MicroVM to Amazon Transcribe shows Amazon
    Transcribe), and **Transcription language** — the language code, Amazon
    Transcribe's language identification, or, for the ASR MicroVM, the model's
    own language.
  - **Detected languages** — when Amazon Transcribe or the ASR MicroVM engine
    identified the language, the languages heard, by name, in the order each was
    first heard (*English (US), Spanish (US)*). Not shown for an Amazon
    Transcribe meeting in a fixed language, or on an ASR MicroVM bundle with one
    language, which name none. See
    [Detected languages](transcription-and-translation.md#detected-languages).
  - **Speaker separation** — which channels it was asked for (both, the meeting
    audio, the microphone, or off), with how many voices the transcript tells
    apart.
  - **Audio recording** and **Video recording** — whether each was stored, or,
    for a Virtual Participant whose video recording was turned off, that it was.
  - **Consent** — the consent setting that applied (*Off*, *Notify* or *Opt-in*)
    and the status, with **View the consent record**.
  - **Transcript retention** — what the deployment's Retention settings do to
    the transcript: kept for the days set to keep transcript segments, to be
    deleted at a given time, or deleted at a given time (with how many segments
    and files were removed) by **Delete the transcript after the summary**, so
    that a missing transcript is explained. When the meeting record says when it
    expires, that is given too.

  A meeting started before LMA recorded these shows no engine or language. Its
  source is inferred from the form of the Meeting ID each source writes (Stream
  Audio and the browser extension write the same form, so they are named
  together, and any other form is shown as not known), its speaker separation is
  read from the voice labels in the transcript, and the page says that both are
  inferred.
- **Speakers** — name each voice once and the whole transcript updates; see
  [Naming the voices](transcription-and-translation.md#naming-the-voices).
- **Consent** — for a meeting whose consent was in notify or opt-in mode: its mode and status,
  whether it may be recorded and transcribed now, the notice posted, each
  participant's latest reply, the owner's attestation, the evidence screenshots
  with a vision model's check of each, and a timeline. The owner, anyone the
  meeting is shared with and an Admin can record an objection; the owner and
  Admins can check evidence; the owner can attest that everyone agreed, in an
  opt-in meeting whose rule is that the owner attests. The summary download
  includes the record. See [Meeting Consent](meeting-consent.md#on-the-meeting-page).
- **Estimated cost** — the itemised estimate the header's cost chip opens:
  Transcribe seconds, Bedrock tokens per feature, Nova Sonic, and the Virtual
  Participant's compute, priced at dated list prices. It is labelled as an
  estimate and lists the lines it could not price and what it leaves out. See
  [Meeting Cost Estimate](meeting-cost-estimate.md).

## Sentiment Analysis

LMA provides sentiment analysis at multiple levels:

- **Per-segment indicators** — Each transcript segment displays a sentiment indicator
- **Overall sentiment per channel** — Aggregated sentiment for each speaker/channel
- **Sentiment trend visualization** — Track how sentiment changes over the course of the meeting

## Transcript Downloads

Export meeting transcripts in multiple formats, from **Download** in the meeting
page's header once the meeting has ended:

- **Markdown (.md)** — a paragraph per segment, `**Speaker** [time]: text`, under
  the meeting's name, ID, date and duration
- **Word (.docx)** — Word document format
- **PDF (.pdf)** — the Word transcript's content, with the meeting's ID, date
  and duration at the top and its consent record at the end when it has one
- **Web page (.html)** — the PDF's content as one self-contained web page
  (see [The web page download](#the-web-page-download))
- **Plain text (.txt)** — Plain text format
- **Excel (.xlsx)** — Spreadsheet format with structured columns
- **Copy to clipboard (Markdown)** — the Markdown document, copied

The summary is offered in the same formats (Excel aside): Markdown, Word, PDF
and the web page keep its sections as headings, and the consent record is at
the end when the meeting has one. Every format holds every section the summary
has, including **CHAPTERS**, **AGENDA COVERAGE** and the sections of custom
prompt templates, in the order below. The meeting's name, date, participants
(the speakers the page's header lists) and duration come first. In the Word, PDF
and web page files each picture of the shared screen is a thumbnail, under its
title and time; in Markdown and plain text it is written as its caption. At most 40 thumbnails are embedded, and a picture that cannot be
fetched (its meeting's retention has removed it, for example) is written as its
caption, so the download still completes. See
[Meeting Video](meeting-video.md).

### Summary section order

The Summary tab and every summary download (Markdown and its copy, Word, PDF, web
page, plain text and email) put the sections in this order:

1. **SUMMARY**
2. **ACTIONS**
3. **AGENDA COVERAGE**
4. **DETAILS**
5. **CHAPTERS**
6. **SCREEN SHARE SUMMARY** (**SLIDES PRESENTED** in a summary written by a
   0.4.0 pre-release)
7. **CHAT, LINKS & FILES** (**CHAT & SHARED LINKS** in a summary written
   before it listed the files shared in the chat)
8. Any other section, such as one from a custom prompt template, in the order
   of the prompt templates

A section is recognised by its name, whatever its case, spacing or punctuation
(`Action Items`, `chat_and_shared_links` and `**Chapters:**` are all
recognised), and by a few common rewordings. A summary edited by hand is split
at its headings and ordered the same way. In its plain-text download and email
each section keeps its heading line as written, and a summary whose sections
are already in this order is written exactly as it was typed.

### The web page download

**Web page (.html)** saves one file that opens in any browser, with nothing
else to keep beside it:

- Its styles are inside the file. It has no script, and loads no font,
  stylesheet or picture from anywhere; its Content-Security-Policy tells the
  browser so as well.
- Each picture of the shared screen is embedded in the file, from the same
  thumbnails as the Word and PDF downloads (at most 40; the others are written as
  their caption). A picture written within a line of text, which only a summary
  edited by hand has, is embedded here and written as its caption in Word and
  PDF.
- A list of the sections at the top links to each one, and each section can be
  closed and opened again. Sections start open, so the page prints whole, and
  the page is laid out to print cleanly.
- The summary's Markdown is shown as the Summary tab shows it (headings, lists,
  emphasis, code and quotes). HTML in the summary's text is shown as text. A key
  frame is the only picture; any other picture is shown as its caption. Links
  to web pages and email addresses open in a new tab, and any other kind of link
  is shown as its text alone.

The transcript's web page lists each segment as the other transcript downloads
do, with the consent record at the end when the meeting has one.

A web page is suggested over a single-file web archive (MHTML), which opens
properly only in Chromium-based browsers.

### Everything as one archive

**Download › Everything (.zip)** asks the server to put the meeting's files in one
ZIP archive. The header shows **Preparing download…** while it is built (a few
seconds for a short meeting, a few minutes for hours of video), and then a
**Download** link, valid for an hour. Shortly before the link lapses the header
says so instead; choose the download again for a new link.
**Key frames (.zip)** and **All attachments (.zip)** are built the same way,
holding only those files. The archive holds:

| Folder or file | What it is |
|---|---|
| `summary/` | The summary as a web page and as Markdown, sections in the [reading order](#summary-section-order). The Word and PDF summaries are built in the browser, so they are not in the archive; use **Download › Summary** |
| `transcript/` | The transcript as text and as a web page. Left out once the Retention settings have deleted it. Speaker names are as recorded with each line |
| `recordings/` | Every session's audio and video recording |
| `keyframes/` | Every key frame's picture. The slide deck is printed by the browser, so it is not in the archive; use **Download › Screen share › Slides (PDF)** |
| `chat-attachments/` | Every stored chat attachment |
| `meeting.json` | The meeting's details: its record (dates, owner, sharing, agenda, recording links, transcription settings), its participants and the recording files in the archive |
| `meeting-export.json` | The [meeting export](meeting-export.md): the meeting as one structured record, with no images. Its consent section is the summary any reader of the meeting can see; the full record and the evidence images are in `consent/` |
| `consent/` | The consent record and its evidence images, only when the person asking is the meeting's owner or an Admin |
| `README.md` | Every file in the archive, and anything left out and why |

The archive is answered to the people who can open the meeting, and its link only
to the person who asked for it (or an Admin). Asking again for the same archive
gives the one already being prepared, or the one already built when the meeting
has ended and has not changed since it was started. A meeting still going on,
or one that has changed since (its summary was written, or its transcript was
deleted), gets a new archive.
An archive whose files come to more than 5 GB is not built; the header says so, and the recordings can be downloaded
on their own.

Each archive being built is one asynchronous invocation of the
`<stack name>-MeetingArchive-img` function, which runs for up to 15 minutes with
1 GB of memory. The function has no reserved concurrency, so builds share the
account's unreserved Lambda concurrency with LMA's other functions: many
archives prepared at once use as many concurrent executions, and a build that
Lambda throttles is retried from its asynchronous queue. A build that has not
finished 16 minutes after it was asked for is shown as failed, even if a
throttled one finishes later; choosing the download again starts a new one. A
build that fails is not retried. To cap how many archives are built at once,
an operator can set reserved concurrency on the function in the Lambda console;
builds past the cap are throttled and wait in that queue. The stack does not
set it, so check that it is still in place after a stack update.

The archive is a temporary copy: it is deleted a day after it was written, when
the meeting is deleted, and when its transcript is deleted under the Retention
settings (**Delete the transcript after the summary**). An archive that one of
those deletions overtakes while it is being built is removed when the build
finishes. See
[Privacy and Data Handling](privacy-and-data-handling.md#copies-that-follow-their-own-lifetime).

The meeting pack's PDF files are not in the archive either, since they are built
in the browser; use **Download › Meeting pack (PDF files)…**.

### Meeting pack and Email participants

**Download › Meeting pack (PDF files)…** and **Download › Email
participants…**, directly below it, put the meeting's PDF files together, built
in your browser from what the meeting page shows:

| File | What it is |
|---|---|
| **Summary (PDF)** | The PDF **Download › Summary › PDF (.pdf)** saves, without the meeting's consent record, which stays in that download |
| **Slides (PDF)** | The pages of the deck **Screen share › Slides (PDF)** prints: a cover, then a landscape page per frame of the shared screen with its label, picture, time and text. Each picture is scaled to at most 1,600 pixels wide |
| **Whiteboards (PDF)** | Every whiteboard, as **Download › Whiteboards (PDF)** saves it ([Meeting Whiteboards › As a PDF](meeting-whiteboards.md#as-a-pdf)) |

The Slides and Whiteboards PDFs open with a cover giving the meeting's name,
date, owner, ID and duration; every page is numbered at its foot.

Each dialog lists the three files with a box to tick, every file the meeting has
ticked. A file the meeting does not have cannot be ticked, and says why: the
meeting has no summary yet, nothing was shared on screen (or every key frame is of
the camera, or repeats another), or the meeting has no whiteboards (or its
transcript was deleted, and its whiteboards with it). A summary is still offered
after the transcript is deleted. Each ticked file is built as soon as the dialog
opens, with its progress, then its size, and the total below them; a file that
could not be built says so and offers **Try again**. While the meeting is still
going on, the dialog says the files are a snapshot of it as it is then. What
was built is kept while the meeting page is open, and built again when what it
came from has changed (the summary or the speakers' names, the number of key frames
or the chapters, a whiteboard).

- **Meeting pack** saves the chosen files as **One .zip file** or as **Separate
  files**; for separate files the browser may ask once to allow several
  downloads.
- **Email participants** shows the recipients, the people on the meeting's
  participant list with an email address (each address once), any of whom can be
  taken off; under **Also send to the users it is shared with**, the users the
  meeting is shared with who are not on that list (each address once, whatever
  its case), none ticked until you tick them; the files to attach; and the size of the email once encoded, about
  a third more than the files. Above 20 MB it warns that many mail services
  refuse a message that large, and suggests unticking the slides. **Copy
  recipients** copies the chosen recipients' addresses, separated by commas, to
  paste into a mail app's To field; it is not offered when there are no
  recipients.
  - **Create email draft (.eml)** saves an email file: To: the recipients, the
    subject *<meeting name> summary*, the summary as the body (the meeting's
    name and facts, then every section in the
    [reading order](#summary-section-order), as HTML and as plain text), and the
    chosen files attached. In the HTML body each link is followed by its address
    in brackets, unless its text already is that address, so a reader can see
    where a link goes before opening it. The file is marked `X-Unsent: 1`, the
    header that asks a mail app to open a saved message as a draft rather than
    as a message received. Not every mail app reads it, and the dialog says, under
    **How the file opens**, what to do in each of the common ones:
    - **Outlook for Windows** opens it as a draft to edit and send.
    - **Apple Mail** opens it as a message received. **Message › Send Again**
      (⇧⌘D) makes it a draft with the same recipients and attachments.
    - **Outlook for Mac** opens it as a message received, offering only Reply,
      Reply All and Forward. **Forward** keeps the attachments; paste the
      recipients (**Copy recipients**) into its To field.

    Other mail apps can usually turn a message received into a new one to send
    in the same way (for example **Edit as New Message** in Thunderbird).

    With no file ticked and no summary to put in the body, the button is
    unavailable, and the dialog says to tick a file to attach.
  - **Open in mail app (no attachments)** opens your mail app with a new
    message to the same recipients, with the subject *<meeting name> summary* (it
    was the Meeting ID) and the summary as its body. A message opened this way cannot carry
    attachments: the dialog then offers **Download the files**, to attach by
    hand.

Nothing is sent from LMA, and nothing is stored on the server: the files and the
draft are saved to your computer. The dialogs, like the rest of the Download
menu, are on the page of everyone who can download the meeting (its owner,
Admins, and Users it is shared with); a Participant's page has no Download menu.

### Text in PDF files

The PDF files are built in the browser, and their text can be selected and
searched. They are set in the standard PDF fonts, which cover Western European
characters. In the summary, slides and whiteboards PDFs, a line holding any other
character (another script, an emoji) is drawn as a picture of the line in your
browser's own fonts, so it reads as written but cannot be selected or searched;
right-to-left lines are set against the right margin. In the transcript PDF such
a character loses its accent or is written as `?`, so a meeting in another script
reads better in the transcript's Word download. A long transcript is laid out in
steps, so the page keeps responding while the PDF is built.

All export formats include speaker attribution and timestamps for each segment,
and every channel the meeting has. A meeting chat message is under its sender
marked as chat, *Alice (chat)*, on one line: its line breaks become ` / `. In the
spreadsheet every value is stored as text exactly as typed, so a message that
starts with `=`, `+`, `-` or `@` is shown as written and is never treated as a
formula.

In a meeting with more than one detected language, each segment also carries
the code of the language it was identified in: after the time in the text, Word
and Markdown downloads (`Speaker [04:18.2, es-US]: text`), and in a **language**
column of the spreadsheet. The Markdown downloads list the meeting's detected
languages with its date and duration. A meeting in one language downloads as
before.

## Meeting Sharing

Share meetings with other LMA users:

1. Select one or more meetings from the meeting list
2. Click the share icon
3. Enter one or more email addresses, separated by commas, and press **Enter**
   or choose **Add**
4. Click **Submit**; an address still typed in the field is shared with too. An
   entry that is not an email address is named, and nothing is shared until it
   is corrected or removed.

On a meeting's own page, **Share** in its header opens the same dialog for that
meeting; it closes once the meeting is shared, and the header says what the
share did.

Only a meeting's owner and Admins can share or delete a meeting, so **Share**
and **Delete meeting** are offered to them alone. The users a meeting is shared
with can open it, follow it live with its Live panel, and change its summary,
agenda, speaker names and preparation, as the dialog says. For full details,
see [User-Based Access Control](user-based-access-control.md).

## Meeting Deletion

Delete meetings you own:

1. Select one or more owned meetings from the meeting list
2. Click the delete icon
3. Type "confirm" in the confirmation dialog
4. Click Delete

On a meeting's own page, **Delete meeting** is in the **⋮** menu of its header.

Shared users automatically lose access to deleted meetings. For full details, see [User-Based Access Control](user-based-access-control.md).

## Live Translation

Translate meeting transcripts in real-time:

- On the **Transcript** tab, turn on **Translate** and choose the target language beside it
- Choose from **75+ languages** powered by Amazon Translate
- Translation is performed client-side for low latency

Live translation applies to the transcript panel and updates as new segments arrive. On a long meeting the lines fill in a few at a time, with a progress line above the transcript; see [Live Translation](transcription-and-translation.md#live-translation).

## Admin Configuration Pages

The following configuration pages are available to admin users only.

The **Configuration** page and the **Edit Chat Buttons** dialog edit settings
that apply to every meeting in the deployment, so saving a change requires
membership of the **Admin** Cognito group. That is enforced by the API, not just
by the menu: the API field pins the operation to the group and the resolver
behind it checks the caller's group membership again, so the two are
independent. Add someone to the group on [User Management](user-management.md)
if they need to change these settings. A user outside the group who opens the
Configuration page sees a short message in place of the form; the Chat Buttons
dialog is reached from a menu that only an Admin is shown.

All of these settings, and the meeting cost prices, are saved into one
configuration profile, which records who saved it — the saver's email address,
or their Cognito username where the token carries none — and when, taken from
the signed-in identity rather than from the request. A save is refused if
someone else saved after the page was loaded, rather than replacing their
change, and every save is recorded as a revision on the **Configuration
History** page. See the [Configuration Guide](configuration-guide.md).

The other two pages in this section work differently and none of the above
applies to them: **MCP Servers** manages one row per installed server, and
**User Management** acts on the Cognito user pool directly.

### Configuration

**Route**: `/#/configuration/settings`

One page for every runtime setting, one section per part of the configuration,
with the form for each generated from that section's schema:

- Values that differ from the shipped defaults are marked, with **Reset to
  default** beside each and **Reset section to defaults** for a whole section
- Values are checked as you type, against the same rules a save is checked
  against
- **Save changes** asks for an optional comment and label for the revision the
  save records, and saves every changed section together
- A save refused because someone else saved first can be reloaded with your
  changes kept over theirs
- `?section=<name>` opens one section directly, for example
  `/#/configuration/settings?section=call_pricing`, which **Configuration ▸
  Meeting Cost Prices** in the navigation opens: the table of unit prices each
  meeting's estimated cost uses, with the source of each (see
  [Meeting Cost Estimate](meeting-cost-estimate.md#changing-prices))

See the [Configuration Guide](configuration-guide.md) for full documentation.

### MCP Servers

**Route**: `/#/configuration/mcp-servers`

Install and manage MCP (Model Context Protocol) servers to extend the meeting assistant's capabilities with external tools and services.

See [MCP Servers](mcp-servers.md) for full documentation.

### Pages that moved into Configuration

The **Nova Sonic**, **Transcript Summary** and **Transcription Engine** pages
each edited one section of the configuration. They are now sections of the
**View / Edit Configuration** page, and their addresses open those sections. The
**Configuration History** page became that page's revision history dialog, and
`/#/configuration/history` opens it:

| Earlier address | Opens |
|---|---|
| `/#/configuration/nova-sonic` | The **Nova Sonic Voice Assistant** section. See [Nova Sonic 2 Setup](nova-sonic-setup.md) |
| `/#/configuration/transcript-summary` | The **Transcript Summary** section. See [Transcript Summarization](transcript-summarization.md) |
| `/#/configuration/asr` | The **Transcription Engine** section. Its engine choices (Amazon Transcribe by default, or the ASR MicroVM engine) are shown only when the ASR MicroVM engine is deployed (`EnableMicrovmAsr=true`, the default, in a Region with AWS Lambda MicroVMs); Virtual Participant voice separation, on by default, is shown on every deployment. See [MicroVM ASR](microvm-asr.md) |

### User Management

**Route**: `/#/configuration/user-management`

Create and delete LMA users and choose their roles (Admin, User or Participant), directly from the Web UI without needing the AWS console.

- View all users in the Cognito user pool, with role, status, and creation date
- Create a new user and choose their role (Admin, User or Participant) — Cognito emails them a temporary password
- Change one user's role
- Select and delete one or more users, optionally also permanently deleting their consent records
- Guard rails prevent changing or deleting your own account, and changing or deleting the last remaining Admin

See [User Management](user-management.md) for full documentation.

### Chat Buttons

Customize the chat shortcut buttons that appear in the meeting chat panel:
- Open the **Edit Chat Buttons** modal from the settings menu of the meeting
  detail page's [assistant chat](#the-assistant-chat)
- Add new shortcut buttons with custom labels and prompts
- Edit existing button labels and prompts
- Delete buttons you no longer need
- **Reset to Defaults** brings back the shipped buttons

Once any custom button is saved, the custom list replaces the shipped one
entirely; it does not add to it. The buttons are stored in the shared
[configuration store](configuration-store.md), and a save is refused, with a
message to reopen the dialog, if someone else saved the configuration while it
was open.

## Deployment Info

The deployment info section in the sidebar displays:

- **Stack name** — The CloudFormation stack name for your LMA deployment
- **Build timestamp** — When the current version was built
- **Version** — The LMA version number, sourced from CloudFormation outputs
