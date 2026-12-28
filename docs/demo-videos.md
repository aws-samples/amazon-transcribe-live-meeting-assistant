---
title: "Demo Videos"
deployment: [cloud, local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Demo Videos

These videos show what the Live Meeting Assistant (LMA) is and what it does. Start with the overview: one customer meeting, from the invitation to the follow-up. Each deep dive then takes one part of LMA and shows it in detail, using the same meeting and the same people where it can. For an illustrated one-page tour with the same videos, see [LMA in Action](lma-in-action.md).

## Table of Contents

- [Overview](#overview)
- [Deep dives](#deep-dives)
  - [Run a better meeting with the Live panel](#run-a-better-meeting-with-the-live-panel)
  - [Playbooks and whiteboards](#playbooks-and-whiteboards)
  - [Fact checks and lookups](#fact-checks-and-lookups)
  - [Ask the meeting assistant](#ask-the-meeting-assistant)
  - [Getting LMA into your meeting](#getting-lma-into-your-meeting)
  - [Transcript, speakers and the shared screen](#transcript-speakers-and-the-shared-screen)
  - [After the meeting: summary, pack and email](#after-the-meeting-summary-pack-and-email)
  - [Participants and sharing](#participants-and-sharing)
  - [Meeting consent and compliance](#meeting-consent-and-compliance)
  - [Configuration and administration](#configuration-and-administration)
- [Recording a new demo](#recording-a-new-demo)

---

## Overview

### LMA: an AI teammate in your meetings
An introduction for anyone new to LMA. Lucas, at a software vendor, brings LMA to a discovery meeting with a prospective customer in Google Meet by pasting the invitation; LMA joins as a visible participant and tells everyone in the chat that the meeting is recorded. Four people share the customer's board-room microphone, and LMA tells their voices apart and names them. While the meeting runs, the Live panel points out a follow-up nobody has taken on, a question worth asking now, and a figure that was just quoted wrongly, with the correction and its sources. LMA suggests a playbook for discovery meetings, and once it is applied, two whiteboards fill themselves as the meeting goes on. Lucas asks the assistant a question without interrupting anyone. When the meeting ends, the summary is ready within a minute, can be downloaded or shared, and an AI agent connected to LMA's MCP server answers questions about it.

**Duration**: ~5 minutes

https://github.com/user-attachments/assets/27faaec4-77b4-4863-96e8-eb481f721b7a

**Related Documentation**: [Quick Start Guide](./quick-start-guide.md), [Virtual Participant](./virtual-participant.md), [Live Guidance](./live-guidance.md), [Meeting Playbooks](./meeting-playbooks.md), [MCP Servers](./mcp-servers.md)

---

## Deep dives

### Run a better meeting with the Live panel
The Live tab of a meeting in progress, where LMA coaches whoever is running it. The status line says what LMA is doing, and each part of it opens its control in place. Guidance cards arrive as the meeting goes on: a question worth asking, an agenda item not yet covered, a follow-up with no owner. Each card can be asked about, put on a whiteboard or dismissed, and dismissed cards can be shown again. The chat at the bottom of the panel, with its quick actions, works without leaving the meeting, and the panel fits a laptop screen.

**Duration**: ~3 minutes

https://github.com/user-attachments/assets/d00cc986-e0fa-474f-a155-8f0f5150c99b

**Related Documentation**: [The Live panel](./web-ui-guide.md#the-live-panel), [Live Guidance](./live-guidance.md), [Meeting Context and Checklist](./meeting-context-and-checklist.md)

### Playbooks and whiteboards
A playbook sets LMA up for one kind of meeting: its whiteboards, its guidance checks and its quick actions. LMA suggests one for a live discovery meeting, shows what it would set up and what it can cost, and applies it. Its whiteboards fill from the transcript and stay current, anything said or suggested can be pinned to one, and an edit a colleague makes appears for everyone with their name. Finished architecture-review and sprint-planning meetings show other kinds of board, a diagram, a decision log and a timeline, and the Skills page shows how a team writes its own playbook.

**Duration**: ~5 minutes

https://github.com/user-attachments/assets/324d4573-5d4f-444a-9cd6-5bd5cfe87152

**Related Documentation**: [Meeting Playbooks](./meeting-playbooks.md), [Meeting Whiteboards](./meeting-whiteboards.md), [Meeting Assistant Skills](./meeting-assistant-skills.md)

### Fact checks and lookups
When someone in a meeting quotes a price, a response time or a rule, LMA checks it against the deployment's documents, past meetings, connected tools and the web while the meeting is still running. An administrator chooses the sources and the limits that cap the cost. In a support renewal call, cards arrive within a minute, each headed by what the sources say, with the words that were said, the documents and the confidence. Lookups explain the terms, products and tickets the room assumes everyone knows, and the cost of the research is shown with the meeting.

**Duration**: ~4 minutes

https://github.com/user-attachments/assets/410692ed-c837-4c17-b90f-007d76eb0b7e

**Related Documentation**: [Fact checks and lookups](./live-guidance.md#fact-checks-and-lookups), [Configuration Guide](./configuration-guide.md#live-guidance-fact-checks-and-lookups)

### Ask the meeting assistant
The meeting assistant answers questions about a meeting, during it and afterwards. It searches the web and the deployment's documents when the meeting alone does not hold the answer, and its shipped skills draft a follow-up email, list decisions and action items, catch a late joiner up, and prepare the next meeting. Each person's chat with the assistant is their own. AI agents reach the same assistant through LMA's MCP server, with an API key from the Hosted MCP Access page.

**Duration**: ~3 minutes

https://github.com/user-attachments/assets/eb43ec41-91d6-4a7e-b247-2c0746f07dfa

**Related Documentation**: [Meeting Assistant](./meeting-assistant.md), [Meeting Assistant Skills](./meeting-assistant-skills.md), [MCP API key access](./mcp-api-key-auth.md), [MCP Tools Reference](./mcp-tools-reference.md)

### Getting LMA into your meeting
LMA joins online meetings by itself as a Virtual Participant. Lucas schedules one from a pasted invitation to join at the meeting's start and changes its launch settings before it starts, then sends another into a meeting that is starting now. Anyone in the meeting can control it from the meeting chat: ask for help, pause and resume, or ask it to leave, and Join again brings it back into the same LMA meeting. LMA can also capture a meeting from the browser, with Stream Audio or the Chrome extension.

**Duration**: ~3 minutes

https://github.com/user-attachments/assets/b51f189c-493b-4ae1-b8ab-ce6820b1f13b

**Related Documentation**: [Virtual Participant](./virtual-participant.md), [In-meeting Chat Commands](./virtual-participant.md#in-meeting-chat-commands), [Join again](./virtual-participant.md#join-again), [Meeting Sources](./meeting-sources.md), [Stream Audio](./stream-audio.md), [Browser Extension](./browser-extension.md)

### Transcript, speakers and the shared screen
How LMA turns a meeting into a transcript. An administrator chooses the speech engine for each meeting source, Amazon Transcribe or LMA's on-demand engine. When several people share one microphone, LMA tells their voices apart and the owner names each one from the Speakers panel. The slides shown on the shared screen are kept as key frames with their text, linked to the moment each was shown, and the transcript can be translated as it is read.

**Duration**: ~2 minutes

https://github.com/user-attachments/assets/a79d3069-7e13-4a7e-bc7d-1a643e9ae2c3

**Related Documentation**: [Transcription and Translation](./transcription-and-translation.md), [On-demand ASR](./microvm-asr.md), [Meeting Video and Key Frames](./meeting-video.md), [Screen share tab](./web-ui-guide.md#screen-share-tab)

### After the meeting: summary, pack and email
What a finished meeting gives you. The summary is written within a minute of the end, in sections an administrator chooses, and can be edited. Everything downloads: the summary, the transcript, the recordings, the whiteboards, or a meeting pack in one file. Email participants drafts a message with the summary attached, the recording plays from any line of the transcript, and retention settings decide how long each part is kept.

**Duration**: ~3 minutes

https://github.com/user-attachments/assets/a22cc785-35d6-4c92-b3ac-c5e96264d7bf

**Related Documentation**: [Transcript Summarization](./transcript-summarization.md), [Meeting Export](./meeting-export.md), [Transcript Downloads](./web-ui-guide.md#transcript-downloads), [Privacy and Data Handling Controls](./privacy-and-data-handling.md)

### Participants and sharing
Who can see a meeting. The people expected at a meeting are listed on it, can get LMA accounts in one step and be invited to give consent in advance, and are shared the meeting automatically. A colleague sees a meeting shared with her and asks the assistant about it, a Participant sees only the meetings shared with them, and someone not yet on the list can ask to be added.

**Duration**: ~3 minutes

https://github.com/user-attachments/assets/a390741e-67f4-4bb8-866d-0bb6e4a54259

**Related Documentation**: [User-based Access Control](./user-based-access-control.md), [Meeting Sharing](./user-based-access-control.md#meeting-sharing), [Participant list](./virtual-participant.md#participant-list), [User Management](./user-management.md)

### Meeting consent and compliance
For compliance, privacy and legal teams. An administrator's Meeting Consent settings: the three modes, uploaded recordings, and spoken replies read from the meeting's captions. A Participant agrees in advance, on My consents, to the meetings one organizer holds, and adds the short name and the phone number she joins with, which an administrator confirms. Then a live Google Meet under opt-in, where LMA records nothing until its request is posted and everyone present has agreed: one person consents aloud, read from the meeting's own captions, another types it, then objects and agrees again, and the attendee whose consent was given in advance is recognised and later withdraws it during the meeting. Afterwards comes the meeting's consent record, where each reply keeps its own evidence: an image of the caption line for the spoken reply, a screenshot and the message as read for each typed one, and a model check of each image against the record. Last, the administrator's view of every consent given in advance, with its export and a permanent delete that leaves an audit entry.

**Duration**: ~5 minutes

https://github.com/user-attachments/assets/f53fc582-c04d-4dc5-9330-dd2c5254f200

**Related Documentation**: [Meeting Consent](./meeting-consent.md), [Replies read from the meeting's captions](./meeting-consent.md#replies-read-from-the-meetings-captions), [Evidence for each typed reply](./meeting-consent.md#evidence-for-each-typed-reply), [Consent given in advance](./meeting-consent.md#consent-given-in-advance), [Attendees who join by phone](./meeting-consent.md#attendees-who-join-by-phone), [Privacy and Data Handling Controls](./privacy-and-data-handling.md)

### Configuration and administration
How an administrator sets LMA up. Configuration profiles keep different settings side by side, presets start a profile from a known setup, and two profiles or two revisions can be compared. Live guidance and research settings, with the caps that limit their cost; skills and playbooks; MCP servers that give the assistant other systems' tools; and user management.

**Duration**: ~3 minutes

https://github.com/user-attachments/assets/024cf70a-2b91-4219-9df7-d8d56afad6ac

**Related Documentation**: [Configuration Guide](./configuration-guide.md), [Configuration profiles](./configuration-guide.md#configuration-profiles), [MCP Servers](./mcp-servers.md), [User Management](./user-management.md)

---

## Recording a new demo

The repository includes a recorder that turns a browser session against a deployed stack into a narrated, captioned mp4 with title, chapter and takeaway cards. The procedure, from proposing a storyboard to drafting the entry for this page, is the [product demo skill](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/develop/.claude/skills/product-demo/SKILL.md) (`.claude/skills/product-demo/SKILL.md`), and the recorder is `scripts/ux_recorder.py`.

Videos on this page are attached as GitHub assets: drag the mp4 into a comment on a pull request or issue in this repository, then paste the resulting `https://github.com/user-attachments/assets/...` URL into the entry. Record against a disposable stack with synthetic or shipped audio; a recording shows whatever is on screen, unredacted. Upload only the mp4: the rest of its session directory, which logs clicks with text from the page, is never committed or uploaded.

A new entry goes under the heading of the feature area it shows, in this shape:

```markdown
### <Title>
<One paragraph: what it shows and why it matters.>

**Duration**: ~<m> minutes

<the https://github.com/user-attachments/assets/... URL>

**Related Documentation**: [<Doc title>](./<doc>.md#<anchor>)
```

Add a heading for a feature area that has no video yet, and list it in the table of contents.
