---
title: "Hosting Models"
deployment: [cloud]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Hosting Models

LMA is deployed in two ways that call for different defaults, and it ships a
[configuration preset](configuration-guide.md#configuration-presets) for each,
with a third for a team-hosted deployment that keeps the full record of each
meeting. This page describes the two models, what each preset sets and why, the
settings no preset can set, and how to move meetings from one model to the
other.

## Table of Contents

- [The two models](#the-two-models)
- [The Team-hosted (external meetings) preset](#the-team-hosted-external-meetings-preset)
- [The Customer account preset](#the-customer-account-preset)
- [The Full record (external meetings) preset](#the-full-record-external-meetings-preset)
- [The Full record, transcript deleted (external meetings) preset](#the-full-record-transcript-deleted-external-meetings-preset)
- [Settings no preset can set](#settings-no-preset-can-set)
- [Isolating a team-hosted account](#isolating-a-team-hosted-account)
- [What the meeting platform's administrators may need to allow](#what-the-meeting-platforms-administrators-may-need-to-allow)
- [Deploying in the customer's account on day one](#deploying-in-the-customers-account-on-day-one)
- [Moving from one model to the other](#moving-from-one-model-to-the-other)
- [Related](#related)

## The two models

**Team-hosted.** A team runs LMA in an AWS account of its own and uses it for
meetings with people from other organizations, for example before any project
exists in those organizations' own accounts. One deployment then holds meetings
with several unrelated external organizations. Their people join the meetings
as guests, and must never reach the team's other meetings or the team's own
knowledge through LMA. Use the **Team-hosted (external meetings)** preset
(`team-hosted-external`). Where such a team keeps the full record of each
meeting (its audio, video, chat, transcript and summary), use the **Full record
(external meetings)** preset (`engagement-full-record`), which keeps the same
consent and assistant settings.

**Customer account.** LMA is deployed in the account of the organization whose
meetings it records, and that organization's policies apply. Use the **Customer
account** preset (`customer-account`) as a starting point, and decide each of
its settings with that organization.

Choose a preset at deploy time with the `ConfigurationPreset` stack parameter,
or apply it later from **Configuration ▸ Configuration ▸ Actions ▸ Apply a
preset…**. Each preset is also a read-only **Managed** profile that can be
activated as it is, or copied to a Custom profile to change. Like every preset,
each one sets the same list of settings and leaves every other setting as it is;
see [Configuration presets](configuration-guide.md#configuration-presets) for
the full table.

## The Team-hosted (external meetings) preset

| Area | Setting | Value | Why |
|---|---|---|---|
| Consent | Meeting Consent › Consent mode | Opt-in | Nothing is recorded or transcribed until consent is given. |
| | Meeting Consent › Consent rule | Each participant consents | Every participant present replies, rather than the owner attesting for them. A participant who does not consent is not transcribed, under the [opt-in rules](meeting-consent.md#opt-in). |
| | Meeting Consent › Allow a different choice per meeting | Off | A meeting may only use this mode and rule or a stricter one, so it cannot switch to the owner attesting for everyone. |
| | Meeting Consent › Streaming clients without a consent step | Refuse the meeting | A client that cannot ask for consent does not capture. |
| | Meeting Consent › Virtual Participant leaves after an objection | On | An objection ends the Virtual Participant's part in the meeting. |
| | Meeting Consent › Keep evidence screenshots | On | The consent record keeps the evidence of each reply. |
| | Meeting Consent › Longest consent given in advance, in days | 180 | A guest's consent for the organizer's meetings, given before a meeting, runs for at most about six months, so it is asked for again at least twice a year. Device details are not kept with it. |
| Recordings | Meeting Recording › Record meeting audio | Off | Only the transcript is kept. Whether video can be recorded at all is a stack parameter; see [Settings no preset can set](#settings-no-preset-can-set). |
| | Meeting Recording › Record screen video from streaming clients | Off | No streaming client (the Stream Audio/Video page, the browser extension or the Desktop Capture App) records screen video. This one setting controls screen video from every streaming client; `EnableVideoRecording`, under [Settings no preset can set](#settings-no-preset-can-set), controls video from every client, the Virtual Participant included. |
| | Meeting Recording › Record Virtual Participant meeting video | Off | No Virtual Participant records the meeting's video or keeps its key frames, whatever its Record meeting video toggle says; the toggle is shown off and disabled. |
| | Retention › Delete the transcript after the summary | Off | The transcript is kept for the retention period, 90 days by default. |
| | Virtual Participant › Add the meeting chat to the transcript | On | The chat is part of the meeting's record and is deleted with it. |
| Participant use | Meeting Assistant › Participant use: who may ask | Off | No request made in the meeting is answered, and a Virtual Participant does not start its voice assistant. See [Who may ask](#who-may-ask). |
| | Meeting Assistant › Participant use | Current meeting only | Held to the current meeting in case a copied profile allows requests again. |
| | Meeting Assistant › Participant use: meeting context and checklist | None | The owner's preparation notes are never read out to guests. |
| Knowledge | Meeting Assistant › Web search | Off | Nothing from a meeting is sent to a web search provider, from the meeting page's chat either. |
| | Meeting Assistant › MCP servers | Off | None of the MCP servers installed on the MCP Servers page is connected to or offered. LMA's own MCP server is not affected. |
| | Meeting Assistant › Live guidance › On for new meetings | On | The people running a meeting are offered [live guidance](live-guidance.md) in the meeting page's Live panel, never in the meeting chat and never to its guests. Each run is a model call billed to the meeting; a meeting can still turn it off. |
| Sharing | Meeting Sharing › Share meetings with their listed participants | On | A meeting is shared, read-only, with each person on its participant list; see [Guests and the participant list](#guests-and-the-participant-list). |
| Summaries | Meeting Processing › Default summary profile for new meetings | `discovery-session` | New meetings are summarized with decisions, action items, open questions, risks and requirements heard; see [Summary profiles](transcript-summarization.md#summary-profiles). |
| Other | Amazon Transcribe › Redact personal information; Amazon Bedrock Models › Model inference geography | Off; Global | The shipped defaults. Change them in a copy of the profile if your policy needs them. |

The consent settings are those of the Regulated – consent required preset, so
they have the same consequences: Stream Audio/Video and the Desktop Capture App cannot
collect each participant's consent, so **Start** is refused from them; a Virtual
Participant on the Webex join cannot tell who is present, so a Webex meeting is
never granted; and on the Teams browser join the chat senders and the
participant list are read from the Teams page. Use a Virtual Participant on a
join that supports each-participant consent; see
[What each platform supports](meeting-consent.md#what-each-platform-supports).
The consent request is posted in the meeting chat. It is not spoken: no join
speaks the consent notice, so a participant who cannot see the chat hears no
request to reply (see [Not done yet](meeting-consent.md#not-done-yet)).

### Who may ask

A Virtual Participant cannot tell the meeting's owner from a guest. It knows a
chat sender only by the display name the meeting shows, which a guest who joins
without signing in types themselves, and on the Teams browser join off the
light-meetings client it sees no sender at all. It knows a speaker only by a
diarization label. So **Participant use: who may ask** has no value that lets
only the owner ask through a Virtual Participant: **Owner only** answers only a
wake phrase spoken into the owner's own microphone from Stream Audio/Video, the Desktop
Capture App or the browser extension, and nothing in a meeting a Virtual
Participant captures. The Team-hosted preset therefore uses **Off**. The owner
still asks the meeting assistant from the meeting page, which is signed in as
them. See [Who may ask](meeting-assistant.md#who-may-ask).

### The meeting-history knowledge base

The transcript knowledge base is not shared across users. Each meeting's files
carry its owner, and every search is filtered on the owner, except an Admin's on
the Meetings Query page and through the MCP server; see
[Knowledge Base Search](user-based-access-control.md#knowledge-base-search). So
one user's assistant never finds another user's meetings, and the preset does
not need to keep transcripts out of the knowledge base.

The owner's own past meetings are a different matter: a team member who hosts
meetings with several organizations owns all of them, and a request made in a
meeting that is allowed past meetings would search them all. That is why
**Participant use** stays at **Current meeting only**, and requests made in
the meeting are off. Keep the Admin group to the people who run the deployment,
since an Admin's search reaches every meeting, as an Admin's meeting list does.
To keep transcripts out of the knowledge base entirely, deploy with
`TranscriptKnowledgeBase` set to `DISABLED`.

### Guests and the participant list

A guest needs no LMA account to take part in a meeting. A meeting can carry a
[participant list](virtual-participant.md#participant-list) of the people
expected at it, and with **Meeting Sharing › Share meetings with their listed
participants** on, as in this preset, the meeting is shared with each address on
the list. The meeting's owner can also create a
[Participant](user-based-access-control.md#participant) account for each listed
person who has none (see
[Participant accounts for a meeting](user-management.md#participant-accounts-for-a-meeting)).
A guest who signs in with such an account reads only the meetings shared with
them, read-only: the transcript, summary, meeting chat, recordings and consent
record of each, and the names (not the addresses) of the others on its list.
They see none of the team's other meetings, nor the meeting context, checklist,
labels or the assistant's answers, and under this preset's **Participant use:
who may ask** **Off** the assistant panel on their page answers nothing. They can
also consent in advance and withdraw it on **My consents** (see
[Consent given in advance](meeting-consent.md#consent-given-in-advance)). To share
nothing this way, turn Meeting Sharing off in a copy of the profile.

### Meeting events

The stack's [meeting lifecycle events](meeting-events.md) carry identifiers and
states only, never meeting content or participants' names, so the presets set
nothing for them. A rule added to the event bus is the team's own integration,
in the team's account.

## The Customer account preset

A starting point for the organization whose meetings are recorded. Each setting
is one to **decide with the customer**.

| Setting | Value | Decide with the customer |
|---|---|---|
| Meeting Consent › Consent mode; Meeting Consent › Consent rule (opt-in) | Opt-in; Each participant consents | Whether their policy needs consent first, notice with the right to object (Notify), or neither. |
| Meeting Consent › Allow a different choice per meeting | On | Whether the owner of a meeting may choose another mode or rule for it, such as owner attestation for an internal meeting. |
| Meeting Consent › Streaming clients without a consent step | Refuse the meeting | Whether the Stream Audio embed and older clients may capture without asking. |
| Meeting Consent › Longest consent given in advance, in days; Keep sign-in device details with consents given in advance | 365; Off | How long a participant's consent given before a meeting may run, and whether the IP address and browser of the person giving it are kept with it. |
| Meeting Recording › Record meeting audio | Off | Whether recordings are wanted. Whether video can be recorded at all is the `EnableVideoRecording` stack parameter. |
| Meeting Recording › Record screen video from streaming clients | On | Whether users may record the screen, window or tab they share from the Stream Audio/Video page, the browser extension and the Desktop Capture App, where `EnableVideoRecording` is `true`. Each client's own switch is off until its user turns it on. |
| Meeting Recording › Record Virtual Participant meeting video | On | Whether a Virtual Participant may record the meeting's video, where `EnableVideoRecording` is `true`. Each Virtual Participant's own Record meeting video toggle is on unless its user turns it off. |
| Retention | Transcript and any recording kept for the retention period | The periods their policy requires: the retention stack parameters, **Retention › Delete the transcript after the summary** and **Retention › Delete the recordings after the summary**. |
| Knowledge base | Allowed | The document knowledge base holds the customer's own documents; it is chosen with the `MeetingAssistService` stack parameter and its data sources. |
| Meeting Assistant › Web search | Off | Whether meeting content may be sent to a web search provider. |
| Meeting Assistant › MCP servers | On | Which of their systems the assistant may reach; each server is installed by an Admin. |
| Meeting Assistant › Participant use: who may ask | Anyone | Whether participants may ask the assistant in the meeting, answered from the current meeting only. |
| Meeting Sharing › Share meetings with their listed participants | On | Whether the people on a meeting's participant list read it, read-only, once they sign in. |
| Meeting Processing › Default summary profile for new meetings | `default` | The `discovery-session` profile is available for each meeting; make it the default if most meetings are discovery sessions. |

Stream Audio/Video and the Desktop Capture App have no participant list, so they
cannot collect each participant's consent. Because this preset allows a
different choice per meeting, their meetings run under the rule **The meeting
owner attests** instead: the LMA user confirms that everyone in the meeting
agreed before **Start**. If the customer turns **Allow a different choice per
meeting** off, **Start** is refused from both, and their meetings need a Virtual
Participant. See
[Stream Audio/Video and the Desktop Capture App](meeting-consent.md#stream-audiovideo-and-the-desktop-capture-app).

## The Full record (external meetings) preset

For a team-hosted deployment that keeps the full record of each meeting: what
was said, the meeting's audio and video including shared screens, the chat, the
transcript, the summary and the whiteboards. It keeps every consent, assistant
and sharing setting of the [Team-hosted preset](#the-team-hosted-external-meetings-preset),
with the same consequences for Stream Audio/Video, the Desktop Capture App and
the Webex join, and differs in what is recorded, what the consent request and
the advance consent text say, the whiteboards and the summary profile.

| Area | Setting | Value | Why |
|---|---|---|---|
| Consent | Meeting Consent › Consent mode; Meeting Consent › Consent rule (opt-in) | Opt-in; Each participant consents | Nothing is recorded or transcribed until every participant present has consented. |
| | Meeting Consent › Allow a different choice per meeting | Off | A meeting cannot switch to the owner attesting for everyone. |
| | Meeting Consent › Streaming clients without a consent step | Refuse the meeting | A client that cannot ask for consent does not capture. |
| | Meeting Consent › Virtual Participant leaves after an objection | On | An objection ends the Virtual Participant's part in the meeting. |
| | Meeting Consent › Keep evidence screenshots | On | The consent record keeps the evidence of each reply, as the request says. |
| | Meeting Consent › Consent request text (opt-in) | `{LMA_USER} would like to record this meeting ({meeting}) with Live Meeting Assistant` | The request says what is recorded and produced, how long it is kept and what evidence is kept; quoted below. |
| | Meeting Consent › Video sentence | Shipped sentence | Added to the request whenever the meeting's video is recorded, so the request names video only when it is. |
| | Meeting Consent › Longest consent given in advance, in days | 180 | As in the Team-hosted preset. |
| | Meeting Consent › Consent text (given in advance) | `I agree that {organizer} may use Live Meeting Assistant, an AI meeting assistant, to record and transcribe {scope}` | What a person agrees to when consenting before a meeting says what the request says, and how long the consent itself is kept and who can see the meetings; quoted below. |
| Recordings | Meeting Recording › Record meeting audio | On | The meeting's audio is kept. |
| | Meeting Recording › Record screen video from streaming clients | On | A streaming client's screen video is kept where its user turns it on. Under this preset's consent rule a meeting is captured by a Virtual Participant, so this matters only for a copy of the profile that allows other clients. |
| | Meeting Recording › Record Virtual Participant meeting video | On | The meeting's video, including shared screens, and its key frames are kept, where `EnableVideoRecording` is `true`. |
| | Virtual Participant › Add the meeting chat to the transcript | On | The chat is part of the meeting's record. |
| Retention | Retention › Delete the transcript after the summary; Retention › Delete the recordings after the summary | Off; Off | The transcript, the recordings and the whiteboards are kept until they expire under the stack's retention parameters; see [Settings no preset can set](#settings-no-preset-can-set). |
| Participant use | Meeting Assistant › Participant use: who may ask | Off | As in the Team-hosted preset; see [Who may ask](#who-may-ask). |
| | Meeting Assistant › Participant use | Current meeting only | As in the Team-hosted preset. |
| | Meeting Assistant › Participant use: meeting context and checklist | None | As in the Team-hosted preset. |
| Knowledge | Meeting Assistant › Web search; Meeting Assistant › MCP servers | Off; Off | As in the Team-hosted preset. |
| | Meeting Assistant › Live guidance › On for new meetings | On | The people running a meeting are offered live guidance in the meeting page's Live panel, never in the meeting chat and never to its guests. |
| | Meeting Assistant › Whiteboards › On for new meetings | On | The assistant keeps the meeting's [whiteboards](meeting-whiteboards.md) up to date for the people running it. Each run is a model call billed to the meeting; a meeting can turn it off. |
| Sharing | Meeting Sharing › Share meetings with their listed participants | On | As in the Team-hosted preset; see [Guests and the participant list](#guests-and-the-participant-list). |
| Summaries | Meeting Processing › Default summary profile for new meetings | `engagement-full-record` | New meetings are summarized with action items, decisions, risks and constraints, the chat's highlights, the links and files shared in the chat, and what was shared on screen; see [The shipped profiles](transcript-summarization.md#the-shipped-profiles). |
| Other | Amazon Transcribe › Redact personal information; Amazon Bedrock Models › Model inference geography | Off; Global | The shipped defaults. Change them in a copy of the profile if your policy needs them. |

The consent request it posts in the meeting chat, before the reply line the
Virtual Participant adds:

> {LMA_USER} would like to record this meeting ({meeting}) with Live Meeting
> Assistant: its audio, the meeting chat and a transcript of what is said. An AI
> summary and whiteboard notes are written from it, and the organizer's team is
> offered live guidance during the meeting. The recordings, transcript and
> summary are kept for the retention period this deployment sets, 90 days by
> default, unless the meeting is deleted sooner. LMA also keeps a record of this
> request and of each reply, with screenshots of the meeting chat and
> participant list. Nothing is recorded or transcribed until everyone present
> has agreed.

followed, when the meeting's video is recorded, by the video sentence: *Video of
the meeting, including shared screens and any visible camera feeds, is also
recorded.* The request names the retention period as "the retention period this
deployment sets, 90 days by default" because the periods are stack parameters,
which no preset can set: if the deployment sets another period, change the text
in a copy of the profile to name it.

The text a person agrees to when consenting in advance, from a meeting's consent
link or on **My consents**, with `{scope}` filled in with what the consent covers
(one meeting, the organizer's meetings, or every meeting on the deployment the person
is listed for, until its last day):

> I agree that {organizer} may use Live Meeting Assistant, an AI meeting
> assistant, to record and transcribe {scope}. It records what I say, what I
> type in the meeting chat and, where the meeting's video is recorded, my camera
> feed and any screen I share. An AI summary and whiteboard notes are written
> from each meeting, and the organizer's team is offered live guidance during
> it. The recordings, transcript and summary are kept for the retention period
> this deployment sets, 90 days by default, unless the meeting is deleted
> sooner. Each meeting is shared with the people on its participant list, who
> can open a read-only page of it in LMA. LMA keeps a record of this consent for
> that retention period after it ends, and a record of each meeting's consent
> request and replies, with screenshots of the meeting chat and participant
> list. I can withdraw this consent at any time on the My consents page, and I
> can still object during any meeting.

It says how long the meetings are kept as the request does, and that the record of the
consent is kept for that period after the consent ends (`MeetingRecordExpirationInDays`
after it expires or is withdrawn; see
[Withdrawing](meeting-consent.md#withdrawing)).

The [meeting export](meeting-export.md) of a meeting summarized with the
`engagement-full-record` profile carries its action items, the links shared in
the chat, its key frames, and the decisions and risks listed in its summary.

For this preset, set these stack parameters when the stack is deployed or
updated:

1. **Meeting video on.** Keep `EnableVideoRecording` at `true`, the default.
   With it `false` no client records video and no key frames are kept, whatever
   the settings say. With it `true` the transcriber runs as one task
   (`TranscriberDesiredTaskCount` 1, no transcriber auto scaling); see
   [CloudFormation Parameters](cloudformation-parameters.md).
2. **Retention.** Set `MeetingRecordExpirationInDays`,
   `TranscriptionExpirationInDays` and `AudioRecordingExpirationInDays` to the
   period the consent request names: 90 days each is recommended, and is the
   default. The meeting record, with its summary, follows the first; the
   transcript, the whiteboards and the key frames the second; the audio and
   video recordings the third. The Retention section of the Configuration page
   can shorten the first two, never lengthen them.
3. **No self sign-up, MFA, logging and account isolation** as for the
   Team-hosted preset, under [Settings no preset can set](#settings-no-preset-can-set).

## The Full record, transcript deleted (external meetings) preset

The [Full record preset](#the-full-record-external-meetings-preset) without the
transcript. It records and keeps what that preset keeps, and deletes the
transcript 15 minutes after the summary is written, keeping what is drawn from
it: the summary, the whiteboards, the files and links shared in the meeting
chat, the key frames and the recordings. Its consent request and its advance
consent text say so in the `{retention}` sentences LMA writes from the
Retention settings and the stack's retention periods (see
[The retention placeholder](meeting-consent.md#the-retention-placeholder)), so
they stay right if the deployment's periods are not the 90-day defaults. It
also turns **Virtual Participant › Capture chat attachments** on, so the files
shared in a Zoom or Teams chat are kept, which the Full record preset leaves
off. Every other setting is the Full record preset's, with the same
consequences.

| Area | Setting | Value | Why |
|---|---|---|---|
| Consent | Meeting Consent › Consent mode; Meeting Consent › Consent rule (opt-in) | Opt-in; Each participant consents | Nothing is recorded or transcribed until every participant present has consented. |
| | Meeting Consent › Allow a different choice per meeting | Off | A meeting cannot switch to the owner attesting for everyone. |
| | Meeting Consent › Streaming clients without a consent step | Refuse the meeting | A client that cannot ask for consent does not capture. |
| | Meeting Consent › Virtual Participant leaves after an objection | On | An objection ends the Virtual Participant's part in the meeting. |
| | Meeting Consent › Keep evidence screenshots | On | The consent record keeps the evidence of each reply, as the request says. |
| | Meeting Consent › Consent request text (opt-in) | `{LMA_USER} would like to record this meeting ({meeting}) with Live Meeting Assistant` | As the Full record preset's, with `{retention}` where that one names the retention period, so the request says what is deleted and what is kept, and for how long, as the deployment's settings and stack parameters say; quoted below. |
| | Meeting Consent › Video sentence | Shipped sentence | Added to the request whenever the meeting's video is recorded, so the request names video only when it is. |
| | Meeting Consent › Longest consent given in advance, in days | 180 | As in the Team-hosted preset. |
| | Meeting Consent › Consent text (given in advance) | `I agree that {organizer} may use Live Meeting Assistant, an AI meeting assistant, to record and transcribe {scope}` | As the Full record preset's, with the same `{retention}`; quoted below. |
| Recordings | Meeting Recording › Record meeting audio | On | The meeting's audio is kept. |
| | Meeting Recording › Record screen video from streaming clients | On | A streaming client's screen video is kept where its user turns it on. Under this preset's consent rule a meeting is captured by a Virtual Participant, so this matters only for a copy of the profile that allows other clients. |
| | Meeting Recording › Record Virtual Participant meeting video | On | The meeting's video, including shared screens, and its key frames are kept, where `EnableVideoRecording` is `true`. |
| | Virtual Participant › Add the meeting chat to the transcript | On | The chat is part of the meeting's record. |
| | Virtual Participant › Capture chat attachments | On | Files shared in the meeting chat (Zoom, Teams) are kept with the record. They are kept when the transcript is deleted. |
| Retention | Retention › Delete the transcript after the summary | 15 minutes after the summary | The transcript is kept only while it is used: by the meeting assistant during the meeting and by the summary at its end, and for 15 minutes after the summary to read or download it. |
| | Retention › What the transcript deletion removes | Only the transcript itself | The deletion removes the transcript, its files, the live guidance drawn from it and any prepared download archive. The whiteboards (still editable by people), the chat attachments and the links shared in the chat are kept; see [What the transcript deletion removes](transcript-deletion.md#what-the-transcript-deletion-removes). |
| | Retention › Delete the recordings after the summary | Off | The recordings are kept until they expire under `AudioRecordingExpirationInDays`. |
| Participant use | Meeting Assistant › Participant use: who may ask | Off | As in the Team-hosted preset; see [Who may ask](#who-may-ask). |
| | Meeting Assistant › Participant use | Current meeting only | As in the Team-hosted preset. |
| | Meeting Assistant › Participant use: meeting context and checklist | None | As in the Team-hosted preset. |
| Knowledge | Meeting Assistant › Web search; Meeting Assistant › MCP servers | Off; Off | As in the Team-hosted preset. |
| | Meeting Assistant › Live guidance › On for new meetings | On | The people running a meeting are offered live guidance in the meeting page's Live panel, never in the meeting chat and never to its guests. |
| | Meeting Assistant › Whiteboards › On for new meetings | On | The assistant keeps the meeting's [whiteboards](meeting-whiteboards.md) up to date for the people running it. Each run is a model call billed to the meeting; a meeting can turn it off. |
| Sharing | Meeting Sharing › Share meetings with their listed participants | On | As in the Team-hosted preset; see [Guests and the participant list](#guests-and-the-participant-list). |
| Summaries | Meeting Processing › Default summary profile for new meetings | `engagement-full-record` | New meetings are summarized with action items, decisions, risks and constraints, the chat's highlights, the links and files shared in the chat, and what was shared on screen; see [The shipped profiles](transcript-summarization.md#the-shipped-profiles). |
| Other | Amazon Transcribe › Redact personal information; Amazon Bedrock Models › Model inference geography | Off; Global | The shipped defaults. Change them in a copy of the profile if your policy needs them. |

With every retention period at 90 days, its consent request reads, before the
reply line the Virtual Participant adds and, when the meeting's video is
recorded, the video sentence:

> {LMA_USER} would like to record this meeting ({meeting}) with Live Meeting
> Assistant: its audio, the meeting chat and a transcript of what is said. An AI
> summary and whiteboard notes are written from it. The organizer's team is
> offered live guidance during the meeting. The transcript and the chat lines in
> it are deleted 15 minutes after the summary is written. The summary, the
> notes, the recordings, the shared files and the links shared in the chat are
> kept for 90 days, unless the meeting is deleted sooner. LMA also keeps a record of this request and of each
> reply, with screenshots of the meeting chat and participant list. Nothing is
> recorded or transcribed until everyone present has agreed.

and the text a person agrees to in advance:

> I agree that {organizer} may use Live Meeting Assistant, an AI meeting
> assistant, to record and transcribe {scope}. It records what I say, what I
> type in the meeting chat and, where the meeting's video is recorded, my camera
> feed and any screen I share. An AI summary and whiteboard notes are written
> from each meeting. The organizer's team is offered live guidance during it.
> The transcript and the chat lines in it are deleted 15 minutes after the
> summary is written. The summary, the notes, the recordings, the shared files
> and the links shared in the chat are kept for 90 days, unless the meeting is
> deleted sooner. Each meeting
> is shared with the people on its participant list, who can open a read-only
> page of it in LMA. LMA keeps a record of this consent for as long as it keeps
> a meeting's summary, counted from when the consent ends. It also keeps a
> record of each meeting's consent request and replies, with screenshots of the
> meeting chat and participant list. I can withdraw this consent at any time on
> the My consents page. I can still object during any meeting.

Set the stack parameters as for the Full record preset. Once a meeting's
transcript is deleted, its meeting page, [meeting export](meeting-export.md)
and Everything archive have no transcript and no participant list, and keep
the summary, the whiteboards, the shared files and the links. Regenerating the
summary is refused, since there is no transcript to write it from.

## Settings no preset can set

These are stack parameters, or are not part of LMA, so they are set when the
stack is deployed or updated, or in the account. For a team-hosted deployment:

1. **Meeting video off.** Set `EnableVideoRecording` to `false`, so no
   Virtual Participant, Desktop Capture App, Stream Audio/Video page or browser
   extension records video and no key frames
   are taken. Key frames exist only where video is recorded; where it is, their
   items are kept as long as the transcript and their images follow
   `TranscriptionExpirationInDays`.
2. **Transcripts kept for 90 days, then deleted.** `TranscriptionExpirationInDays`
   and `MeetingRecordExpirationInDays` are 90 by default. The Retention section
   of the Configuration page can shorten them, never lengthen them; see
   [Retention controls](privacy-and-data-handling.md#retention-controls).
   `AudioRecordingExpirationInDays` covers any recording made anyway.
3. **No self sign-up.** Leave `AllowedSignUpEmailDomain` empty, so the web UI
   offers no sign-up: an Admin creates users from
   [User Management](user-management.md), and a meeting's owner can create
   Participant accounts only for the people on that meeting's participant list
   (see [Guests and the participant list](#guests-and-the-participant-list)).
   Guests from other organizations need an LMA account only to read a meeting
   shared with them or to consent in advance.
4. **Multi-factor authentication.** The stack does not configure MFA on its
   Amazon Cognito user pool. We recommend turning it on for the user pool in the
   Amazon Cognito console. Whether a later stack update keeps a setting made in
   the console has not been verified, so check it after every stack update.
5. **No IP allowlist for the web UI.** The stack has no setting that restricts
   the web UI by IP address. `ApiAllowedIPv4Ranges` applies only to the LMA REST
   API (`ApiBaseUrl`; see [WAF](infrastructure-and-security.md#waf-web-application-firewall)),
   and `CloudFrontAllowedGeos` restricts the web UI by country, not by address.
6. **Logging.** Keep `LogLevel` at `INFO` or `WARN`; `DEBUG` logs meeting content.

## Isolating a team-hosted account

- **A dedicated AWS account.** Deploy the team-hosted LMA in an account that
  runs nothing else, so that nothing else in it can read the meetings table, the
  recordings bucket or the logs, and so its IAM permissions can be reviewed on
  their own.
- **AWS CloudTrail on**, with the trail's logs kept outside the account or
  protected from change, so access to the meeting data is on record.
- **Console access** only for the people who operate the deployment. Anyone with
  broad IAM permissions in the account can read every meeting directly,
  whatever LMA's own access rules say, and can run
  [`lma meetings delete`](lma-cli.md#lma-meetings-delete--delete-meetings-by-label).
- **The LMA Admin group** only for the same people: an Admin reads and searches
  every meeting.
- Amazon Bedrock model invocation logging, if the account turns it on, logs
  every prompt, including whole transcripts; see
  [Copies that follow their own lifetime](privacy-and-data-handling.md#copies-that-follow-their-own-lifetime).

## What the meeting platform's administrators may need to allow

The Virtual Participant joins a meeting as a participant from outside the
meeting's organization, under the display name **Virtual Participant › Display
name** gives it. When the meeting belongs to the other organization, its
platform administrators may need to allow that:

- **Zoom.** Participants from outside the account may join; a meeting that only
  admits signed-in Zoom users needs the LMA user's saved Zoom credentials (see
  [Zoom credentials](zoom-credentials-and-join-reliability.md)). A waiting room
  holds the Virtual Participant until someone admits it.
- **Microsoft Teams.** Anonymous participants may join the meeting, and the
  lobby holds them until admitted unless *Who can bypass the lobby* lets them
  in. The Azure Communication Services join has tenant settings of its own; see
  [Teams through Azure Communication Services](teams-acs-sdk.md).
- **Google Meet.** The meeting's access setting admits guests who are not in
  the organization, after someone in the meeting lets them in.
- **Webex.** Guests may join the meeting. Each-participant consent cannot be
  granted on the Webex join, so under the Team-hosted preset a Webex meeting is
  not transcribed.

In every case, tell the other organization before the meeting that LMA will
join and what it keeps, so that their participants can expect the consent
request in the chat.

## Deploying in the customer's account on day one

The deployment takes about 35 to 40 minutes, so it can run on the first day of
a project. Before it starts, the customer's account needs:

- an IAM principal allowed to deploy the stack, or a
  [CloudFormation service role](cloudformation-service-role.md);
- access to the [Amazon Bedrock models](prerequisites-and-deployment.md#amazon-bedrock-model-access)
  LMA uses, in the chosen Region;
- the decisions in [The Customer account preset](#the-customer-account-preset),
  and the stack parameters in [Settings no preset can set](#settings-no-preset-can-set),
  made with the customer.

Then deploy with `ConfigurationPreset` set to `customer-account`; see
[Prerequisites & Deployment](prerequisites-and-deployment.md).

The customer's security review can start before that, from material the
repository already has: the threat model in `threat-modeling/` (its executive
summary and implementation guide are under `threat-modeling/deliverables/`),
[Privacy and Data Handling Controls](privacy-and-data-handling.md), which lists
every kind of data LMA stores, where, for how long and what controls it, and
[Infrastructure & Security](infrastructure-and-security.md).

## Moving from one model to the other

When an organization's project moves from the team-hosted deployment to its own
account:

1. **Export what has to move**, if anything. Each meeting's
   [meeting export](meeting-export.md) holds its transcript, summary and the rest
   of its record as one file, from **Download › Meeting export (.json)** on the
   meeting page or the MCP `get_meeting_export` tool.
2. **Delete that organization's meetings** from the team-hosted deployment. Give
   its meetings a [label](meeting-context-and-checklist.md) when they are
   scheduled, for example `engagement=acme`, and then:

   ```bash
   # Lists what would be deleted; nothing is deleted
   lma meetings delete --label engagement=acme --user-name admin@example.com

   # Deletes it
   lma meetings delete --label engagement=acme --user-name admin@example.com --confirm
   ```

   As an Admin, the command deletes every user's matching meetings; as anyone
   else, only their own. Each meeting goes through the same deletion as the
   meetings list, so its transcript, summary, key frames, recordings, consent
   record, notifications and archives are removed with it. A meeting still in
   progress is skipped. See
   [`lma meetings delete`](lma-cli.md#lma-meetings-delete--delete-meetings-by-label).
   Then delete that organization's Participant accounts on the
   [User Management](user-management.md) page; deleting an account also
   withdraws the consents it gave in advance.
3. Deleting does not reach the copies listed in
   [Copies that follow their own lifetime](privacy-and-data-handling.md#copies-that-follow-their-own-lifetime):
   in particular, the DynamoDB tables' point-in-time recovery can restore a
   deleted item for `MeetingDataPointInTimeRecoveryDays` days (35 by default; 0
   turns it off), and downloads stay where they were saved.

## Related

- [Configuration Guide › Configuration presets](configuration-guide.md#configuration-presets)
- [Meeting Consent](meeting-consent.md)
- [Meeting Assistant › Who may ask](meeting-assistant.md#who-may-ask)
- [Privacy and Data Handling Controls](privacy-and-data-handling.md)
- [User-Based Access Control](user-based-access-control.md)
- [Infrastructure & Security](infrastructure-and-security.md)
- [LMA CLI](lma-cli.md)
