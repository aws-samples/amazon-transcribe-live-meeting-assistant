---
title: "Meeting Consent"
deployment: [cloud, local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Meeting Consent

LMA can tell a meeting's participants that the meeting is being recorded and
transcribed, and can wait for them to agree before it records or transcribes
anything. Whether it does either is the **consent mode**, set for the whole
deployment on the Configuration page and, where the deployment allows it,
chosen again for a single meeting when the meeting starts. What participants
replied, who attested on their behalf, and any screenshots kept as evidence are
stored on the meeting in a **consent record**, beside its transcript.

The record is supporting evidence of what was said in the meeting. It is not a
legal determination that consent was given, and LMA does not decide which
rules apply to a meeting: recording and transcription laws differ between
countries, states and organisations, some require every party's consent and
some only one party's, and some set requirements a chat reply does not meet.
Choose the mode with whoever advises your organisation on those rules. Nothing
on this page is legal advice.

See also [Privacy and Data Handling Controls](privacy-and-data-handling.md),
which brings together the consent options, what LMA stores and for how long,
and the deletion controls.

**Current state:** the consent settings, the consent record and its API, the
evidence check and the meeting page's Consent section are in place. The
**Virtual Participant** runs the consent flow: it posts the notice in the
meeting chat, reads the replies typed there or said aloud, and withholds or
stops recording and transcription accordingly (see
[Virtual Participant](#virtual-participant)).
**Stream Audio/Video** and the **Desktop Capture App** run it too: they show the
notice, ask the user to confirm, and the WebSocket transcriber records that on
the meeting and withholds or stops recording and transcription accordingly (see
[Stream Audio/Video and the Desktop Capture App](#stream-audiovideo-and-the-desktop-capture-app)).
The browser extension runs it as well (see [Meeting consent](browser-extension.md#meeting-consent)); how the
transcriber treats a client that shows no consent step is a setting. See
[Flows by capture method](#flows-by-capture-method).
A person on a meeting's participant list can also consent before the meeting, signed in to LMA, and withdraw it on the **My consents** page (see
[Consent given in advance](#consent-given-in-advance)).

:::local
In a local deployment, meeting consent is on from the first start, in **Notify**
mode: the Virtual Participant posts the notice when it joins, and Stream Audio/Video
asks you to confirm before it streams. The evidence screenshots the Virtual
Participant takes are kept with the meeting; those sent by Stream Audio/Video are
not. Change the mode on the **Configuration** page as on a stack. See
[Local Deployment › Meeting consent](local-deployment.md#meeting-consent).
:::

## The three modes

| Mode | What participants see | When the meeting is recorded and transcribed |
|---|---|---|
| **Off** | Nothing | Always. This is how LMA behaves when consent has never been set up, and the shipped default. |
| **Notify** | A notice that the meeting is recorded and transcribed, and how to object | From the start, until a participant objects. An objection stops recording and transcription, and is recorded. |
| **Opt-in** | A request to agree, with the phrase to reply | Not until the consent rule below is met. An objection from anybody stops it again. Nothing is recorded or kept before then. A Virtual Participant still sends the meeting audio to the transcription engine while it waits, only to hear replies said aloud, unless **Read spoken replies** is off; see [Spoken replies](#spoken-replies). |

An opt-in meeting is granted by one of two **consent rules**:

- **Each participant consents.** Every participant listed as present has
  replied with consent. A participant who joins later and has not replied
  withholds recording and transcription again until they do.
- **The meeting owner attests that everyone agreed.** The person who owns the
  meeting in LMA confirms that everyone agreed: out loud, in the chat, or in the
  invitation's terms. An objection from any participant still stops recording
  and transcription, whatever the owner attested.

Under either rule, an opt-in meeting is granted only once its **notice has been
recorded as posted** in the meeting (`NoticePostedAt` on the record). This
holds even when everyone present is already covered by a
[consent given in advance](#consent-given-in-advance), has consented aloud, or
the owner has attested: until the notice is in the meeting, the people in it
have not been asked. A notice that can never be posted therefore leaves the
meeting withheld; see
[When the notice cannot be posted](#when-the-notice-cannot-be-posted).

## Status, and when a meeting may be captured

Each meeting's consent record has a **status**, worked out again every time
something is recorded on it:

| Status | Meaning |
|---|---|
| `not_required` | The meeting runs in mode Off, or its consent was never started. |
| `pending` | Notify: the notice has not been recorded as posted yet. Opt-in: the rule is not met yet, or the notice has not been recorded as posted yet. |
| `granted` | Notify: the notice was posted and nobody has objected. Opt-in: the rule is met, the notice was recorded as posted, and nobody has objected. |
| `objected` | A participant's latest reply is an objection. |

The record also says whether the meeting **may be recorded and transcribed
now** (`CaptureAllowed`), and this is the one value a capture client acts on:

- **Opt-in:** only while the status is `granted`.
- **Notify:** unless the status is `objected`.
- **Off:** always.

A meeting with no consent record is judged by the deployment's mode: in a
deployment whose mode is opt-in it may not be captured until its consent has
been started and granted, because the absence of a record is not consent.

Every change of status, or of whether the meeting may be captured, is added to
the record's **status history** with the time and a short reason ("1
participant objected", "every participant consented"), so the record shows when
recording stopped and resumed as well as why. An opt-in meeting whose rule is
met but whose notice is not recorded yet is `pending` with the reason *"…, but
the consent notice has not been recorded as posted in the meeting"*; the entry
is added when the status or `CaptureAllowed` changes, so a meeting that was
already `pending` for another reason keeps that entry until it is granted.

## How a reply is read

A participant's reply — a chat message, or something said in the meeting — is
read as consent or as an objection by the phrases in the Meeting Consent
settings:

- It is an **objection** when it contains one of the objection phrases as whole
  words, ignoring case, punctuation and spacing.
- Otherwise it is **consent** when it contains one of the consent phrases.
- Objections are looked for first, so "I do not consent" is an objection
  although it contains "consent", and "I agree, but I object to the recording"
  is an objection.
- Anything else is neither, and is not recorded.

The Virtual Participant reads the meeting chat and speech by its own rules: a
consent is a consent phrase as the whole message, or `LMA` followed at once by
a consent phrase anywhere in a message of up to 200 characters; a typed
objection may be part of a message of up to 200 characters; only text outside
quotation marks is searched; and a spoken reply counts only when it is
addressed to LMA. See
[Replies in the chat](#replies-in-the-chat) and
[Spoken replies](#spoken-replies).

Each participant's **latest** reply is the one that counts: somebody who
objected and then consented has consented, and the other way round. A consent
given in advance counts only while the participant has no other reply (see
[In the meeting](#in-the-meeting)). Replies are
matched to participants by their display name in the meeting, compared without
regard to case or extra spacing.

## The Meeting Consent settings

An Admin sets the deployment's default in the **Meeting Consent** section of
**Configuration ▸ Configuration** (see the [Configuration Guide](configuration-guide.md)).
A saved change applies to meetings whose consent starts after the save; a
meeting already under way keeps the mode and rule it started with.

The configuration presets set these settings together with the related
retention and privacy ones: **Internal meetings – notify participants** sets
Notify, and **Regulated – consent required, transcript not retained** sets
Opt-in with the each-participant rule, a stricter choice only per meeting,
clients without a consent step refused and the Virtual Participant leaving
after an objection. Under Regulated, Stream Audio/Video and the Desktop Capture App
cannot collect each participant's consent, so Start is refused from them (see
[Stream Audio/Video and the Desktop Capture App](#stream-audiovideo-and-the-desktop-capture-app)),
and a Virtual Participant on the
Webex join never meets the each-participant rule and cannot move to
owner-attests, so its meeting is not transcribed (see
[What each platform supports](#what-each-platform-supports)). Nothing is recorded or
kept before consent under Regulated; while it waits a Virtual Participant
listens for spoken replies, so the meeting audio is processed by the
transcription engine and only the reply events are kept, unless **Read spoken
replies** is off. No preset sets **Read spoken replies**, so applying one leaves
it as it is.
**Regulated – notify with opt-out, transcript not retained** sets the same as
Regulated except the mode, which is Notify: capture runs from the start and
stops when a participant objects, and a meeting may use Notify or the stricter
Opt-in, not Off. Notify and objections work on every Virtual Participant join,
and Stream Audio/Video and the Desktop Capture App run their notify step and capture
from Start, while clients without a consent step are still refused (see
[Clients without a consent step](#clients-without-a-consent-step)). **Standard** puts
back the shipped defaults. Apply one from
the editor's **Actions ▸ Apply a preset…**, or choose one at deploy time with
the `ConfigurationPreset` stack parameter; see
[Configuration presets](configuration-guide.md#configuration-presets).

| Setting | Meaning | Shipped default |
|---|---|---|
| Consent mode | Off, Notify or Opt-in | Off |
| Consent rule (opt-in) | Each participant consents, or the meeting owner attests | Each participant consents |
| Notice text (notify) | The notice a notify meeting posts | "{LMA_USER} is using Live Meeting Assistant to record and transcribe this meeting ({meeting}). If you do not agree, say so, and recording and transcription will stop." |
| Consent request text (opt-in) | The request an opt-in meeting posts | "{LMA_USER} would like to record and transcribe this meeting ({meeting}) with Live Meeting Assistant. Nothing is recorded or transcribed until everyone has agreed." |
| Video sentence | Added to the end of the notice or consent request whenever the meeting's video is recorded, by any client (see [When video is recorded](#when-video-is-recorded)); shown, posted or spoken with the notice and recorded with it | "Video of the meeting, including shared screens and any visible camera feeds, is also recorded." |
| Consent phrases | Comma-separated phrases read as consent | I consent, I agree, I accept |
| Objection phrases | Comma-separated phrases read as an objection | I object, I do not consent, I don't consent, I do not agree, I don't agree, do not record, don't record, stop recording |
| Allow a different choice per meeting | Whether a meeting may be started with another mode, rule or notice | On |
| Keep evidence screenshots | Whether evidence images stay with the meeting. Off: each image is deleted once its check is stored, and the Virtual Participant stores only images it has checked automatically, so it keeps no participant-list screenshots and none for objections recorded in LMA or said aloud (see [Evidence screenshots](#evidence-screenshots)) | On |
| Evidence check model | The Amazon Bedrock vision model that checks evidence images; see [Checking evidence with a vision model](#checking-evidence-with-a-vision-model) | Amazon Nova Lite |
| Streaming clients without a consent step | What the WebSocket transcriber does, in Notify or Opt-in, with a meeting from a client that shows no consent step: **Accept with a warning** (captured as before, with no consent record, and a warning logged) or **Refuse** (not recorded or transcribed, and the client is told why). When the consent settings cannot be read, such a meeting is refused whichever is chosen. See [Clients without a consent step](#clients-without-a-consent-step) | Accept with a warning |
| Uploaded recordings | Whether **Upload Audio** accepts a recording, whatever the mode: **Allow** (the recording was made outside LMA, so an upload relies on the consent obtained when it was recorded, which the uploader confirms) or **Refuse uploads**. See [Uploaded recordings](#uploaded-recordings) | Allow |
| Virtual Participant leaves after an objection | Whether a Virtual Participant leaves the meeting after any objection, rather than staying in it without recording: one typed in the chat or said aloud, one recorded in LMA (**Record an objection**, or `recordMeetingConsentEvent`), and a consent given in advance that is withdrawn during the meeting. See [Objections](#objections) | Off |
| Read spoken replies | Whether a Virtual Participant also reads consent replies and objections said aloud and addressed to LMA, sending the meeting audio to the transcription engine while consent is awaited, or reads the chat only; see [Spoken replies](#spoken-replies) | On |
| Read spoken replies from the meeting's captions | With **Read spoken replies** on: whether a Virtual Participant on Google Meet or Teams in the browser also turns the meeting's live captions on for itself, hidden, and reads spoken replies there as a second signal, keeping an image of the matched caption line as the reply's evidence. Off: spoken replies are read by its own listening only. See [Replies read from the meeting's captions](#replies-read-from-the-meetings-captions) | On |
| Allow consent given in advance | Whether a person on a meeting's participant list can consent before the meeting from its consent link, and manage it on My consents, and whether a Virtual Participant's meeting counts it for an attendee matched to the list. Off: no new one can be given and none is counted in a meeting; each person can still read and withdraw their own. See [Consent given in advance](#consent-given-in-advance) | On |
| Longest consent given in advance, in days | How far ahead a consent for an organizer's meetings may run, and how long a consent for one meeting counts: 1 to 365 | 365 |
| Consent text (given in advance) | The text a person agrees to, kept exactly with each consent; `{organizer}`, `{meeting}`, `{scope}` and `{retention}` are filled in | "I agree that {organizer} may record and transcribe {scope} with Live Meeting Assistant, including what I say, what I type in the meeting chat and, where the meeting's video is recorded, my camera feed and any screen I share. I can withdraw this consent at any time on the My consents page, and I can still object during any meeting." |
| Keep sign-in device details with consents given in advance | Whether a consent given in advance also keeps the request's IP address and the browser's user agent | Off |

In the two texts, `{LMA_USER}` is the person using LMA in the meeting,
`{meeting}` the meeting's name, and `{consent_phrase}` and `{objection_phrase}`
the first phrase of each list. `{retention}`, in these two texts and in the
consent text given in advance, says what is kept, for how long, and what is
deleted after the summary; see [The retention placeholder](#the-retention-placeholder).
Any other text in braces is posted as written.
The shipped texts say nothing about how to reply, because each capture method
reads replies in its own way: a Virtual Participant posts one line after the
notice that gives the reply in the form it reads (see
[How the Virtual Participant asks for replies](#how-the-virtual-participant-asks-for-replies)),
and Stream Audio/Video and the Desktop Capture App show the notice to the LMA user,
who confirms how everyone agreed. A customised text is posted as written,
placeholders filled in, and the Virtual Participant's line still follows it, so
a text customised before this line existed and that carries its own reply
instruction gives both.

With **Allow a different choice per meeting** off, a meeting may still be
started with a *stricter* choice than the default — opt-in in a notify
deployment, or each participant in an owner-attests deployment — but not a less
strict one, and not with its own notice text.

The settings are read when they are needed, with no cache, because they decide
whether a meeting may be captured. If they cannot be read, starting a meeting's
consent fails rather than falling back to off, and so does reading a meeting
that has no consent record; a meeting with a record is read without the
settings, since its record decides its own gate. A streaming client that sends
no consent step is refused while they cannot be read; see
[Clients without a consent step](#clients-without-a-consent-step).

### The retention placeholder

`{retention}` is filled with sentences LMA writes from the **Retention**
settings and the stack's retention periods, so a notice or a consent text does
not have to repeat them, and stays right when they change. It names what a
meeting keeps as a participant knows it: the summary, the notes (the
whiteboards), the transcript, the recordings and the shared files (the chat
attachments). It names the shared files only when **Virtual Participant ›
Capture chat attachments** is on, since otherwise a meeting keeps none. When
only the transcript itself is deleted, it also names the links shared in the
chat, which the deletion keeps on the meeting record for the meeting record's
period. It says first what is deleted after the summary, and when, then what
is kept, and for how long:

- **Delete the transcript after the summary** and **Delete the recordings
  after the summary** give the deletions. With **What the transcript deletion
  removes** at **The transcript and everything drawn from it**, the notes and
  the shared files are deleted with the transcript.
- **Days to keep meeting records** gives the summary's period, and **Days to
  keep transcript segments** that of the transcript, the notes and the shared
  files, at most the meeting record's. Each is at most its stack parameter.
- `AudioRecordingExpirationInDays` gives the recordings' period.

For example, with the transcript deleted 15 minutes after the summary,
**Only the transcript itself** kept, the recordings kept, chat attachments
captured and every period at 90 days:

> The transcript and the chat lines in it are deleted 15 minutes after the
> summary is written. The summary, the notes, the recordings, the shared files
> and the links shared in the chat are kept for 90 days, unless the meeting is
> deleted sooner.

With nothing deleted after the summary, chat attachments captured and every
period at 90 days:

> The summary, the notes, the transcript, the recordings and the shared files
> are kept for 90 days, unless the meeting is deleted sooner.

The meeting consent resolver fills the placeholder in the notice it records
for a meeting, and the advance consent resolver in the text a person agrees
to. A capture client that shows the notice itself (Stream Audio/Video, the
browser extension and the Desktop Capture App) is given the sentences with the
notice by the WebSocket transcriber (`retentionText`), which reads them from
`getMeetingConsentDefaults`; a Virtual Participant reads them there too before
it posts the notice. When the sentences cannot be read, the placeholder and
the space before it are left out, and the rest of the text is shown or posted
as written. The sentences are read when the text is shown, so a meeting, or a
consent given in advance, keeps the sentences it was given with.
### When video is recorded

Whenever a meeting's video is recorded, the notice (or the consent request in
Opt-in) ends with the **Video sentence** setting, so the participants are told,
and the notice the meeting's consent record keeps says so. The same setting is
used by every client:

- **Virtual Participant**, when it records the meeting's video: its **Record
  meeting video** toggle is on, Meeting Recording › Record Virtual Participant
  meeting video is on and the deployment records video (`EnableVideoRecording`).
  The notice it posts and records then ends with the sentence (it asks the
  consent API for it with `IncludesVideo` on `startMeetingConsent`); with any of
  the three off, the notice has no video sentence (see
  [Meeting Video Recording](virtual-participant.md#meeting-video-recording)).
- **Desktop Capture App** (macOS and Windows), when **Also record screen
  video** is on and the transcriber takes screen video.
- **Stream Audio/Video page** and **browser extension**, while their **Also
  record screen video** switch is on.

The streaming clients read the sentence from the transcriber's
`CONSENT_SETTINGS` answer (`videoNoticeText`), and use the shipped sentence
with a transcriber that does not send it. On the Stream Audio/Video page and in
the extension, the video switch is fixed once the notice has been copied,
posted from the panel or confirmed as given, so the notice the meeting was
given and the one the record keeps say the same thing about video.

## On the meeting page

The meeting page's header names the consent setting that applied to the
meeting and its status (*Consent Opt-in · granted*), or *Consent enforcement
off* for a meeting whose consent was off or never started; selecting it opens
the record. The **Details** tab's **Capture and processing** section shows the
same setting with the status. While a live meeting in notify or opt-in mode has
recording and transcription withheld, a warning above the tabs says that
transcription is paused until consent is recorded (or that a participant
objected), from 30 seconds after the meeting started, with a link to the record.

A meeting whose consent was in notify or opt-in mode has a **Consent** section
on its **Details** tab. It shows:

- the **mode** and, for opt-in, the **rule**;
- the **status**, and whether the meeting may be **recorded and transcribed**
  now (*Allowed* or *Withheld*);
- the **notice** posted, and when it was first posted. An opt-in meeting whose
  notice is not posted yet reads *"Not posted yet. Recording and transcription
  stay withheld until the notice is recorded as posted in the meeting."*;
- the **participants**: everyone listed as present, then anybody else who was
  listed or replied, each with their latest reply (*Consented*, *Objected* or
  *No reply*). The seats a Virtual Participant lists for people it has counted
  but not yet seen by name (*Unidentified participant 1*, …; see
  [Who is present](#who-is-present)) are not people, so they are not listed one
  by one: while any are present they are shown as one line, *"2 participants
  not yet identified"*, and a seat that is no longer present is not shown. An
  objection recorded for *Unidentified participant* (a reply with no sender) is
  a participant's reply, and is listed with it;
- the owner's **attestation**, when there is one;
- the **evidence** images as thumbnails, each with what it was taken for and,
  when it has been checked, the vision model's verdict (shown as *Image check:*
  *Confirmed*, *Not visible in the screenshot* or *Contradicts the record*,
  because it compares that image with the replies on record when it was taken)
  with one sentence saying why, the participants whose typed reply is not
  visible (*"Typed reply not visible for: Bo Chen"*), and those whose consent
  was said aloud or entered in LMA and so is not expected in the image
  (*"Consented aloud or in LMA, so not expected in this image: Bo Chen"*). The
  model, its confidence, its own summary and the tokens used are under **Check
  details**. A check stored by an earlier version shows its old verdict marked
  *(older check)* (see
  [Checking evidence with a vision model](#checking-evidence-with-a-vision-model)).
  A chat image not checked yet says *Image check: not run*, and a
  participant-list image, which is never checked automatically, says *"Not
  checked: participant lists are kept as a record"*. Selecting one opens it
  full size;
- a **timeline** of everything, oldest first: consent started, notices posted,
  replies and attestations, and each change of status with its reason. Replies
  are placed by when LMA recorded them, the order the status is decided in.
  Each reply is one line saying who replied, how (typed in the meeting chat,
  said aloud, entered on the meeting page, or given in advance), and the words,
  with a link to each screenshot taken for it (*"Bo Chen objected, typed in the
  meeting chat: "LMA, I object" · screenshot · participant list"*). A spoken
  reply linked to the transcript line it was read from says so (*"…, said
  aloud, from its transcript line: …"*), and a spoken reply says which signals
  confirmed it: LMA's listening, the meeting's captions, or both (*"Bo Chen
  consented, said aloud, confirmed by LMA's listening and the meeting's
  captions: "LMA, I consent." · caption line"*; see [Replies read from the
  meeting's captions](#replies-read-from-the-meetings-captions)). A reply
  recorded before signals were recorded says neither. A screenshot deleted after its check
  is named as such instead of linked. Images stored before images named their
  event are not linked from the timeline, only listed under Evidence.

If the record cannot be read when the page opens, the section says so rather
than disappearing, and the summary download has no record to include until one
is read. If a later read fails, the section shows the error above the last
record read, and the download carries that record.

The images are shown through links signed for whoever opened the page, after
the same access check as the transcript, and last an hour. An image that has
expired (see [What is stored](#what-is-stored)) or was deleted after its check
is shown as such, with its entry and check. The section updates
as the record changes, whoever changed it. A meeting whose consent was never
started, or ran in mode off, shows no section.

Three actions, each offered only to the people the backend lets do it:

- **Record an objection** — the owner, anyone the meeting is shared with, and
  Admins. Enter the participant's display name and, optionally, what they said.
  It is recorded as source `ui` under your username, and stops recording and
  transcription in a notify or opt-in meeting until that participant consents.
- **Attest that everyone agreed** — the meeting's owner only, and only for an
  opt-in meeting under the **The meeting owner attests** rule, where it is what
  grants the meeting. Choose how everyone agreed (out loud, in the chat, or by
  accepting the invitation's terms) and, optionally, add a statement. It grants
  the meeting unless somebody objected.
- **Check with model** (or **Check again**) on an evidence image — the owner
  and Admins. See
  [Checking evidence with a vision model](#checking-evidence-with-a-vision-model).

### In the summary download

The summary's downloads and its copy to the clipboard, under **Download** in
the meeting page's header, add the consent record after the summary: the
mode, rule and status, whether capture was allowed at the time of the download,
the notice, the attestation, each participant's latest reply (with the
seats not yet identified counted on one line, as on the page), the timeline,
one line per event as on the page, with each screenshot taken for it named by
its file name, the name the Everything archive gives it under
`consent/evidence/` (*"- 2026-11-02T10:02:00.000Z Bo Chen objected, typed in
the meeting chat: "LMA, I object" [screenshot
2026-11-02T10-02-30-000Z-chat-1a2b3c.jpg; screenshot
2026-11-02T10-02-31-000Z-participants-4d5e6f.jpg]"*; the download carries no
links, which would expire), and each evidence image, described by its note
with its file name, when it was captured and its image check (*"- Meeting chat
when Bo Chen objected (screenshot 2026-11-02T10-02-30-000Z-chat-1a2b3c.jpg
captured 2026-11-02T10:02:30.000Z). Image check: Contradicts the record. The
screenshot shows an objection from Bo Chen that the record does not hold.
Details: model amazon.nova-lite-v1:0, confidence 0.9"*, *"Image check: not
run"*, or, for a participant list, *"Not checked: participant lists are kept
as a record"*), followed by the note that the record is supporting
evidence and not a legal determination. A meeting without a consent record
downloads as before. The email link carries the summary only.

## Flows by capture method

The consent record, its rules and its API are shared by every way a meeting
reaches LMA. Each capture method decides how the notice is posted and how
replies are read.

| Capture method | Notice | Replies | Status |
|---|---|---|---|
| **Virtual Participant** | Posted in the meeting chat when the Virtual Participant is admitted, and again when somebody joins; it names the attendees covered by a consent given in advance | Read from the meeting chat by display name, and from what is said, under the name of the participant shown speaking; an attestation or an objection made in the meeting page's Consent section (or through the API); a [consent given in advance](#in-the-meeting) for an attendee matched to the participant list; screenshots of the chat and the participant list kept as evidence | Available. See [Virtual Participant](#virtual-participant) for what each platform supports. |
| **Stream Audio/Video** | Shown to the LMA user, with a copy button, to read out or post in their meeting | Attested by the LMA user, who owns the meeting (opt-in is met by the rule **The meeting owner attests**); an objection is reported with **Participant objected** | Available. See [Stream Audio/Video and the Desktop Capture App](#stream-audiovideo-and-the-desktop-capture-app). |
| **Desktop Capture App** (macOS and Windows) | As for Stream Audio/Video, with a copy button | As for Stream Audio/Video; evidence is a frame of the screen-video source selected in the app | Available in builds that include it. Earlier builds show no consent step and are treated as [clients without a consent step](#clients-without-a-consent-step). See [The Desktop Capture App](#the-desktop-capture-app). |
| **Browser extension** | As for Stream Audio/Video, with a copy button and **Post in meeting chat**, which counts as posted only once the user confirms the notice appeared | As for Stream Audio/Video | Available in builds that include it. Earlier builds show no consent step and are treated as [clients without a consent step](#clients-without-a-consent-step). See [Meeting consent](browser-extension.md#meeting-consent). |
| **Upload Audio** | None: the recording already exists | — | Not applicable. A recording should only be uploaded with the consent its participants gave when it was made, which the uploader confirms; a deployment can refuse uploads. See [Uploaded recordings](#uploaded-recordings). |

Until a capture method runs the flow, its meetings have no consent record. A
streaming client's are captured or refused as the setting **Streaming clients
without a consent step** says. In a deployment whose mode is
opt-in, `getMeetingConsent` reports a meeting with no record as not allowed.

A capture client follows the same steps whichever method it is:

1. **Create the meeting** as it does today (the meeting record must exist), and
   in an opt-in meeting send no transcript or recording yet.
2. **Start consent** with `startMeetingConsent`, naming the meeting's mode and
   rule only when they differ from the deployment's. The answer holds the
   notice text to post, its placeholders filled.
3. **Post the notice** where participants will see it, and record that it was
   posted with `recordMeetingConsentNotice`. Only LMA's backend roles may call
   it, at the time the notice is posted: the Virtual Participant, once the
   platform reports the notice in the chat, and the WebSocket transcriber, for a
   streaming client whose capture session is starting (see
   [What the transcriber records, and when](#what-the-transcriber-records-and-when)).
   A signed-in user, the meeting's owner or an Admin included, cannot record a
   notice, and every notice is recorded at the time of the request.
4. **Keep the participant list current** with `setMeetingConsentParticipants`
   as people join and leave, leaving out LMA's own participant. A backend role's
   list is also matched against consents given in advance (see
   [In the meeting](#in-the-meeting)); a Virtual Participant sends its own
   `VirtualParticipantId` with it.
5. **Record each reply** that reads as consent or an objection (see
   [How a reply is read](#how-a-reply-is-read)) with
   `recordMeetingConsentEvent`, and any attestation the owner makes with
   `attestMeetingConsent`.
6. **Gate capture on `CaptureAllowed`** in every answer: start sending the
   transcript and recording when it becomes true, and stop when it becomes
   false.
7. **Keep evidence** where it can: store a screenshot under the meeting's
   evidence folder, record it with `addMeetingConsentEvidence`, and check it
   with `verifyMeetingConsentEvidence`.

## Virtual Participant

The Virtual Participant (VP) runs the consent flow as a capture client,
following the steps above. When the deployment's mode is **Off** and the
meeting chose nothing else, it does nothing new: it reads the mode before it
joins, finds it off, and joins, records and transcribes exactly as it always
has, without calling the consent API. The one exception is a VP that cannot
read its own row before joining, where a per-meeting choice would be stored:
it then withholds capture until a later read succeeds (see
[Choosing the mode for one meeting](#choosing-the-mode-for-one-meeting)). In every other mode it posts
the notice in the meeting chat once it is admitted, records that it did, keeps
the participant list on the record current, reads replies typed in the chat
and sent to everyone (see [Replies in the chat](#replies-in-the-chat)),
and listens for replies said aloud (see [Spoken replies](#spoken-replies)), and
acts on `CaptureAllowed` in every answer the API gives.

What "capture" means here is everything the VP takes from the meeting: the
transcript, the audio recording, the meeting chat it adds to the transcript
(see [Meeting Chat in the Transcript](virtual-participant.md#meeting-chat-in-the-transcript)),
the voice assistant's input, the key frames and the screen recording. The VP gates them
with the same switch the `LMA pause` and `LMA start` chat commands use, so
starting after consent is the same path as resuming after a pause.

### Choosing the mode for one meeting

The **Create Virtual Participant** form has a **Meeting consent** choice: the
deployment's setting (the default), Off, Notify, Opt-in with each participant
consenting, or Opt-in with the meeting owner attesting. The each-participant
choice is not offered for Webex, and for Teams it carries a note that on the
Teams browser join who sent each chat reply and who is present are read from
the Teams page, which has not yet been confirmed in a live meeting (see
[What each platform supports](#what-each-platform-supports)). Any choice other
than the deployment's is stored on the VP's row (`consentMode` and `consentRule` in
`createVirtualParticipant`) and read by the VP when it starts, so scheduled
meetings keep it too. Whether the deployment allows the choice is decided as for
any capture client: with **Allow a different choice per meeting** off, a less
strict choice is not used. When the form opens it reads the deployment's mode,
rule and that setting through `getMeetingConsentDefaults` (see [API](#api)), and
with the setting off it shows each less strict choice disabled, with a
description that names the mode the meeting would use instead (for example "Not
allowed in this deployment: the meeting would use Notify"). The deployment's
setting and every choice at least as strict as it stay available, and the
deployment's setting is described with the mode it stands for. A choice already
selected, or stored on a scheduled VP being edited, that becomes disabled goes
back to the deployment's setting. When the form cannot read the settings it
offers every choice, as the platform allows, and does not stop the VP from
being created. The form only shows the rule; the VP applies it itself before joining, so it
knows whether to withhold capture, and the resolver applies it again when the VP
starts the meeting's consent; when the resolver refuses the meeting's choice,
the VP runs the deployment's mode instead. A meeting that chose Off in a
deployment whose mode is not Off is captured as usual, and the VP still starts
its consent, in mode off, once the meeting exists, so that the record shows
consent was not required for it and the resolver's check applies to it too. The
meeting assistant's MCP tools that start and schedule a VP do not offer the
choice yet; a VP they start uses the deployment's setting.

The VP reads the Meeting Consent section with no cache when it starts. If it
cannot read it, and the meeting did not ask for opt-in, it does not assume Off:
it withholds capture, as for opt-in, until the consent API tells it the
meeting's mode, and then behaves as that mode says. A Virtual Participant stack
deployed on its own without its `ConfigurationTableName` parameter has no
settings to read, so it behaves this way in every meeting; LMA's main stack
always passes the parameter. In the same way, if it
cannot read the meeting's own choice from its row (it tries three times before
joining), it withholds capture and does not start the meeting's consent until a
later read succeeds, because the choice it could not read may have been
opt-in. While the meeting runs a consent flow, `LMA help` also gives the
consent replies, in the same form as the notice's reply line: *"Meeting
consent: type or say "LMA, I consent" to agree to recording and transcription,
or "LMA, I object" to object."*, with *"type in this chat"* instead of *"type
or say"* where spoken replies are not read, and *"say"* where the platform
shows no chat sender (the Teams browser join off its anonymous light-meetings
client).

### How the Virtual Participant asks for replies

Every notice the VP posts is followed by one line that says how to reply, in
one form for the chat and for speech: `LMA`, a comma, and the deployment's
first consent or objection phrase. With the shipped phrases the line is:

- *"Type or say "LMA, I consent" or "LMA, I object"."* where spoken replies
  are read (the default);
- *"Type "LMA, I consent" or "LMA, I object" in this chat. An objection made
  out loud takes effect when <LMA user> records it in LMA."* where **Read
  spoken replies** is off;
- *"Say "LMA, I consent" or "LMA, I object"."* where the platform shows no
  chat sender, so a typed consent cannot be attributed there (the Teams browser
  join off its anonymous light-meetings client; see
  [Who is present](#who-is-present)); with **Read spoken replies** off it gets
  the chat line above.

On the Teams browser join, on the anonymous light-meetings client it uses,
the VP reads each message's sender from the heading Teams shows with it, so
the line is the same as on Zoom and Google Meet: the first one above, or the
chat line where spoken replies are not read. A typed message whose sender the
VP could not read (one whose text was read before its heading, for instance),
or one already in the chat when the VP joined, is treated as one with no sender (see
[Replies in the chat](#replies-in-the-chat)).

The line is the same in notify and opt-in meetings. Every other VP message that
says how to reply uses the same form: the acknowledgement of an objection (see
[Objections](#objections)), the answer to a consent whose sender cannot be
told, the detail line where the platform shows no chat sender, and `LMA help`. The form is a
suggestion, not a requirement: a bare *"I consent"* typed in the chat is still
consent (see [Replies in the chat](#replies-in-the-chat)).

### Notify

The VP records and transcribes from the start, as it does without consent, and
posts the notice in the chat as soon as it is in the meeting, right after its
introduction and before it starts the meeting's consent, which takes several
calls to the consent API; the notice is recorded as posted once consent has
started. Once the notice is
recorded as posted and nobody has objected, the status is `granted`, and the VP
keeps screenshots as evidence (see [Evidence screenshots](#evidence-screenshots)).
When somebody joins later, the notice is posted again, at most once a minute.
The re-posted notice starts with a line saying why it is posted again, so the
people already in the meeting can tell it is for the newcomers: it names up to
three of them where the platform's participant list gives their names (*"Cy Diaz
and Dee Evans joined - resending the consent notice."*, with *"and 2 others"*
beyond three), and reads *"New participant(s) detected - resending the consent
notice."* where the platform gives only an attendee count. The line is joined to
the start of the notice's first message and split with the notice, so it adds a
message only when the notice is already close to the chat message length limit;
it is part of the notice as it is recorded. The first notice to reach the chat,
whether posted on admission or because somebody joined, has no such line.

The VP records the notice as posted only once the platform reports that every
message of it, the reply line included, is in the chat. When it is not (the
chat pane is closed and cannot be reopened, the compose box cannot be found, or
Teams shows the message as failed to send), the VP logs a warning, does not
record the notice, and posts it again every 30 seconds, up to 40 attempts
(about 20 minutes), until it is in the chat. When the platform shows the chat
as turned off for the VP, it stops instead (see
[When Teams turns the chat off](#when-teams-turns-the-chat-off)). A notice re-posted for somebody
who joined is handled the same way. In notify this keeps the status `pending`,
which still allows capture, until participants can actually see the notice; in
opt-in, capture stays withheld until the notice is recorded as posted, whatever
replies or attestation are on the record (see
[When the notice cannot be posted](#when-the-notice-cannot-be-posted)).

### Opt-in

An opt-in meeting starts with capture withheld: the VP joins, but writes no
transcript and no recording, does not start the voice assistant or the screen
recording, and adds no chat messages to the transcript; messages sent while
capture is withheld are not added later either. Unless **Read spoken replies** is off, it does send the meeting audio
to the meeting's transcription engine, on a session of its own, but only to
hear consent replies and objections said aloud: everything else it hears is
discarded inside the VP (see [Spoken replies](#spoken-replies)). Because nothing
is transcribed, the VP sends the meeting's `START` event itself, which creates
the meeting record its consent needs. It posts the consent request before that,
as soon as it is in the meeting and right after its introduction, and records
it as posted once consent has started. If the consent API then runs the meeting
in another mode than the request was for (a per-meeting choice the deployment
does not allow), the VP posts and records the notice for that mode. The VP's
detail line on the Virtual Participants page reads **Waiting for consent: …**
with what it is waiting for, and an `LMA start` typed in the chat is answered
with *"Live Meeting Assistant cannot start until consent is given."* When the
record says the meeting may be captured, the VP posts that consent was given and
the usual start message, starts transcription and recording, keeps evidence
screenshots, and clears the detail line. If somebody typed `LMA pause` while the
VP was waiting, it says that consent was given but stays paused until
`LMA start`.

- **Each participant consents.** Every participant listed as present must reply
  with consent, in the chat or aloud (see [Replies in the chat](#replies-in-the-chat)
  and [Spoken replies](#spoken-replies)).
  Each consent is acknowledged with who is still awaited, for example *"Thank
  you, Bo Chen. Still waiting for Cy Diaz and 1 unidentified participant."*
  When somebody joins while the meeting is being recorded, the record lists one
  more participant who has not consented, so **recording and transcription
  pause** until they do; the notice is posted again with a line saying so, and
  the detail line shows what is awaited. This is the record's own rule: a
  participant who joins later and has not replied withholds capture again. Who
  counts as present is described in [Who is present](#who-is-present).
- **The meeting owner attests.** The request is followed by *"Recording starts
  when <LMA user> confirms in LMA that everyone has agreed."* The owner confirms
  with **Attest that everyone agreed** in the meeting page's Consent section
  (see [On the meeting page](#on-the-meeting-page)), or with
  `attestMeetingConsent` through the API. The VP reads the record every 10
  seconds, so an attestation reaches it within about that long. Replies are
  still read and recorded as evidence, but no reply is taken as the owner's
  attestation: the chat and the speaker indicator show a display name, which
  cannot be matched reliably to the LMA user who owns the meeting.

Under either rule the VP starts capture only once the record holds the notice
as posted (`NoticePostedAt`), and checks that itself as well as the record's
`CaptureAllowed`. A consent typed or said before the notice is in the chat is
recorded and counts once it is. While the rule is met and only the notice is
missing, the detail line reads *"Waiting for consent: the consent notice has not
been recorded as posted in the meeting yet."* If the notice was posted but its
record could not be written, the VP records it again on its next read of the
record (every 10 seconds), and then at most every 30 seconds while the write
keeps failing.

#### When the notice cannot be posted

An opt-in meeting whose notice the VP cannot post is **not recorded or
transcribed**, for as long as the notice is not posted:

- **The chat is turned off for the VP** before the notice reached it (see
  [When Teams turns the chat off](#when-teams-turns-the-chat-off)). The VP does
  not try the notice again, so the meeting stays withheld for the rest of the
  VP's session. The detail line reads *"Not recording: the consent notice could
  not be posted because the meeting chat is turned off for the Virtual
  Participant. An opt-in meeting is recorded only once its notice has been
  posted in the meeting."*
- **Its 40 attempts are used up** (about 20 minutes). The detail line reads
  *"Not recording: the consent notice could not be posted in the meeting chat.
  An opt-in meeting is recorded only once its notice has been posted; it is
  posted again when somebody joins."* The notice is tried again when somebody
  joins, as it is in any meeting, and the meeting is granted once it is posted
  and the rule is met.

Replies and objections are still read and recorded while the meeting waits,
including spoken ones, and an attestation is still recorded, but none of them
starts capture. The VP does not fall back to saying the request aloud, even with
**Read spoken replies** on and a voice assistant configured: the voice assistant
starts only once capture is allowed, and it speaks model-generated replies, not
a fixed text, so it cannot be relied on to read the notice word for word. The
meeting page's Consent section shows the notice as *Not posted yet*, with a line
saying that recording and transcription stay withheld until it is recorded as
posted.
To record such a meeting, launch a Virtual Participant again once the chat is
available, or use a capture method that records the notice itself (see
[Stream Audio/Video and the Desktop Capture App](#stream-audiovideo-and-the-desktop-capture-app)).

While capture is withheld, the VP's live view (the **VNC Preview**) does not open either,
for the owner, a user the VP is shared with or an Admin, and a viewer connected while the VP
was joining is disconnected: it opens once the meeting's consent allows recording and
transcription. See
[How a viewer is authorized](virtual-participant.md#how-a-viewer-is-authorized).

### Objections

In every mode an objection, typed in the chat or said aloud, stops capture at
once, before anything is written: the VP turns the transcript and recording off
and stops the screen recording, then posts *"<name> objected. Live Meeting
Assistant has stopped recording and transcribing this meeting."*, records the
objection (the sender's or speaker's display name, the words, `chat` or `voice`
as the source, and the time) and keeps evidence screenshots. The detail line
reads **Not recording: a participant objected to recording.** A spoken
objection's own words were said while the meeting was being captured, so they
are the last line of its transcript. An objection said aloud and also typed in
the chat, by the same participant or with either one unnamed, within 30 seconds
and while capture is still stopped by the first, is acted on and recorded once.

- With **Virtual Participant leaves after an objection** off (the default) the
  VP stays, and listens for spoken replies while capture is stopped. Each
  participant's latest reply is the one that counts, so if the objector later
  replies with consent, in the chat or aloud, capture resumes, as the
  acknowledgement says. Its last sentence gives the reply in the form of the
  notice's reply line, with the deployment's first consent phrase: *"If <name>
  types or says "LMA, I consent", it can continue."* where spoken replies are
  read; *"If <name> says "LMA, I consent", it can continue."* where the
  platform shows no chat sender (the Teams browser join off its anonymous
  light-meetings client); and *"If <name> types "LMA, I
  consent" in this chat, it can continue."* where spoken replies are not read.
  An objection with no sender gets no such sentence, because a consent needs a
  sender. The transcript and the audio recording resume; the screen recording does
  not. It stops for the rest of the meeting the first time capture is withheld
  after it started, and what it recorded until then is kept on the meeting as
  usual.
- With it on, the acknowledgement ends *"It will now leave the meeting."*; once
  the objection's evidence screenshots are stored (or after 30 seconds, if they
  take longer), the VP posts its usual goodbye and leaves. Its status ends
  `COMPLETED` with *"Left after <name> objected to recording."* and the end
  trigger `consent-objection`.

An objection recorded somewhere else reaches the VP at its next read of the
record, about every 10 seconds. That is an objection recorded by a signed-in
user with **Record an objection** in the meeting page's Consent section or
through the API (`recordMeetingConsentEvent`), and a consent given in advance
that the person withdraws during the meeting (see [Consent given in
advance](#consent-given-in-advance)). It stops capture in the same way and
posts *"An objection for <name> was recorded in LMA. …"* or *"<name> withdrew
the consent they gave in advance. …"*. With **Virtual Participant leaves after
an objection** on, it takes the same path as an objection in the chat or said
aloud: the message ends *"It will now leave the meeting."*, and the VP waits
for the evidence screenshots, says goodbye and leaves. Those screenshots are
not checked automatically, and are taken only where **Keep evidence
screenshots** is on (see [Evidence screenshots](#evidence-screenshots)); where
none are taken, the VP leaves straight after the message.

The VP leaves once per meeting. Once it has decided to leave, a further
objection, by any route, is recorded but does not start a second goodbye, and
an objection or withdrawal that reaches it from the record in that time posts
nothing more. Capture stays stopped until it has left. An objection that was
already on the record when the VP started (a VP that restarted, or one launched
after the objection) was acknowledged before and does not make it leave: it
withholds capture as the record says, and only an objection recorded after the
VP started is acted on.

### Replies in the chat

Only a message sent to everyone in the meeting is read as a reply. A consent
or an objection sent privately, to the VP or to anyone else, is not recorded
or counted, and the VP posts nothing in reply to it. Where the VP cannot read
who a message was sent to (a Zoom chat shown in a language other than English,
or a Zoom Meeting SDK message naming no receiver), it does not read it as a
reply either; reply aloud there, or use the meeting page's Consent section. On
Webex a message the chat panel marks as private is not read; an unmarked one
is. See [Only messages sent to everyone](virtual-participant.md#only-messages-sent-to-everyone).

The VP compares a chat message with the phrases as it compares its chat
commands: case, punctuation and spacing are ignored, phrases match only as
whole words, and an `LMA` addressee may stand anywhere in the message. A
consent is either the whole message or `LMA` followed at once by the phrase;
an objection may be part of any sentence, because reading a message as an
objection can only stop capture, never start it.

- **Consent** is a message that is one of the consent phrases and nothing else
  (*"I consent"*, *"i agree!"*, *"I accept, LMA"*), or a message of up to 200
  characters in which `LMA` is followed at once by a consent phrase or by
  `consent`, and the phrase ends its clause (the end of the message, or `.`,
  `!`, `?`, `,`, `;` or `:` after it), anywhere in it: *"…so that's the plan.
  LMA, I consent."*, *"Sounds good, LMA I agree, let's go on"*. Punctuation and
  spacing between `LMA` and the phrase do not matter. A phrase that runs on
  into a longer clause is about something else and is not consent: *"LMA, I
  agree with the plan"*, *"LMA consent is a good feature"*. Nor is a consent
  phrase without `LMA` just before it: *"I agree with Bo's point"* is ordinary
  chat, and so is *"LMA, what do you think? I consent"*, where other words
  stand between them. A message that contains `LMA ask` anywhere is a
  question for the meeting assistant and is not read as consent. A bare *"I consent"* is still consent, so a
  participant who does not use the `LMA` form is still heard.
- **An objection** is a message that is one of the objection phrases (*"I
  object"*, *"Stop recording."*), `LMA no consent` or `LMA object`, or a message
  of up to 200 characters that contains an objection phrase:
  - addressed to `LMA`: *"LMA, please stop recording now"*, except an `LMA ask`
    question for the meeting assistant, which is answered and is not a reply
    whatever it mentions;
  - not addressed: *"I object to this meeting being recorded"*, *"I agree with
    Sam, but I don't consent to being recorded"*, and also *"I don't agree with
    the roadmap"*, which with the default phrases is handled as any objection
    is (see [Objections](#objections)): capture stops until the sender consents
    again, the screen recording stays off for the rest of the meeting, and with
    **Virtual Participant leaves after an objection** on, the VP leaves. The
    default phrases `I do not agree`, `I don't agree`, `do not record` and
    `don't record` match everyday sentences (*"please do not record the demo
    twice"*); remove them from the objection phrases where that is too eager
    for a deployment's meetings.
- Only the text outside quotation marks (double or single) is searched for an
  objection phrase or for `LMA` and a consent phrase, so a message that quotes
  one to tell people how to reply is not a reply (*'Reply "I consent" to agree,
  or "I object" to decline.'*, *'Type or say "LMA, I consent" or "LMA, I
  object".'*), and the shipped notices and reply lines, posted by another LMA in
  the same meeting or pasted from Stream Audio/Video, are not read as replies. A custom notice text should keep
  `{objection_phrase}` in quotation marks for the same reason. A phrase outside the quotation marks still
  counts (*'LMA, "stop recording" please'* does not, *'Bo said "stop
  recording", and I agree: stop recording'* does), and the phrase typed on its
  own is an objection, quoted or not, as *'"LMA, I consent"'* is consent.
- A message longer than 200 characters is searched for no phrase, and an `LMA
  ask` question is searched for neither an objection nor a consent.
- Objections are looked for first, so *"LMA I do not consent"* is an objection,
  and so is a message that contains both an objection and *"LMA, I consent"*.
- Anything else is ordinary chat.

This differs from the reading in [How a reply is read](#how-a-reply-is-read),
which looks for a consent phrase anywhere in a reply; the VP does not use that
reading for the chat or for speech. `LMA consent`, `LMA no consent` and `LMA object` work whatever
phrases are configured, so they are the forms to suggest when a deployment's
phrases are long or in another language.

A consent reply needs a sender. One whose sender the platform does not show is
not recorded, and under the each-participant rule it is answered with *"Live
Meeting Assistant could not tell who sent that reply, so it was not recorded as
consent."*, followed where the platform shows no chat sender (the Teams
browser join off its anonymous light-meetings client) by *"Say "LMA, I consent" aloud instead."* (with the deployment's first consent phrase), where spoken replies are read.
An objection without a sender still stops capture, and is recorded
for *Unidentified participant*. A sender whose display name reads as one of the
list's placeholders (*Unidentified participant 1*) is not counted as present
and their consent is not recorded, so a name cannot fill the seat it reads as. A reply that a chat
observer reports twice within five seconds is acted on once, and the VP never
reads its own messages as replies.

### Spoken replies

With **Read spoken replies** on (the shipped default), the VP also reads
replies said aloud, on every join and with either transcription engine, and
every notice it posts is followed by *"Type or say "LMA, I consent" or "LMA, I
object"."* (with the deployment's first consent and objection phrases; see
[How the Virtual Participant asks for replies](#how-the-virtual-participant-asks-for-replies)).
With it off, the VP reads the chat only, as it did before spoken replies, sends
no meeting audio anywhere while consent is awaited, does not read spoken
objections from the transcription while capture runs, and follows every notice
instead with *"Type "LMA, I consent" or "LMA, I object" in this chat. An
objection made out loud takes effect when <LMA user> records it in LMA."*,
which **Record an objection** in the Consent section does. The VP reads the setting before it joins; if it
cannot read the Meeting Consent section, it reads the chat only.

**What counts as a spoken reply.** Only an utterance addressed to LMA is a
reply, because people say *"I agree"* and *"I don't agree"* in conversation far
more often than they type them, so an unaddressed sentence that contains an
objection phrase, which is an objection in the chat, is ordinary speech.
Addressed, it is read as an
addressed chat message is (see [Replies in the chat](#replies-in-the-chat)),
with the deployment's phrases, the whole utterance as the speech engine
finalises it being the reply:

- **Consent** is `LMA consent`, `LMA` with one of the consent phrases and
  nothing else (*"I agree, LMA"*), or `LMA` followed at once by a consent
  phrase anywhere in an utterance of up to 200 characters (*"LMA, I
  consent."*, *"OK, so that's the plan. LMA, I consent."*). *"LMA, what do you
  think? I consent"* is not consent.
- **An objection** is `LMA object` or `LMA no consent`, `LMA` with one of the
  objection phrases, or an utterance of up to 200 characters addressed to `LMA`
  that contains an objection phrase anywhere (*"LMA, please stop recording
  now"*). Objections are looked for first.
- A bare phrase is not a reply when said aloud: *"I consent."* and *"Stop
  recording!"* are ordinary speech, although the same words typed in the chat
  are replies, as is a typed sentence containing an objection phrase.

Speech engines often write `LMA` as its letters, so *"L M A"* and *"L.M.A."*
are read as `LMA`. So is *"Alame"*, a word a speech engine has been seen to
write for a spoken `LMA` (`SPOKEN_LMA_MISHEARINGS` in the Virtual
Participant's `consent-matcher.ts`), as a whole word and in spoken replies
only. The list holds only transcripts that were actually seen, and no common
English word, name or acronym, because an entry is read exactly as `LMA` is,
so an addressed sentence that holds an objection phrase anywhere is an
objection: *"Alma"* and *"Game"* are not read as `LMA`, and *"EMA"* and
*"LME"*, also seen for `LMA`, are read only as near misses (below), next to a
reply phrase.

**A reply addressed to a near miss of `LMA`.** A reply is also read when it is
addressed to a word that is close to `LMA` without being it: a word of three
or four letters one letter away from `lma` (one letter changed or one added,
in any case), or one of the phrases Amazon Transcribe has been seen to write
for a spoken `LMA`, *"Ella May"* and *"Allie May"*
(`SPOKEN_LMA_NEAR_MISS_PHRASES`, as whole words, so *"Ella Mayer"* is not
one). Consent and objections are equally tolerant of a near miss, because a
spoken consent the VP misses is as frustrating for the participant as a
missed objection. The near miss has to be next to the phrase, in an utterance
of up to 200 characters, outside quotation marks, and not in an `LMA ask`
question:

- **An objection** is the near miss directly before or directly after one of
  the objection phrases, or with only *"please"* between them. *"LNA, I
  object."*, *"MMA, please stop recording now"*, *"I do not consent, LNA."* and
  *"Ella May, I object"* are objections; `LNA object` and `LNA no consent` are
  too, as the whole utterance. A word between the near miss and the phrase
  other than *"please"* (*"LNA, can you stop recording?"*) leaves it ordinary
  speech.
- **Consent** is read by the same rules as for `LMA` itself, with the near
  miss as the addressee: the near miss with a consent phrase and nothing else
  (*"EMA, I consent."*, *"I agree, LNA"*, `LNA consent`), or the near miss
  followed at once by a consent phrase that ends its clause (*"OK, so that's the
  plan. Ella May, I consent."*). *"LNA, I agree with Ana that we should
  start"* is not consent, as it would not be with `LMA`.

What keeps ordinary speech from being read as a reply is the list of excluded
words (`LMA_NEAR_MISS_EXCLUSIONS`): a near miss that is an English word, a
common name or an acronym said in meetings in its own right (*"Alma"*,
*"Elma"*, *"Uma"*, *"Lima"*, *"LMS"*, *"LMK"*, *"LMAO"* and others) is never an
addressee, since people say *"Uma, I agree."* and *"I asked Uma. I don't
agree."* in conversation. A speech engine writes words for ordinary speech, so
a string like *"LNA"* next to *"I object"* is almost always somebody saying the
letters. Two words that are also names stay near misses on purpose, because
they are the measured transcripts of a spoken `LMA`: *"EMA"* (Amazon
Transcribe, on a Zoom meeting) and *"MMA"* (Amazon Transcribe, for synthesized
speech). So *"Ema, I agree."* said to a colleague called Ema, and *"I told
Ella May I object to the plan"*, are read as replies from the speaker. Such a
reply is acted on like any other, and a participant whose words were read as
consent by mistake can object at any time.

**A consent phrase as a speech engine mis-heard it.** Amazon Transcribe has
been seen to write *"I can send"* for a spoken *"I consent"* on a Zoom meeting
(`SPOKEN_CONSENT_PHRASE_MISHEARINGS`). In a spoken reply, those words are read
as *"I consent"* when *"I consent"* is one of the deployment's consent
phrases, under the consent rules above, with `LMA` or a near miss of it as the
addressee: *"LMA I can send"* and *"EMA, I can send."* are consent; *"I can
send"* alone, and *"LMA, I can send it now"*, which is an ordinary sentence,
are not.

The chat is unaffected by all of this: there `LMA` is typed, and only `LMA`
addresses a reply, and only the phrases typed are read.

**A hotword for `LMA` while consent is awaited (MicroVM engine).** On the ASR
MicroVM engine, the listening session that runs while consent is awaited (below)
asks the engine to bias its final text towards `LMA` (a hotword; see
[Hotwords](microvm-asr.md#hotwords)). Only that session is biased: the
meeting's transcription, including the results a spoken objection is read from
while capture runs, is not biased, although on a bundle that supports hotwords it is now decoded with beam search rather than greedy search (see [Hotwords](microvm-asr.md#hotwords)). On synthetic speech with the default bundle this took
`LMA` from 35 (with the greedy decoding used before) to 40 of 40 replies recognised at 10 dB SNR, with no `LMA` written for
sentences without it. A bundle without hotword support listens unbiased.

A reply said aloud can still be missed when the engine mis-hears it in another
way, which is why every notice also gives the form to type in the chat. Only
final results are read, never the engine's partial results.

**Who said it.** A reply heard while capture runs and written as one
person's transcript rows is attributed, on both engines, to the participant
its row is named after, whatever named the row: a short row is named after the
participant the platform held steadily over it (shown without a change from at
least 3 s before the reply until its end, with no other voice heard in those
3 s; see the short-row rule in
[Naming rows from the voice as well](virtual-participant.md#naming-rows-from-the-voice-as-well)),
and captions or an enrolled voice can name it too, so the record and the row
always agree. That is, the reply is attributed to the
participant its transcript row is named after, without the engine's voice label
(`spk_0`), which is not a name. The row's name is the
Virtual Participant's one attribution of that audio, from the platform's
active speaker and, with voice separation on, the voice label (see
[Naming rows from the voice as well](virtual-participant.md#naming-rows-from-the-voice-as-well)),
so the consent record and the transcript name the same person for a reply
written as one person's rows. Amazon Transcribe can write one result as rows under two names, because
its rows are cut where the platform's active speaker changes (with voice
separation on or off). Such a reply is attributed to the participant the platform held steadily over it when one of its rows is named after them; otherwise to the participant the
platform showed for most of it when one of its rows is named after them, and is
linked to no row; when none of its rows is, as when proven voices name them
otherwise, it is handled as a reply whose speaker the VP cannot name. A result
that could not be written as rows at all is attributed to the participant shown
for most of it. A reply heard while
consent is awaited has no row, since nothing is written then, so it is
attributed to the active speaker the platform showed for most of the
utterance, as before; the listening session keeps no count of voices of its
own, so a voice label there names nobody. A named speaker also
counts as seen for [Who is present](#who-is-present). A reply whose speaker the
VP cannot name (nobody was shown speaking yet, the platform or the row shows a
placeholder, or none of the rows it was written as is named after the
participant shown for most of it) is handled as a chat
reply without a sender: a consent is not recorded, and under the
each-participant rule the chat says *"Live Meeting
Assistant heard consent said aloud but could not tell who said it, so it was
not recorded."*; an objection still stops capture and is recorded for
*Unidentified participant*. Each reply is recorded with `voice` as its source,
and one heard while capture runs is also recorded with the transcript line it
was read from (see [Which speaker gave a reply](#which-speaker-gave-a-reply)).
The VP's own voice assistant is never read: it is not in the meeting audio the
VP listens to, it has its own channel or session on both engines, and a reply
attributed to one of the VP's own names is ignored.

**While capture runs** (Notify, or Opt-in after consent), the VP reads the
final participant results of the meeting's ongoing transcription, and acts on a
spoken objection exactly as on one in the chat.

**While consent is awaited** (Opt-in before consent, after an objection, or
after somebody joins under the each-participant rule), nothing is captured, so
the VP opens a separate session to the meeting's transcription engine, Amazon
Transcribe or the MicroVM engine, chosen as transcription chooses it, and
streams the meeting audio to it from the moment it is admitted. With Amazon
Transcribe this is its own streaming request, with the meeting's language
settings; with the MicroVM engine it is its own session, on the MicroVM the
meeting's transcription uses when one is running, or else on one launched for
the meeting and then kept for its transcription once consent is given. If no
MicroVM can be started, Amazon Transcribe is used, as for transcription. Every
final result is attributed and read as above, and then discarded inside the VP:

- what it heard is **not** written to Kinesis, so it never reaches the
  transcript, the summary or anything built from the transcript;
- it is not written to the audio recording, which records silence while
  capture is withheld, and it does not reach the voice assistant;
- it is not logged at the default `INFO` log level or above; at `DEBUG` only
  the text of a result that is close to a reply is logged (see below);
- only a reply is kept, as an event on the consent record, with the words that
  were read as the reply.

When consent is given, the listening session is closed before capture starts,
and transcription opens sessions of its own, so no audio heard while consent was
awaited reaches the transcript.

**What the VP logs about a listening session.** At `INFO` and above, numbers
only, never what was heard (for `DEBUG`, see below): every minute of audio sent, and again when the session closes, a line
such as *"[consent] listening for spoken replies: 120.0s of audio sent; 2 final
result(s) (last ending at 95.3s, 24.7s before now); level mean -38.2 dBFS,
loudest second -24.9 dBFS, 31 of 120 whole second(s) below -60 dBFS"*. When a
reply said aloud was acted on late or not at all, these lines tell the two
likely causes apart. If the level is near silence, the meeting audio did not
reach the session. If the level is that of speech but there are few or no final
results, the engine heard the audio but did not finalise it. Only final results
with text are counted, so an engine that finalises only empty results also
shows none. For the MicroVM
engine, the MicroVM's own session summary (`recognizer_events`, `segments`) says
the same from the engine's side.

**Near-miss reply candidates, at the `DEBUG` log level only.** At `INFO` (the
default) and above the VP logs no text of anything heard. With the Virtual
Participant's log level set to `DEBUG` (the stack's `LogLevel` parameter), it
also logs the text of a final result that was not read as a reply but is
close to one, so that a reply that was missed can be diagnosed: a result
holding `LMA` (or its letters, or a mis-hearing of it listed above), a near
miss of `LMA`, one of the deployment's consent or objection phrases, or
*"I can send"*. The line reads *"[consent] a spoken utterance close to a reply
was not read as one: "EMA, I contend.""*, with the text cut to its first 200
characters. A result is logged when it holds any of those, addressed to
`LMA` or not, so at `DEBUG` an ordinary sentence that holds a reply phrase,
such as *"I agree with the plan"*, is logged too. Other speech, and a result
that was read as a reply, are not logged. This applies to the speech engine's results the consent flow reads:
those of the listening session while consent is awaited, and the meeting's
transcription results while capture runs. Caption text is never logged (see
[Replies read from captions](#replies-read-from-the-meetings-captions)).

**What this means for processing.** While consent is awaited the meeting audio
is processed by the transcription engine, although nothing is kept apart from
the reply events. With Amazon Transcribe, that audio is sent to the Amazon
Transcribe streaming service in this deployment's Region, as the meeting's
transcription would be, and it is billed and appears in the meeting's
[cost estimate](meeting-cost-estimate.md) as Amazon Transcribe streaming. With
the MicroVM engine it stays on the MicroVM, which runs, and is billed, from the
time the VP is admitted rather than from when consent is given. Choose the
mode with this in mind, and turn **Read spoken replies** off where no meeting audio may leave the Virtual Participant before consent.

### Replies read from the meeting's captions

On Google Meet and on Teams joined through the browser, the meeting app's own
live captions name the person speaking on every line. With **Read spoken
replies** and **Read spoken replies from the meeting's captions** both on (the
shipped defaults), a VP in a meeting that runs a consent flow turns those
captions on for itself when it is admitted, hidden from its recording, its
screenshots and its live view, and reads spoken replies there too, as a second
signal beside its own listening (the listening session while consent is
awaited, the meeting's transcription while it is captured). It reads them at the
same times as its own listening hears replies: while consent is awaited, and
while the meeting is captured, but not while transcription is paused from the
chat (`LMA pause`).

**The two signals.** A caption line is read as a spoken reply by the same rules
as an utterance (see [Spoken replies](#spoken-replies)): addressed to LMA, with
the deployment's phrases. A platform such as Google Meet shows a speaker's whole
turn as one growing line, so a line is read sentence by sentence, a sentence
together with the one before it (captions can write *"LMA. I consent."*), and
only the sentence or two that make the reply are kept as its words. Captions
show words as they are said, so an objection counts as soon as it is read, and a
consent once its sentence has ended (a full stop, or more words after it) or the
line has shown it unchanged for a second and a half; *"LMA, I consent"* that
goes on as *"... to the transcript only"* is not consent.

The VP acts on whichever signal hears a reply first: an objection stops capture
at once, and a consent is recorded at once. When the other signal hears the same
reply (the same decision from the same participant, within 20 seconds), it is
not a second reply: the signal is added to the reply already recorded. An
objection with no speaker the listening session could name and the same
objection named by the captions are one objection. Each reply said aloud is
recorded with `Signals`: `listening`, `captions` or both (see [API](#api)), and
the meeting page says which confirmed it.

**When the two signals disagree on who replied.** The listening session names
the participant the platform showed speaking, which lags, so on Google Meet it
has been measured naming the previous speaker. The captions name the person
whose audio the words came from. A reply the two signals read with the same
decision and the same words within 10 seconds, but under different names, is
one reply, and it is the participant the captions name:

- An objection stops capture as soon as either signal reads it; nothing waits
  for the other. If the listening session read it first, under another name,
  the recorded objection moves to the participant the captions name, the chat
  gets *"Correction: that objection was Sam Okafor's, as the meeting's captions
  show, not Dana Ruiz's."*, and capture stays stopped.
- A consent is never credited to the speaker the listening session named when
  the captions name somebody else. While the captions are on and read, a
  consent the listening session hears first waits up to 4 seconds for the
  captions before it is recorded; if they name somebody else, it is recorded
  for them. If the captions read it first, the listening session's reading
  under another name only adds its signal. A consent only the listening
  session heard is recorded for the speaker it names, as without captions.
- The event is marked `ListeningSpeakerDiffered`, and the meeting page adds
  *"(LMA's listening named another speaker)"*. The other name is not kept, and
  nor is anything the listening session heard.

Two people who say the same reply within 10 seconds of each other, one heard
only by each signal, are taken as one reply in this way; whoever was not
credited can say it again.

**The caption line as evidence.** When the captions hear a reply, the VP takes a
picture of that caption line while it is still on screen: the speaker's name as
the meeting app shows it and the words of the reply, with the rest of the line
inside the picture (the speaker's earlier words in the same turn) blacked out.
For the moment the picture takes, that one line, with its other words blacked
out, is shown in the VP's own window; the rest of the caption area stays
hidden. A screen recording, key frame or live view taken in that moment can
show that line as the picture does. The image is stored with the reply's event, as an evidence image whose
key ends `-caption-<suffix>.jpg`, and checked automatically (see [Checking an
image of a caption line](#checking-an-image-of-a-caption-line)); a chat
screenshot cannot show a reply said aloud, and this can. A reply heard by the
listening session alone has no such image. If the line has left the screen
before the picture is taken, the reply is recorded without one.

**What is read, and what is kept.** Before consent, other people's caption text
reaches the VP's consent flow only to be matched against the reply phrases, and
is then dropped: it is not stored, not sent anywhere and not logged, at any log
level. From a line that holds a reply, only the reply's words (on its event) and
the image of the reply are kept. The VP remembers, per line, how many replies it
has held and the last one's decision, and nothing of its text. Lines already on
screen when the VP starts reading are skipped. The captions are a view in the
VP's own window: turning them on is not announced to the meeting by either
platform (not checked live on every client).

**Where captions are not available.** Where the platform offers no captions (any
other join), where the meeting's organiser turned live captions off, where the
VP cannot turn them on, or with either setting off, replies said aloud are read
by the VP's listening alone, exactly as before. With **Virtual Participant ›
Name voices from the meeting's captions** off, the VP still turns the captions
on for consent replies when this setting is on, and reads them only for those.

### Who is present

The participant list the VP keeps on the record decides the each-participant
rule, so it is never allowed to be shorter than the meeting:

- **Where the platform gives a list of names** that accounts for everybody the
  attendee count shows (the Teams join through Azure Communication Services,
  the Teams browser join from its People pane, the Zoom browser join from its
  participants pane, and the Zoom Meeting SDK join from the SDK's attendee
  list; see below), the list is those names.
- **Where it gives only a count** (the Chime and Google Meet browser joins,
  and the Teams and Zoom joins when their participant list cannot be read or
  has fewer names than the count), the list is the names the VP has seen since the count
  last went up, as the active speaker, as the speaker of a spoken reply, or as a
  chat sender, plus one *Unidentified participant N* for each seat no name
  accounts for (the meeting page counts these seats on one line rather than
  listing them). An unidentified participant can never consent, so the meeting
  is not granted until everybody present has spoken or written in the chat, and
  consented. When the count goes up, the names seen before stop counting,
  because one of them may have left in the meantime: everybody present has to be
  seen again (speaking is enough; their consent is already on the record). On
  Google Meet, a participant whose consent the VP has read is also seen again
  from their tile, which Meet shows while they are in the call, so the meeting
  is granted a few seconds after the last consent rather than when each of them
  next speaks or writes; a tile counts for nobody else. On every platform that
  reports an attendee count, a newcomer whose own consent the VP read in the
  meeting chat shortly before the count went up (within the window given under
  the attendee count below) is seen again at once: somebody the VP had not seen
  anywhere in the meeting before that reply, at a moment when every seat already
  counted had a name, whose typed reply is often read before the platform counts
  them. It counts for that sender only, and at that rise only, so two newcomers
  who join one at a time are each counted by their own reply or their next
  sighting. The consent of somebody seen earlier in the meeting does not count
  this way, even when repeated after a join, since they may have left before the
  count rose. Nor does a first consent given while somebody present was still
  unidentified, since it may come from that seat. Nor does a spoken consent,
  whose speaker can still be corrected from the captions. Any earlier message in
  the chat counts as seeing its sender, so a newcomer who writes something else
  before consenting is counted when they next speak or write after the count
  rose. No earlier reply counts once the count has gone down, since who left is
  not known. When the count goes down while consent is still awaited, the names
  seen before stop counting too. While consent is granted it does not, because a
  departure cannot add anybody who has not consented.
- **Where it gives neither** (the Webex browser join), the names seen can never
  be shown to be everybody, so one unidentified participant is always listed
  and the each-participant rule is never met, whether replies are typed or
  said. The detail line says so. Use the owner-attests rule on Webex.
- **Where the platform shows no chat sender** (the Teams browser join when it
  is not on Teams' anonymous light-meetings client), a consent typed in the
  chat cannot be attributed, but one said aloud (*"LMA, I consent"*) can, under
  the name the platform shows speaking. So the each-participant rule is met
  when every participant present has said their consent while the VP could see
  who was speaking, and the detail line adds that on this platform consent is
  given aloud. With **Read spoken replies** off it is never met there, and the
  detail line says to choose the owner-attests rule or turn the setting on.

**The Teams browser join's People pane.** On Teams' anonymous light-meetings
client the attendee-count badge the VP reads on the toolbar was missing for
the whole of every live meeting on 2026-11-15, so the count alone would leave
an unidentified participant listed for good. There the VP reads the
participant list from the People pane instead: it opens the pane from the
toolbar, reads the *"In this meeting (N)"* section (N counts the VP) and the
display name of each participant under it, leaving out the VP itself and any
role badge such as *Organizer*, and closes the pane again, normally 5 to 7
seconds after opening it and at most about 15. The live participant list reaches the client only while
the pane is open, so the list it shows on opening can be the one from when it
was last open: the VP keeps the pane open for at least 4 seconds, reads the
list every half second, and takes the reading (and a participant-list
screenshot) once the list has stayed the same for 2 seconds, keeping the pane
open for 10 seconds at most. It does this when the consent flow asks for the list
(every 10 seconds while the meeting runs a consent flow), but opens the pane
at most once a minute: between readings the last list read is used. It never
opens it while a message is being posted or an evidence screenshot taken. N is
used as the attendee count. A list in any other shape than the one measured
(another section header, no *"In this meeting"* section) is not used. When the
list has fewer names than N says, the seats no name accounts for are listed as
unidentified participants, as above. When the People button or the
list cannot be found within about 3 seconds, the VP falls back to the count
and the names it has seen, as above, and tries again a minute later.

Because the People pane shares the side rail with the chat, every time it
closes the VP checks that the chat compose box is still on screen. In live
meetings on 2026-11-15 the chat stayed on screen while the People pane was
open and after it closed, over about 14 openings, and posting kept working;
earlier, live VPs had seen opening the People pane take the chat's place for
the rest of the meeting. So when the compose box is gone after the pane closes
(and Teams does not show the chat as turned off), the VP tries once to bring it
back, with a toolbar chat button where there is one and otherwise by clicking
the People button again. If the chat is still not back, the VP does not open
the People pane again in that meeting, logs that once, and falls back to the
count and the names it has seen. It also treats the chat as turned off: it
posts nothing more, and in every mode its detail line says that it can no
longer post or read chat messages, so chat commands and typed replies no longer
reach it (replies said aloud still do). While each participant's consent is
awaited, the detail line also says that it can no longer read the participant
list and that the owner-attests rule, where the deployment allows it, is the
way to start recording in a meeting like this one.

**The Zoom participants pane.** On the Zoom browser join the VP reads the
participant list from Zoom's participants pane, the same way as the Teams
People pane above: it opens the pane from the toolbar (the button Zoom labels
*"open the participants list pane"*), reads the display name on each row,
leaving out its own row (the one Zoom marks *me*) and any role badge after a
name, such as *(Host)*, *(Co-host)*, *(Guest)* or *(Host, me)*, and closes the
pane again at once, normally within a few seconds. A parenthesis that is not a
list of roles, such as *"Dan (Sales)"*, stays part of the name. Attendees
still in the waiting room, which Zoom shows in the same pane when the VP is a
host, are not listed; a waiting-room marker that also covers the VP's own row
is taken as part of the pane around the whole list, not as the waiting room. As on Teams, the pane is opened when the consent flow
asks for the list, at most once a minute, with the last list read used in
between; it is never opened while a message is being posted or an evidence
screenshot taken, and posts wait for it to close. The attendee count is still
the toolbar counter the VP already reads. When the pane's title shows a count
(*"Participants (N)"*, N counting the VP), the list is used only when it has
no more rows than N; a pane in any other shape (another title, no participant
rows) is not used, and the VP logs its shape once, without any names. When the
pane gives fewer names than the count, for example in a long meeting where
Zoom draws only the rows in view and the VP does not scroll the list, the seats
no name accounts for are listed as unidentified participants, as above. When
the participants button or the list cannot be found within about 3 seconds,
the VP falls back to the count and the names it has seen, and tries again a
minute later.

In the Zoom web client the participants pane opens beside the chat, and Zoom
can close the chat while the pane is open. So each time the pane closes the
VP checks that the chat compose box is on screen, and when it is not, opens the
chat once (the VP's chat panel keeper, which otherwise reopens a chat Zoom has
closed, stands aside while the pane is open). If the chat was on screen before
the pane opened and does not come back, the VP does not open the participants
pane again in that meeting, for the list or for an evidence screenshot, logs
that once, and falls back to the count and the names it has seen; the chat
panel keeper goes on trying to reopen the chat as before. A chat that was not
on screen before the pane opened (Zoom closes it while someone shares their
screen) does not count against the pane.

**The Zoom Meeting SDK's attendee list.** On the Zoom Meeting SDK join the VP
reads the list from the SDK's own attendee list (`getAttendeeslist`) each time
the consent flow asks for it, without opening anything on screen, leaving out
itself and attendees the SDK shows on hold. When the SDK gives no list within
about 3 seconds, the VP falls back to the count and the names it has seen.

The Zoom participants pane's markup (its class names, the *"Participants (N)"*
title, the *me* badge and the waiting-room list) and the SDK attendee list's
fields were written from the Zoom web client's and the SDK's published markup
and typings. One live Zoom meeting has been read so far: there the pane showed
no title the VP could find, and every row, the VP's own included, was marked as
in the waiting room, which the rule above handles. A Zoom meeting whose pane is
in neither shape behaves as before: count and names seen.

The count is the one each platform handler already reads to leave a meeting it
is alone in: whenever the count on the page changes on the Chime and Zoom
browser joins (plus a check every 30 seconds on Zoom), every 3 seconds on the
two SDK joins, every 20 seconds by default on the Teams browser join (the
Virtual Participant section's attendee poll interval) when the badge is shown,
and every 20 seconds on the Google Meet join. On the Teams browser join the
People pane's count is read at most once a minute. One person leaving and
another joining between two readings leaves the count unchanged, which the VP
cannot see; the window is as long as the interval between readings, so up to
about a minute on the Teams browser join when the badge is not shown. A
newcomer's chat consent also stands for the seat counted at the next rise of the
count, if that rise comes soon enough after it (see the each-participant rule
above): within the longest of the latest intervals between readings plus 10
seconds (for example about 13 seconds on the SDK joins, which read it every 3
seconds), and at most 75 seconds, which is also the window on the joins that
report only changes and until three readings have been seen. So if a newcomer
consents and leaves before any reading counts them, and somebody else joins
within that window, the VP does not see the one who joined. When a reading comes
later than the window, the consent is not credited and the newcomer is counted
at their next sighting.

The names are display names, as everywhere in the record. The VP's own
identities are never listed.

### When Teams turns the chat off

On Teams' anonymous (light-meetings) client, which is how the VP joins a Teams
meeting from its browser, Teams has turned the chat off for the VP shortly
after it was admitted. In live meetings on 2026-11-14 it did so 20 to 27
seconds after admission, even though the meeting's own **Meeting chat** setting
was **On**; the compose box was then replaced by *"Chat is turned off for this
meeting"*. In six live runs on 2026-11-15, with test clients and Virtual
Participants on the same client, the chat stayed open in every run, for up to
five and a half minutes and twelve posts. Why it was turned off on 2026-11-14
is not known. So the VP behaves on Teams as on Zoom and Google Meet, and
handles the chat being turned off when it happens:

- **The introduction and the notice are the same as on every other
  platform.** The configured introduction is posted with its chat commands,
  and the notice follows it at once, with its reply line and, under the
  owner-attests rule, the line saying that recording starts when the LMA user
  confirms in LMA.
- **Once the chat is turned off**, which the VP looks for with its periodic
  check of the chat pane (every 12 seconds) as well as when a post fails, it
  logs it once, posts nothing more, and does not try the notice again. A notice
  that was not posted before then is not recorded as posted, so a notify
  meeting stays `pending`, and an opt-in meeting is not recorded or transcribed
  at all (see [When the notice cannot be posted](#when-the-notice-cannot-be-posted)). The VP's detail line on the Virtual Participants
  page ends with *"The meeting chat is turned off for the Virtual Participant,
  so it cannot post or read chat messages."* The VP cannot turn the chat back
  on, so it does not look again.
- **The People pane is still read** when the chat is off, because it does not
  need the chat (see [Who is present](#who-is-present)). A chat found turned
  off after the People pane closes is treated as the chat being turned off, not
  as the People pane having taken its place, so it does not stop the VP from
  reading the participant list.

What still works when the chat is off: consent and objections said aloud
(unless **Read spoken replies** is off), the owner's **Attest that everyone
agreed** on the meeting page, and an objection recorded on the meeting page. In
opt-in these grant the meeting only if the notice was posted before the chat was
turned off.
The chat commands (`LMA leave`, `LMA pause`, `LMA start`, `LMA help`) and
replies typed in the chat do not: remove the VP from the meeting's participant
list, or end it from LMA. Where who replied matters and the chat may be turned
off, choose the owner-attests rule for Teams meetings.

### What each platform supports

| Join | Chat sender | Spoken replies | Who is present | Each participant consents | Participant list screenshot |
|---|---|---|---|---|---|
| Chime | Shown | Read, under the active speaker | Count | Yes | The chat and the attendee list are on screen together, so one screenshot has both |
| Zoom (browser) | Shown | Read, under the active speaker | Names, from the participants pane (count and names seen when it cannot be read); see [Who is present](#who-is-present) | Yes | The participants pane is opened, shot and closed again, and the VP checks that the chat is still there (see [Who is present](#who-is-present)) |
| Zoom (Meeting SDK) | Shown | Read, under the active speaker | Names, from the SDK's attendee list (count and names seen when it gives none) | Yes | One screenshot of LMA's SDK page |
| Teams (browser) | Shown on the anonymous light-meetings client (read from the heading Teams shows with each message, *"<text> by <sender>"*); not shown elsewhere | Read, under the active speaker | Names, from the People pane (count and names seen when it cannot be read); see [Who is present](#who-is-present) | Yes; **aloud only** off the light-meetings client, where senders are not read | The People pane is opened, shot and closed again, and the VP checks that the chat is still there (see [Who is present](#who-is-present)). The chat can be turned off for the VP soon after it joins; see [When Teams turns the chat off](#when-teams-turns-the-chat-off) |
| Teams (Azure Communication Services) | Shown | Read, under the active speaker | Names | Yes | One screenshot of LMA's SDK page |
| Webex (browser) | Shown | Read, under the active speaker | **None** | **No**: see [Who is present](#who-is-present) | The participants panel is opened, shot and closed again |
| Google Meet (browser) | Shown (read from the message group's header) | Read, under the speaking tile | Count | Yes | The People panel is opened and shot, then the chat reopened |

Notify, owner-attests and objections, typed or said, work on every join.
Opening and closing panels is best effort: a button the VP cannot find means a
chat screenshot without a participant list, never a held-up meeting. The panel
buttons, the participant-name reading, and spoken replies on every join were
written against each platform's current page and have not all been exercised
in a live meeting yet. On Google Meet, the chat sender reading is confirmed in
a live meeting: on 2026-11-30, in a Google Meet meeting with three guests who
typed their replies in the chat, the VP thanked each guest by name and named
the one who objected. The speaking-tile reading, which names the person behind
a spoken reply, has not been confirmed in a live meeting (see
[Google Meet](virtual-participant.md#google-meet) in the Virtual Participant
guide), so a reply said aloud on Meet could be recorded under the wrong name
until it is. Typed replies need no workaround; where participants may reply
aloud and who replied matters, use the owner-attests rule on Meet. On the Teams
browser join, the
People pane's list, the message headings and their senders (the organizer's
and an anonymous guest's) were measured in live meetings with test clients on
2026-11-15, but the VP's own reading of them has not yet run in a live meeting.

### Evidence screenshots

When the meeting's status becomes `granted` (in notify, once the notice is
recorded as posted), and on every objection, the VP takes a screenshot of the
meeting page with the chat open, then, where the platform allows it, opens the
participant list, takes a second one, and puts the chat back.

Each consent typed in the chat also gets a chat screenshot of its own, taken as
soon as the reply is read, and kept with the message it was read from (see
[Evidence for each typed reply](#evidence-for-each-typed-reply)). When the
consent that grants the meeting was typed in the chat, the screenshots taken at
the grant are then of the participant list only, noted *"Participant list when
consent was granted"*: the replies already have their own chat images, and one
image of a busy chat cannot show replies that have scrolled out of view.

Before the chat's screenshot the VP makes sure the chat is open: on Google
Meet and the Zoom browser join it opens the chat panel if it is closed, and on
the Teams browser join it brings the chat back the one way it ever does (the
toolbar's chat button, where the client has one). Each of these does nothing
when the chat is already open, because the toolbar buttons are toggles. On
Webex the chat is not reopened, because its toggle does not say whether the
chat is open; on Amazon Chime and the SDK joins the chat is always shown.
When the screenshots are for a reply typed in the chat, the VP then scrolls
that reply's message into view, so that the reply the image is checked for is
on screen: the element carrying the platform's id for the message where the
chat's elements carry it, else the latest message with the reply's words whose
element also shows the sender's name (several participants often send the same
words), else the latest message with the words. This is best effort: a chat that renders
only the messages in view (the Teams chat pane can) may not have the reply to
scroll to, and the screenshot is then taken as the chat stands.

On the Teams browser join the participant-list screenshot is taken under the same check of
the chat as the People pane reading, and is not taken once the VP has stopped
opening the People pane in that meeting. The screenshots
are taken from the meeting page itself, so nothing open in the live view covers
them. Each is a JPEG stored in the recordings bucket under
`lma-consent-evidence/<meeting>/` and added to the record with
`addMeetingConsentEvidence`, with a note of what it shows and the event it was
taken for: *"Meeting chat after the notice was posted"* (notify) when the
status becomes `granted` with no objection on the record; in opt-in under the
each-participant rule, *"Meeting chat when Jeremy Feldman consented"*, naming
the participant whose consent completed it, both the first time and when it is
granted again after a newcomer consented; *"… when consent was granted"* under
the owner-attests rule, where the owner's attestation grants it;
*"Meeting chat when Bo Chen objected"*; *"… after an objection for Bo Chen was
recorded in LMA"*; and, when capture resumes after an objection, *"Meeting chat
when Bo Chen consented"*, naming the latest participant to consent after the
latest objection on the record. Each image is also stored against the event it
was taken for (`EventId`: the objection, or the consent that granted or resumed
the meeting; none for the notice or an attestation), which is how the meeting
page and the downloads link a timeline line to its screenshots, and with the
names the VP itself is shown under in the meeting (`OwnNames`, from its
display name), so that the check never reads one of the VP's own messages as a
reply, whatever the deployment named the VP.

The VP asks for the vision-model check (`verifyMeetingConsentEvidence`) of the
chat screenshot, without waiting for it, only when the images are for a reply
typed in the chat, or for no single reply (the notice posted, an owner's
attestation). A participant list on its own is never checked, because the
check reads a chat for the notice and the replies, and the meeting page and the
download show it as *"Not checked: participant lists are kept as a record"*.
Nor are the screenshots checked that were taken for a reply not typed in the
chat: a consent or an objection said aloud, one recorded in LMA (**Record an
objection**, or `recordMeetingConsentEvent` through the API), or a consent
given in advance. Such a reply never appears in the chat as a participant's
message, and LMA's own announcement of it is not read as one. A spoken reply is
evidenced by its event, with the words as transcribed, `voice` as its source,
and its link to the transcript line it was read from (see
[Which speaker gave a reply](#which-speaker-gave-a-reply)), and, where the
meeting's captions showed it, by an image of that caption line, which is
stored against the event with a note such as *"Caption line when Bo Chen
consented aloud"* and is checked automatically (see [Replies read from the
meeting's captions](#replies-read-from-the-meetings-captions) and [Checking an
image of a caption line](#checking-an-image-of-a-caption-line)). A caption
line image is checked, so it is stored whether or not **Keep evidence
screenshots** is on, and with it off is deleted once its check is stored. With **Keep
evidence screenshots** on, those images are kept and listed like the others,
and the owner or an Admin can still check them with **Check with model**; the
check then does not look for the spoken reply in the image.

### Evidence for each typed reply

Each consent or objection typed in the meeting chat is kept with:

- **its own chat screenshot**, taken when the VP reads the reply, with that
  reply scrolled into view, stored against the reply's event (`EventId`);
- **the message as read** (`ChatMessage` on that evidence entry): the sender's
  display name and the text as the VP read them; the platform's id for the
  message and the time the platform shows with it, where it gives them; when
  the VP read it (`ReceivedAt`); and the message's element on the meeting page
  (its HTML, as found when the reply was scrolled into view), stored as a
  SHA-256 of what was read (at most 16,000 characters) and its first 1,500
  characters (`Snippet`). An SDK join keeps the meeting SDK's message where its
  element is not found: its id, time, sender's display name and text, and
  nothing else the SDK's event carries. A reply whose element is not found
  keeps no snippet (`SnippetSource` `none`). An SDK join's time is the
  message's own time as an ISO 8601 timestamp.
- **its own check**: the vision-model check of that screenshot is told the
  reply it was taken for (its sender and text), and looks for it under the name
  written with it. A meeting app shows a round avatar with the sender's first
  letter or two beside each message; a reply the model lists under those
  letters, with the subject reply's text, is taken as the subject reply's.

What each platform gives:

| Platform | Message id | Time shown with the message | Message element |
|---|---|---|---|
| Google Meet | Yes (`data-message-id`) | Yes, the group header's time | Yes |
| Zoom (browser join) | Yes | Yes | Yes |
| Microsoft Teams (browser join) | Yes | Yes | Yes |
| Webex | Yes | No: the chat shows none | Yes |
| Amazon Chime | No | No: the chat shows none | Yes |
| Teams through Azure Communication Services, Zoom Meeting SDK | Yes | Yes | The page element, else the SDK's message |

The message as read is part of the consent record and kept as the record is,
including when **Keep evidence screenshots** is off and the screenshot is
deleted after its check. Deleting the transcript after the summary removes the
element's HTML (`Snippet`) and the message id from every typed reply's message;
it keeps the sender and text, the platform's time, when it was read, and the
element's SHA-256 and length. A message recorded after the transcript was
deleted is stored without them.

The meeting page's **Consent** section shows, under each reply's screenshot,
the message as read, the platform's time and id, when LMA read it, and the
message element (as text, never rendered) with its SHA-256.
`get_meeting_consent` gives the same in its `evidence` list, without the
images. The meeting export does not include evidence.

A VP keeps at most 24 images per meeting (see below), and at most 18 of them
are screenshots of typed consents. In a meeting with more typed consents than
that, the later ones are still recorded as replies and still count towards
consent, but get no screenshot (and so no message as read) of their own. The
remaining images are kept for the participant list when consent is granted and
for objections, so those still get screenshots however many people typed their
consent first.

A meeting's consent record is held to a fixed size. When it has to be shrunk
to fit, the message element of each typed reply is given up after the
evidence checks' explanations, then the words of each message as read, oldest
first, then the rest of each message but its element's SHA-256 and length,
where it was read from and when; the speaker links go last. The meeting page
then says what was not kept.

With **Keep evidence screenshots** off, the VP stores only the screenshots it
asks to have checked: the chat screenshot (or, where the chat and the
participant list are on screen together, the one screenshot of both) after the
notice, when consent is granted or resumes by a consent typed in the chat (or
by an attestation), and when an objection is typed in the chat. It stores no
participant list screenshot, and nothing for a reply said aloud, recorded in
LMA or given in advance, because each image is deleted once its check is stored
and these would never be checked. This is deliberate for participant lists: a
participant list cannot be checked, so with **Keep evidence screenshots** off
no participant-list screenshot is ever kept, and the record's participant list
(`Participants`, `ParticipantsSeen`) is the only record of who was present.
Each stored image is deleted after its automatic check, and the
entry keeps the check, so the meeting page shows it as deleted after its check
and offers no **Check with model**. A manual check started on the meeting page
just before the automatic check deleted the image fails, and the entry then
shows the same deleted state. The VP reads the setting from the consent API
when consent starts; if it cannot, it treats the setting as off. An image whose
automatic check fails, or that was uploaded but could not be added to the
record, stays until the meeting is deleted or its record expires.
Neither the screenshots nor the
check ever hold up the meeting: a failure is logged and the meeting carries on.
A VP keeps at most 24 images per meeting, below the record's 30, and takes no
more after that. Before leaving after an objection it waits up to 30 seconds for
that objection's screenshots.

### Not done yet

- The notice is posted in the chat only, not spoken by the voice assistant, so
  a participant who cannot see the chat hears no request to reply, and an
  opt-in meeting whose chat the VP cannot post in is not recorded (see
  [When the notice cannot be posted](#when-the-notice-cannot-be-posted)).
- [Spoken replies](#spoken-replies) have been exercised in a live meeting on
  the Teams browser join with Amazon Transcribe only: a spoken objection and a
  spoken consent were recorded under the speaker's name, though one of two
  objections was not heard as one, so it had to be said again. How reliably a
  short reply is heard on the other joins and on the ASR MicroVM engine, and how
  often it is attributed to the right speaker, has not been measured.
- A spoken reply is kept only as its event: the words as transcribed, the
  speaker's name, `voice` as the source, the time and, where it was linked, the
  transcript line it was read from. No audio of it is kept, and while capture
  is withheld nothing else of the meeting audio is either. Keeping an audio
  clip of a spoken reply has not been decided: it would mean keeping audio
  before everyone has agreed.
- An evidence screenshot is taken of the chat, and its check reads only what
  the chat shows. A reply typed in the chat is scrolled into view before the
  screenshot where the VP can find it, but a chat that renders only the
  messages in view may not have it; the check then reads `not_visible` and
  names the participant. On the Teams browser join the chat screenshot does not
  always show the latest messages. Opening the chat and scrolling a reply into
  view have not been exercised in a live meeting.
- With **Keep evidence screenshots** off (it is on by default) an image is
  deleted once its check is stored, so the record keeps the check's result
  and no image, and no participant-list screenshot is kept.
- Spoken replies are not read while the transcript is paused with `LMA pause`
  (nothing is sent to the engine then); replies in the chat still are.
- The screen recording does not resume once capture has been withheld after it
  started (see [Objections](#objections)).

## Stream Audio/Video and the Desktop Capture App

Stream Audio/Video sends a meeting's audio to the WebSocket transcriber, which
creates the meeting. Neither the page nor the user's browser can see the
meeting's participants or its chat, so the consent step is the LMA user's own:
they share the notice, and confirm that it was shared or, in opt-in, that
everyone agreed. The transcriber records that confirmation on the meeting, as a
backend role, and is the component that decides whether audio is transcribed
and recorded. The Desktop Capture App uses the same protocol, described in
[the WebSocket streaming API](websocket-streaming-api.md#615-meeting-consent-frames),
and the same rules; [The Desktop Capture App](#the-desktop-capture-app) below
says where it differs.

### The consent step

When the page opens its connection to the transcriber it asks for the consent
settings in force (a `CONSENT_SETTINGS` frame). With the mode Off, or a
transcriber that does not answer, the page shows no step and streams as before.
Otherwise a **Meeting consent** panel appears above the Start button with:

- **The notice** for the mode in force (the consent request in opt-in), its
  placeholders filled with the meeting owner field and the meeting topic, and a
  **Copy notice** button for pasting it into the meeting's chat.
- **The confirmation**: in opt-in, *Everyone in the meeting agreed to it being
  recorded and transcribed*; in notify, *I have told everyone in the meeting,
  with the notice above*. With it, **how**: out loud, in the meeting chat, or in
  the invitation's terms, and an optional note.
- **Capture evidence** (optional): the browser asks which tab or window to
  share; one frame of it is kept as a JPEG and the capture stops at once. While
  streaming, the button takes a frame of the tab being streamed, with no prompt.
- **Participant objected**, while streaming, with an optional name.

In **opt-in**, Start is refused until the confirmation is ticked and a method
chosen. The page sends its consent step with every `START`, as mode Off when it
has not read the settings yet (Start pressed straight after opening the page,
or the settings unavailable), so the transcriber refuses an opt-in meeting the
page did not ask about, rather than treating it as a client without a consent
step; the page then reads the settings again and shows the step. In **notify**, streaming may start without them; the notice is then not
recorded as posted, so the meeting's status stays `pending`, which in notify
still allows capture.

With **Also record screen video** on (see
[Screen Video](stream-audio.md#screen-video)), the notice ends with the
deployment's **Video sentence** (see [When video is recorded](#when-video-is-recorded)),
so the notice the consent record keeps says the screen was recorded. In opt-in the video starts
only once the transcriber has granted the meeting's consent; an objection ends
the video with the meeting, and what was recorded until then is kept.

### What the transcriber records, and when

The confirmation travels in the `consent` field of the `START` frame. The
meeting does not exist yet at that moment: the transcriber puts the meeting's
start on the Kinesis stream, and the call event processor creates its row a
moment later. So the transcriber waits for the row, retrying for up to 30
seconds, reads the meeting's owner, and then, if it is the signed-in user who
streams, through the meeting consent API:

1. starts the meeting's consent in the deployment's mode, naming the rule
   **The meeting owner attests** for opt-in, with the meeting owner field and the
   topic for the notice's placeholders;
2. records the notice as posted, if the user confirmed, with the channel the
   method implies (out loud: `voice`; chat: `chat`; invitation: `invite`) and
   the text as the page showed it. This is the only way a streaming client's
   notice reaches the record: `recordMeetingConsentNotice` accepts backend
   roles only, so the Stream Audio page, the browser extension and the Desktop
   Capture App never call it themselves, and the notice is recorded at the time
   the capture session starts;
3. in opt-in, relays the attestation, which the record attributes to the
   meeting's owner (the signed-in user who streams), with the method and the
   note, or a sentence saying how everyone agreed when there is no note. When
   an Admin streams into another user's opt-in meeting that the owner has not
   attested, steps 1 and 2 run and this step does not: the attestation is the
   owner's own. The Admin's connection is answered with
   `OWNER_ATTESTATION_REQUIRED` and captures nothing, and the owner's meeting
   goes on, pending until the owner attests from the meeting's page;
4. stores any evidence image under the meeting's evidence folder, adds it to
   the record, and asks for it to be checked with the vision model
   (`verifyMeetingConsentEvidence`). The check is supporting evidence and does
   not change the status (see
   [Checking evidence with a vision model](#checking-evidence-with-a-vision-model));
   if the check fails, the image is kept unchecked. A meeting may send at most
   five images, each a JPEG or PNG of at most 3.75 MB; an image that is refused
   or could not be stored does not count towards the five.

After each step the transcriber tells the page what the record says, and the
page shows it. The transcriber records the step after `START` rather than the
page recording it itself, because the page cannot know when the meeting's row
exists and only a backend role may add evidence.

### How capture is gated

- **Notify:** audio is transcribed and recorded from the start, as notify
  allows until somebody objects. If the consent record cannot be written, the
  meeting goes on and the page says so: `CONSENT_NOT_RECORDED` when the record
  could not be started, `NOTICE_NOT_RECORDED` when only the notice could not be
  recorded as posted.
- **Opt-in:** nothing is transcribed or recorded until the record answers that
  the meeting may be captured, usually a second or two after Start. Audio sent
  before then is discarded, not buffered. The record grants the meeting only
  once the notice is recorded as posted (step 2 above) and the attestation is
  recorded, so if the notice cannot be recorded the meeting is not captured, and
  the page shows `NOTICE_NOT_RECORDED` with *"…an opt-in meeting starts only
  once its notice is recorded."* If the record cannot be written —
  the meeting was not created in time, the API refused the attestation, or the
  transcriber has no API configured — the meeting is ended without anything
  having been captured, and the page says why.
- **An objection:** **Participant objected** stops the page's capture, and the
  transcriber stops transcribing and recording at once, before the objection is
  written, ends the meeting as if the page had sent `END`, and records the
  objection (under the name given, or *A participant*, with source `voice`).
  What was captured before the objection is kept: an objection stops capture,
  it does not delete what was captured while capture was allowed. A meeting
  whose record answers that it may not be captured is ended the same way.
- **An Admin's connection to another user's opt-in meeting** is captured only
  once the owner has attested; until then it is answered with
  `OWNER_ATTESTATION_REQUIRED` and its capture is dropped, without ending the
  meeting.
- **A refused meeting** (opt-in without the confirmation, or a deployment the
  page cannot satisfy) is not created at all: the transcriber answers with the
  reason and closes the connection.
- **Video:** a desktop video stream for a meeting is refused while the meeting's
  consent does not allow capture, and is finalized when an objection stops it.

An opt-in deployment whose rule is **Each participant consents** and that does
not **allow a different choice per meeting** cannot be satisfied from Stream
Audio/Video or the Desktop Capture App, which have no participant list: the page or
the app says so and Start is refused.
Use a Virtual Participant for such meetings, or allow a per-meeting choice.

If the transcriber cannot read the consent settings when a meeting starts, it
records the page's step in the mode the page showed, and the meeting consent
resolver, which reads the settings itself, decides: in either mode nothing is
transcribed or recorded until the record answers that the meeting may be
captured, and if the record refuses the step the meeting is ended. A client
without a step is then captured, since nothing says that a step is needed.

### The Desktop Capture App

The macOS and Windows apps show the same step in their panel (see
[Meeting consent in the Desktop Capture App](desktop-capture-app.md#meeting-consent-notify-and-opt-in-deployments)),
and the transcriber records and gates it exactly as for Stream Audio/Video. The
differences:

- **Reading the settings.** The app connects to the transcriber only when a
  recording starts, so it asks for the settings on a short-lived connection of
  its own when the user signs in, when the panel opens, and at Start if it has
  no answer yet. A transcriber that does not answer within six seconds is
  treated as one that predates the consent frames: no step is shown. The app
  still sends its step with `START`, as mode Off, as Stream Audio/Video does, so in an
  opt-in deployment the transcriber refuses the meeting and the app reads the
  settings again rather than being treated as a client without a consent step.
- **Evidence** is one frame of the screen or window selected as the
  screen-video source in the app's Settings, taken with the capture permission
  the app already holds (on macOS, ScreenCaptureKit, macOS 14 or later). It can
  be taken before Start, when it is sent once the meeting starts, or while
  recording, when it is sent at once.
- **Reconnects.** The app sends a fresh `START`, with the same consent step, each
  time its connection drops and reconnects. The transcriber finds the meeting's
  record already started and does not record the notice or the attestation a
  second time; in an opt-in meeting the first second or so of audio after each
  reconnect is discarded until the record answers again. A meeting somebody
  objected to is not resumed: the transcriber refuses it and the app stops.
- **Screen video** of an opt-in meeting starts once the meeting's consent allows
  capture, since the transcriber refuses a video stream before that.
- **The command line** (`--cli`) prints the notice and takes the confirmation as
  `--consent-method verbal|chat|invite_terms`, with an optional `--consent-note`.

### Clients without a consent step

Clients that show no consent step — the Stream Audio
embed (`#/embed?component=stream-audio`), browser extension builds and Desktop
Capture App builds from
before the consent step, and scripts written against the streaming API — send
`START` without a
`consent` field. In Notify or Opt-in the transcriber treats such a meeting by
the setting **Streaming clients without a consent step**:

- **Accept with a warning** (the shipped default): the meeting is recorded and
  transcribed as before, with no consent record, and the transcriber logs a
  warning naming the meeting. This keeps existing desktop builds and
  integrations working while they are updated, but it means that **in an opt-in
  deployment such a meeting is captured without anybody having confirmed
  consent**. Its meeting has no consent record, and `getMeetingConsent` reports
  it as not allowed.
- **Refuse:** the meeting is not created, recorded or transcribed; the client is
  sent a `CONSENT_STATE` frame with the code `CONSENT_REQUIRED` and the
  connection is closed. A client without the consent step does not read that
  frame either, so the Stream Audio embed and older browser extension builds show only
  that the connection closed, and each reconnect is refused again. Choose this
  only once every client in use shows the consent step, and not while the
  Stream Audio embed or an older browser extension build is in use.

When the transcriber cannot read the consent settings at a meeting's start, it
does not know the mode or this setting, so it refuses a meeting from a client
that sent no consent step, whatever the setting holds and whatever the mode is,
including Off. The refusal is the one **Refuse** gives: the meeting is not
created, recorded or transcribed, the client is sent a `CONSENT_STATE` frame
with the code `CONSENT_REQUIRED` and a message saying that the consent settings
could not be read, and the connection is closed. The transcriber logs the
refusal, with the meeting's CallId, as a `[CONSENT]` warning after the warning
that the settings could not be read; no metric counts it. This applies to a
reconnect as well: a client without a consent step whose connection dropped
mid-meeting is refused if the settings cannot be read when it reconnects.
Starting the meeting again once the settings can be read captures it as the
setting says. A client
that sent a consent step is treated as before: its step is recorded in the mode
it was shown for, and capture waits for the record.

### Uploaded recordings

**Upload Audio** has no consent step: the recording was made outside LMA, which
cannot ask the people in it. An uploaded recording is therefore not held to the
meeting's consent mode, and the setting **Uploaded recordings** decides whether
it is accepted at all:

- **Allow** (the shipped default, and what every preset leaves it at): the
  upload relies on the consent obtained when the recording was made. The Upload
  Audio page says so above the file picker: *By uploading a recording, you confirm that everyone in it agreed to being recorded when it was made, and that it may be transcribed and summarized.*
- **Refuse uploads:** `createUploadMeeting` refuses every upload, whatever the
  mode, and the Upload Audio page shows why: *Uploading a recording is turned off on this deployment (Meeting Consent › Uploaded recordings: Refuse uploads).* No upload job is created
  and no upload link is given.

When the consent settings cannot be read, an upload is refused, with a message
asking to try again. **Streaming clients without a consent step** does not
apply to uploads.

## Consent given in advance

A person on a meeting's [participant list](virtual-participant.md#participant-list)
can say, before the meeting, that they agree to its being recorded and
transcribed. They do it signed in to LMA on the **My consents** page: from the
meeting's **consent link**, for that meeting or its organizer's meetings, or
with no link at all, for the meetings one organizer holds or for every meeting
on this deployment, until a date (a **standing consent**; see
[Giving consent without a link](#giving-consent-without-a-link)). They see and
withdraw everything they gave on the same page. Every role has the page: an
Admin, a User and a Participant each see their own consents only.

My consents is an ordinary page of the web UI, in the same layout as the
others: the side navigation (a Participant's shows their own pages), the
notifications, breadcrumbs and a help panel (the **(i)** button). The **My
consents** entry in the navigation, and every link to the page in LMA, opens it
in the same tab.

**After signing in, a Participant may land on My consents.** When the
deployment takes consent given in advance, a Participant who signs in without
a link and has no consent on record (in force or not) is taken to My consents
rather than their home page, with an information banner: *"Meetings recorded
with Live Meeting Assistant ask everyone for consent. You can record your
choice here to avoid being asked in every meeting — for one meeting, for
meetings with an organizer, or for all meetings on this deployment. You can
change or withdraw it at any time, and you can still object in any meeting."*
**Not now** dismisses the banner and does nothing else; nothing is recorded,
and from then on signing in opens the home page. The banner is shown on My
consents opened without a link, not on a meeting's consent page. The dismissal is kept in that
browser's local storage, under the person's Cognito sub, so it is per person
and per browser: it is a display preference, not a consent decision, so it is
not stored on the server. Admins and Users are never redirected.

### The meeting's consent link and the invitation

A meeting's consent link opens My consents with the meeting named:
`<web UI address>/#/consents?meeting=<CallId>`, or, for a Virtual Participant
that has not created its meeting yet, `…/#/consents?vp=<Virtual Participant id>`.
Once that Virtual Participant has created its meeting, its link is read as the
meeting's, with the meeting's own participant list.

The meeting's owner sends it. In the **Participants** section of the meeting
page, or of a Virtual Participant's page, the owner (and only the owner, not an
Admin or someone the meeting is shared with) has **Invite participants to
consent** whenever the list has people on it: before, during and after the
meeting. The list itself can be changed at any time, on either page (see
[One list at a time](virtual-participant.md#one-list-at-a-time)), so people
added once the meeting has started can be sent the link too. It shows one
email to everyone on the list: the addresses, a subject
and a text with the one link. **Open in mail app** opens it in the owner's own
mail client (a `mailto:` link), and **Copy text** copies it. LMA does not send
it. When the list is too long for a mail link, the mail app opens without the
recipients and the page says so; copy the text instead.

The **Create accounts for participants without one** button (see
[Participant accounts for a meeting](user-management.md#participant-accounts-for-a-meeting))
sends each new account Cognito's invitation, which then also names the meeting
and gives its consent link, so a new Participant can consent once they have
signed in. An Admin can do the same for one new account of any role from
User Management, with **Create user**'s optional **Meeting to invite them to**,
which also adds the address to the meeting's list (see
[Inviting a new user to a meeting](user-management.md#inviting-a-new-user-to-a-meeting)).

While **Allow consent given in advance** is on, every invitation LMA has
Cognito send also mentions the **My consents** page, with a link to it: a
Participant's has a short, neutral paragraph saying that meetings recorded with
LMA ask everyone for consent, that the person can record a choice on My
consents after signing in, for one meeting, for meetings with a particular
organizer or for all meetings on this deployment, for a period they choose,
that they can change or withdraw it at any time, and that they can still
object in any meeting; a User's
or an Admin's has one line saying where the page is. It never asks for
consent. With the setting off, or when it cannot be read, nothing is said
about it. See
[What the invitation says about consent](user-management.md#what-the-invitation-says-about-consent).

The page needs sign-in, and checks that the email address the user pool holds
for the signed-in account (it must be verified) is on that meeting's participant
list, compared ignoring case. So one link serves everybody on the list, and
somebody who is sent it but is not on the list cannot consent with it. The
accounts User Management and **Create accounts for participants without one**
create have a verified address; an account without one (the stack's first
Admin, for example, unless its address was verified) is told on My consents
that it has no verified email address, and cannot give consent in advance.

**Someone not on the list** is told *"You are not on this meeting's list"*,
with the address they signed in with. Nothing about the meeting is shown to
them, not even its name, and nothing is recorded about their consent. They may
choose **Ask to be added**, with their name if they like. That is shown in LMA,
never sent by email, to the people who see the meeting's participant list: its
owner, the users it is shared with and Admins. The page says so before they ask.

- For a meeting that exists, it is a [meeting notification](meeting-notifications.md)
  of category `meeting` and type `participant_list_request`, with the person's
  name and address and a button that copies them. Like every meeting
  notification, it reaches everyone who can see the meeting in LMA, not only
  its owner. A Participant the meeting is shared with does not receive meeting
  notifications. Its owner and Admins also see it in the **Participants**
  section of the meeting page's Details tab, and of its Virtual Participant's
  page, as *Asked to be added*, read from that notification, until the person
  is on the list.
- For a Virtual Participant that has not created its meeting yet, it is kept on
  the Virtual Participant, which the people who can see it can read (its owner,
  the users it is shared with and Admins), and shown in the **Participants**
  section of its page, as *Asked to be added*, to its owner and Admins, until
  the person is on the list. The newest 20 are kept. When the Virtual
  Participant creates its meeting, each one still waiting reaches the meeting
  too, as below.

The owner adds them to the list as usual. A person is asked for once per meeting
in 30 days, however often they choose the button, and one person may ask at
most 20 times a day.

#### Asking to be added before the meeting exists

A request kept on a Virtual Participant is published to its meeting when the
Virtual Participant creates it. The call event processor creates the meeting
from the Virtual Participant's START event; right after it does, it reads the
Virtual Participant's requests and publishes each one from a person not on the
participant list the meeting was created with, as the same
`participant_list_request` notification a request made on the meeting is, with
the same key for the same address. So the meeting's notifications show it,
and a later request from that person, or the same request published again,
updates that one notification rather than adding a second. This happens only
for the Virtual Participant whose row names this meeting and whose owner owns
it, and only on the START that created the meeting, not a redelivered one or a
rejoined session's. The requests also stay on the Virtual Participant's page.

A Virtual Participant puts the meeting's CallId on its row when it starts,
before its meeting exists, so a request made between that moment and the
meeting's creation is still kept on the row. A request kept while the meeting
is being created could be missed by that read, so once a request is kept, the
meeting is looked for again, and if it now exists the request is published to
it as well. Both reads are consistent: the call event processor reads the
Virtual Participant's row after the meeting is created, and the request is
followed by a read of the row and then of the meeting. Whichever comes second,
the meeting's creation or the request, the read after it sees the other, so the
request reaches the meeting; when both publish it, the shared key makes the
second update the first. A publish that fails at either
point is logged and the request stays on the Virtual Participant's page; it
does not fail the meeting's creation or the request.

### What a consent covers

A meeting's consent page offers two scopes:

- **This meeting only.** It counts for the meeting the link names, by its
  CallId or by the Virtual Participant that creates it, for at most the
  deployment's longest period (365 days as shipped).
- **Meetings organized by `<owner>`, until a date.** Every meeting owned in LMA
  by the meeting's owner, until the end (23:59:59 UTC) of a date the person
  chooses, at most **Longest consent given in advance, in days** ahead (365 as
  shipped, never more). It can be limited to the meetings that carry one of the
  meeting's [labels](meeting-context-and-checklist.md), key and value
  compared exactly. A listed person therefore sees, on the consent page, the
  meeting's name, its organizer and its labels; a Participant does not see the
  labels anywhere else.

On the meeting's consent page, a standing consent is for that meeting's owner;
without a link the person names the organizer themselves (below). A new consent
for the same thing (the same meeting, the same organizer and label, or every
meeting on the deployment) replaces the one before it, which is kept marked
**Replaced**.

### Giving consent without a link

Opened with no link (`<web UI address>/#/consents`), My consents offers
**Give a standing consent**, to any signed-in person, whatever their role and
whether or not they are on any meeting's participant list. Nothing is chosen
for them; they pick one of:

- **Meetings organized by one person, until a date.** The person types the
  organizer's email address, the address the organizer signs in to LMA with
  (LMA's usernames are email addresses). It is compared with each meeting's
  owner ignoring case, and is kept in lower case. The page suggests the
  organizers named on the person's own earlier consents, and nothing else. It
  can be limited to the meetings with one label, typed as its name and value,
  compared exactly.
- **All meetings on this deployment, until a date.** Every meeting on the
  deployment, whoever organizes it.

Either runs to the end (23:59:59 UTC) of a date the person chooses, at most
**Longest consent given in advance, in days** ahead: 365 as shipped and in the
*Standard*, *Customer account*, *Internal meetings* and *Minimised content*
presets, 180 in the two *Regulated* presets and *Team-hosted (external
meetings)*. The setting is read when the consent is given, so
a deployment that shortens it applies the new limit to consents given after the
save.

**The organizer is never looked up.** The page and the API answer the same
whether or not anyone has the address typed: they do not say whether it
belongs to an account, and offer no list of users or organizers to choose
from. That keeps the user list from a Participant, who otherwise sees only the
meetings shared with them. An address nobody organizes with simply covers no
meeting.

**The text is the deployment's.** A standing consent is given with the same
**Consent text (given in advance)** as one from a meeting's link, shown before
the person agrees and stored exactly as shown, with its SHA-256 hash and
version, by the same hash check. Without a meeting, `{organizer}` is the
address typed (or *the organizer of each meeting* for every meeting on the
deployment), `{meeting}` reads *the meetings this consent covers*, and
`{scope}` says what it covers, with the date: for example *every meeting on
this Live Meeting Assistant deployment that I am listed for, until the end of
2027-03-31 (UTC)*.

**It counts only where the person is listed.** A standing consent, like every
consent given in advance, counts in a meeting only for an attendee matched to
the person on that meeting's participant list (see
[In the meeting](#in-the-meeting)). It gives no access to any meeting, and an
objection in the meeting still wins.

**Allow consent given in advance** decides whether standing consents can be
given, as it does for the consent link; with it off the page says so, and the
person can still read and withdraw their own. There is no separate setting for
which scopes are offered.

### What is recorded

The page shows the exact text the person agrees to, read from the server for
the scope, date and label chosen, and the consent is stored only if that is
still the text the server would store (by its hash); otherwise the page asks
them to read it again. The text comes from **Consent text (given in advance)**,
with `{organizer}`, `{meeting}` and `{scope}` filled in. Each consent is kept in
the meetings table under the person's address and holds:

| Field | Meaning |
|---|---|
| `Email`, `Subject`, `Username` | The address the user pool holds for the account, in lower case, the account's Cognito sub and its username |
| `Scope` | `meeting`, `organizer` or `deployment` (every meeting on the deployment) |
| `CallId`, `VirtualParticipantId`, `MeetingName` | The meeting it was given from, as named then; absent on a standing consent given without a link |
| `Organizer`, `LabelKey`, `LabelValue` | The meeting's owner, or the address typed without a link, and the label an `organizer` consent is limited to; absent on a `deployment` consent |
| `GrantedAt`, `ValidUntil` | When it was given, and until when it counts |
| `WithdrawnAt`, `WithdrawnReason` | When it stopped counting, and why: `withdrawn`, `replaced`, `account_deleted`, `withdrawn_by_admin` (an Admin, on the person's behalf) or `erased` (withdrawn just before an Admin deleted the record) |
| `WithdrawnBy`, `WithdrawnNote` | For a consent an Admin withdrew on the person's behalf: the Admin's username, and the note they gave, if any |
| `ItemType` | `advance_consent`, which lists the consent in the meetings table's `TypeDateIndex` for the [All consents (admin)](#administering-consents-given-in-advance) view. Consents given before this was written get it from the stack update's backfill |
| `NoticeText`, `NoticeHash`, `NoticeVersion` | The exact text agreed to, its SHA-256, and the first 12 hex digits of the SHA-256 of the configured wording it came from |
| `Source` | `pre_meeting` |
| `DeviceDetails` | Only with **Keep sign-in device details with consents given in advance** on: the request's source IP address and the browser's user agent |

By default nothing about the device is kept. The setting is off in the shipped
defaults and in every preset; decide it with whoever advises your organisation
on consent records, since an IP address is personal data. My consents and the
API say whether device details were kept with a consent, and never return them.

The names an account goes by in meetings are kept in the same partition as its
consents (`PK = pmc#<address>`, `SK = account-names`):

| Field | Meaning |
|---|---|
| `Email`, `Subject` | The account's address in lower case and its Cognito sub; the names count only while that account holds the address |
| `DisplayName`, `ShortNames` | The names, as described in [The match is by display name](#the-match-is-by-display-name) |
| `ConfirmedNames` | Those of the names an Admin set or confirmed, as they are compared (trimmed, case-folded, spacing collapsed); only these count in a match |
| `ConfirmedAccountName` | The user pool's `name` attribute as an Admin confirmed it, compared the same way; the attribute counts in a match only while it is still that value |
| `PhoneNumbers` | The phone numbers the person joins meetings from, each its digits with the country code (E.164 without the `+`), as described in [Attendees who join by phone](#attendees-who-join-by-phone) |
| `ConfirmedPhoneNumbers` | Those of the numbers an Admin set or confirmed; only these count in a match |
| `ConfirmedBy`, `ConfirmedAt` | The Admin who last confirmed names, and when |
| `UpdatedAt`, `UpdatedBy` | When they were last changed, and the username that changed them (the person or an Admin) |

Each name of at least three characters also has a search entry for the
participant list's account search (`PK = acn#<its first three characters>`),
holding the name, the address and the display name, written and removed with
the names. Phone numbers have no search entry: nobody finds an account by its
number. The names are not part of any meeting: a meeting's record keeps only
which kind of name matched (`MatchedNameSource`), never the name's owner's
address, and for a phone number only the number masked but for its last three
digits (`MatchedPhoneNumber`), never the full number.

A request to be added to a meeting's participant list is kept under the meeting
(`PK = pmr#c#<CallId>` or `pmr#vp#<id>`, `SK = <address>`) for 30 days, with a
pointer to it under the person's address (`PK = pmc#<address>`, `SK` the
request's own key) that expires with it, so deleting everything kept for the
person finds it.

Deleting a meeting deletes each person's consent to that one meeting and every
request to be added to its participant list, with its pointer, before the
meeting record; so does the expiry of the meeting record, as far as they can be
found without it. A consent for the organizer's meetings or for every meeting,
the names a person goes by in meetings and their daily count of requests are
the person's and are kept. Deleting the meeting takes it off each such
consent's list of the meetings that counted it (`AppliedAt`); after an expiry,
the list may keep the meeting's ID until the consent expires. See
[Deleting a meeting](privacy-and-data-handling.md#deleting-a-meeting).

### Withdrawing

**Withdraw** on My consents ends a consent at once: from then on it is no
longer in force, and a meeting in progress that counted it records an objection
from that attendee (see [In the meeting](#in-the-meeting)). The record stays, marked withdrawn with the time, so
what the person agreed to and when they withdrew remain on record. Deleting an
account in User Management withdraws the consents that account gave, with the
reason `account_deleted`, or, with **Also permanently delete their consent
records** ticked, erases them (see
[Administering consents given in advance](#administering-consents-given-in-advance)).
An Admin can also withdraw a consent on the person's behalf; My consents then
shows it as *Withdrawn by an administrator*, with the Admin's note.

**A consent belongs to the account that gave it.** Each consent keeps the
Cognito sub of the account that gave it (`Subject`). A person's My consents
lists, and they can withdraw, only the consents their own account gave, and a
meeting counts a consent only when the account that holds the listed address
now gave it. So a consent given by an account that was later deleted never
counts for, and is never shown to, a new account created with the same
address. When the user pool cannot be read while attendees are matched,
nothing given in advance is counted in that listing.

A consent is kept until **`MeetingRecordExpirationInDays`** (the stack parameter)
days after it stopped counting, at its end date or when it was withdrawn,
whichever came first, and is then removed by the table's time to live. It is not
part of any meeting, so deleting a meeting does not delete it.

### In the meeting

A meeting a **Virtual Participant** joins counts consents given in advance,
when **Allow consent given in advance** is on and the meeting runs in Notify or
Opt-in:

1. **The notice is always posted**, as in any meeting (see
   [How the Virtual Participant asks for replies](#how-the-virtual-participant-asks-for-replies)).
2. **The attendees are matched to the participant list.** Each time the
   Virtual Participant lists who is present (`setMeetingConsentParticipants`),
   the meeting consent resolver takes each attendee with no reply on the record
   yet and compares their display name with the names each listed person goes
   by, ignoring case and spacing, as replies are matched: the name their list
   entry gives them, and, when an LMA account holds the listed address, that
   account's display name and short names (see
   [The match is by display name](#the-match-is-by-display-name)). An attendee
   matches only when exactly one listed person goes by that name, only one
   attendee shows it, and no other attendee present or already on the
   meeting's consent record shows another name of the same person; a consent
   already counted for one attendee is not counted for another.
3. **A matched attendee with a consent that covers the meeting is recorded as
   consented** (a `meeting` consent for this meeting, an `organizer` consent
   for its owner and, when it names one, its label, or a `deployment`
   consent), source `pre_meeting`, with the basis of the match
   (`MatchBasis: display_name`), which of the person's names matched
   (`MatchedNameSource`: `list`, `display_name`, `short_name` or
   `phone_number`, with `MatchedPhoneNumber`, the number masked but for its
   last three digits, for a phone number), the consent's scope, when it was given and until when, and the hash and version
   of its text (`PreMeeting` on the event). The person's address is not copied
   to the meeting's record. In
   Opt-in under the each-participant rule, capture starts once everyone present
   is covered, by a consent given in advance or a reply in the meeting, and the
   notice has been recorded as posted: a meeting whose attendees are all covered
   in advance still waits for its notice.
4. **The Virtual Participant says who is covered.** Once the notice is in the
   chat (in opt-in, once it is also recorded as posted, so that the notice is
   the first posting on the record) it posts *"Consent given in advance is on record for Bo Chen and Cy
   Diaz. Anyone can still object: "LMA, I object"."*, by display name only, and
   records that line with the notices. A notice posted again for newcomers ends
   with the same line for everyone covered then.
5. **Everyone else is asked as usual.** An attendee who does not match, or whose
   listed address has no consent covering the meeting, goes through the
   in-meeting flow: the notice, the reply line and the each-participant rule.

**An objection wins.** A consent given in advance counts for an attendee only
while they have no other reply on the record. Anything they say or type in the
meeting decides instead, whenever it was recorded, so an objection always stops
capture, as it does without consent given in advance; a consent in the meeting
after an objection resumes it, as usual.

**Withdrawing during a meeting.** When a person withdraws a consent on My
consents, each meeting that counted it and has not ended records an objection
from that attendee (source `pre_meeting`, *Withdrew the consent given in
advance*). The Virtual Participant reads it within about 10 seconds, stops
capture, and posts *"Bo Chen withdrew the consent they gave in advance. Live
Meeting Assistant has stopped recording and transcribing."* With **Virtual
Participant leaves after an objection** on, the message ends *"It will now leave
the meeting."* and the VP then leaves, as after any other objection (see
[Objections](#objections)). A meeting that has ended is not changed. Deleting
an account withdraws its consents for later meetings only.

**When it is looked up.** An attendee is looked up when the Virtual Participant
lists them as present, which it does whenever the list changes. A consent given
while the person is already in the meeting is counted the next time the list
changes; until then they can reply in the meeting.

**Meeting scope and the consent link.** A consent for one meeting given from a
Virtual Participant's link (`?vp=<id>`) counts for the meeting that Virtual
Participant creates: it sends its own id with the participants it lists, which
is used only when the Virtual Participant's record names this meeting.

**A consent that replaced another.** Giving a new consent for the same thing
replaces the earlier one; the new one takes over the meetings that counted the
earlier one, so withdrawing it reaches them too. A withdrawal is passed to the
50 meetings that most recently counted the consent.

**Streaming clients do not count them.** Stream Audio/Video, the browser
extension and the Desktop Capture App have no participant roster to match, so
their meetings are decided by the LMA user's attestation or notice as before;
consents given in advance are not looked up for them.

### The match is by display name

A meeting platform shows each attendee by a display name, so that is what LMA
matches against the participant list. Each listed person goes by up to three
kinds of name:

| Name | Where it comes from | When it counts | `MatchedNameSource` |
|---|---|---|---|
| The list entry's name | The `Name` of a `Name <email>` entry on the meeting's participant list, typed by the organizer or added with the list editor's account search | Always, in that meeting | `list` |
| The account's display name | **Your names in meetings** on My consents, or an Admin in User Management. When the account has none, the user pool's standard `name` attribute, when set | Once an Admin has set or confirmed it | `display_name` |
| The account's short names | Up to five other names the person shows in meetings ("Bob" for "Robert Chen"), set in the same places | Once an Admin has set or confirmed it | `short_name` |
| The account's phone numbers | Up to three numbers the person joins meetings from by phone, set in the same places; an attendee matches when the platform shows them by a phone label that fits one (see [Attendees who join by phone](#attendees-who-join-by-phone)) | Once an Admin has set or confirmed it | `phone_number` |

The account's confirmed names apply in every meeting whose participant list has
the account's address, so a list entry with no name, `ana@example.com` alone,
can still match. A name typed on a meeting's list counts for that meeting in
addition to the account's names, and the record says it was the list's name
when the attendee showed that one.

The same safety rule applies across all the names that count: an attendee is
matched to a listed person only when exactly one person on the list goes by the
name the attendee shows (in any of the four ways), only one attendee shows it,
and no other attendee present, or already on the meeting's consent record from
an earlier listing, shows another of that person's names. When two people on
the list go by "Sam", nobody showing "Sam" is matched, and both are asked in
the meeting as usual.

**The names belong to the account.** They are kept with the account's
consents given in advance, under its email address, with the account's Cognito
sub, and they count only while the account that set them still holds that
address. Deleting the account in User Management deletes its names. Each name
is trimmed; control characters, `<` and `>` are refused; a display name is at
most 100 characters, each short name at most 50; a name repeated, ignoring case
and spacing, is kept once. The user pool's `name` attribute is read under the
same rules, and one that breaks them is neither shown nor used. The web app's
app clients do not let a signed-in user change their own `name` attribute:
it is set by an Admin, in the user pool.

**Who sets them, and who confirms them.** Each person sets their own on My
consents, whatever their role; the names they add help others find them in the
participant list's account search at once, and wait for an Admin to confirm
them before they count in a match. An Admin sets names for any user in User
Management, when creating the user or later with **Edit names**, and names an
Admin saves are confirmed at once, as is the account's user pool `name` when no
display name is saved. **Confirm names** (one user selected, shown when some of
their names are not confirmed) confirms the user's names as the list shows
them, and asks to refresh the list if the user changed them since
(`setUserAccountNames` with `confirmOnly`); the **Names in meetings** column
lists the names not confirmed yet, and My consents shows the person which of
theirs are waiting, or, once none is, that their names are **Confirmed by an
administrator**. A person changing their names keeps the confirmation of
each name they kept unchanged; a name they add or change, or drop and add back,
waits again. A Participant account created from a meeting's list (**Create
accounts for participants without one**) goes by the name its list entry gives
it, which is confirmed when an Admin creates the account and otherwise counts
as the list entry's name in that meeting.

**It is the weak link that remains.** Someone showing a listed person's name in
the meeting would be counted under that person's consent. The record says so
(`MatchBasis: display_name`, with the `MatchedNameSource`), the notice is still
posted with the names it counted, evidence screenshots are kept as usual, and
anyone, including the person whose name is shown, can object at any time. A
short name that many people use ("Sam") makes a match less likely, not more:
the safety rule refuses a name two listed people go by.

**Names count once someone other than the account holder vouched for them.** A
name counts for matching when the meeting's organizer typed it on that
meeting's list, or when an Admin set or confirmed it for the account; a name
the account holder set alone helps others find them and does not count until an
Admin confirms it, and the user pool's `name` attribute counts only while it is
the value an Admin confirmed. Every name that counts is then one set by someone
responsible for the meeting's list or for the deployment. A name that collides
with another listed person's counted name matches nobody.

On a stack deployed from `develop` before confirmations, names kept then are
not confirmed: until an Admin confirms them, one user at a time (**Confirm
names**, or **Edit names** and **Save**), an attendee is matched only by the
names the meeting's list gives, and the others are asked in the meeting as
usual.

**When the names cannot be read.** If the user pool or the names cannot be
read while the Virtual Participant lists who is present, that listing counts
no consent given in advance at all (matching on the list's names alone could
match a name another listed person's account also goes by); the attendees are
asked in the meeting as usual, and the next listing tries again. The meeting
consent resolver keeps the user pool's answer for an address for up to five
minutes, so an account deleted or disabled in that time can still count by its
names until then; its consents stop counting when it is deleted.

### Attendees who join by phone

Someone who dials in to a meeting by phone is shown by the platform with a
label made from their number rather than a name. Zoom, for one, shows a caller
from +1 202 555 0123 as `1202****123`, with a `(Guest)` suffix in its own
window: the country and area code and the last three digits, the rest masked.
A spoken reply such as *"LMA, I consent"* is attributed to that label, as to
any other display name, and the label is all the meeting's record holds about
who replied.

So that a consent given in advance still counts for them, a person adds the
numbers they call from under **Phone numbers** in **Your names in meetings** on
My consents, and an Admin can set them with **Edit names** in User Management.
Up to three numbers are kept, each written with its country code and starting
with `+` (or `00`); spaces, `-`, `.`, `(` and `)` may separate the digits.
They are kept as their digits with the country code (E.164 without the `+`,
for example `12025550123`), 7 to 15 digits, and a number written twice is kept
once. A number written without a country code is refused, since it could never
match the label the platform shows. They follow the rule the names follow: a
number the person adds waits for an Admin to confirm it (**Confirm names**, or
**Edit names** and **Save**), one an Admin saves is confirmed, and a number the
person keeps unchanged stays confirmed. Only a confirmed number counts.

**When a label matches a number.** An attendee's display name is read as a
phone label when, once spaces, `+`, `-`, `(` and `)` and a trailing role in
parentheses such as `(Guest)` are removed, it holds only digits and the mask
character `*`, with at least six digits showing. It matches a number when the
two have the same length and every digit the label shows is the number's digit
at that position; a label with nothing masked is the whole number and matches
it the same way. `1202****123` matches `12025550123`; `1202*****123` (one
character longer) and `1202****124` do not. A label that shows fewer than six
digits matches nobody. Only `*` is recognised as a mask: a platform that masks
with other characters is not matched by number until LMA recognises them.

**The same safety rule applies.** A phone label is one more name a listed
person goes by: it matches only when it fits the confirmed number of exactly
one listed person (and no other listed person goes by it as a name), only one
attendee shows it, and no other attendee present or on the record shows
another of that person's names. When two people on the list have numbers that
the label's visible digits both fit, nobody is matched, and both are asked in
the meeting as usual. A number counts only for the account that keeps it, in
meetings whose participant list has that account's address.

**What is recorded.** The consent event names the attendee by the label the
platform showed (`1202****123 (Guest)`), with `MatchedNameSource:
phone_number` and `MatchedPhoneNumber`, which of the person's numbers matched,
masked but for its last three digits (`********123`). The full number is never
copied to the meeting's consent record, its export or the meeting page, and
the functions that keep and match the numbers do not log them. The numbers are
kept with the person's names, under their address, and are deleted with the
account and by an erasure of the person's consent records.

## Administering consents given in advance

Admins see everyone's consents given in advance on the **My consents** page:
a switch in the page header, shown to Admins only, chooses **My consents** (the
Admin's own, as every role sees them) or **All consents (admin)**. The choice
is kept in the address (`/#/consents?view=all`), so it survives a reload and
can be linked; anyone else opening that address sees their own consents, and
the server refuses the operations below to every role but Admin.

**Listing and filtering.** The **All consents** view lists every consent, newest
first, a page at a time (`listAllAdvanceConsents`): the person's address and
the display name their account goes by in meetings, what it covers, its state
(**In force**, **Expired** or **Withdrawn**, with who withdrew it), when it was
given and until when it counts, and its text version and hash. **View
details** shows the exact text agreed to, the meetings that counted it and
when, and the earlier consents it replaced. The filters apply on the server:
**Person** (the start of the address), **Scope** (one meeting, an organizer's
meetings or every meeting), **State**, and **Counts until before** a date.
**Export CSV** downloads the filtered set, at most 5,000 consents; narrow the
filters for more. Each answer from the server reads a bounded stretch of the
list, so with a narrow filter the view reads on until it has matches; a page
that still says *No matches among the consents read so far* has more to
search with the next page.

When a page cannot be read completely (some consents, or the names their
accounts go by, could not be read at that moment), the view shows the
server's message with **Try again**, which reads it again; the export and the
next page are retried the same way.

**Withdrawing on a person's behalf.** **Withdraw** (one consent in force
selected) has the same effect as the person's own withdrawal: from then on it
does not count, and each meeting in progress that counted it records an
objection from that attendee, which the Virtual Participant reads within about
10 seconds and stops capture. It is recorded with `WithdrawnReason`
`withdrawn_by_admin`, the Admin's username (`WithdrawnBy`) and an optional note
of at most 500 characters (`WithdrawnNote`). The person's My consents shows it
as *Withdrawn by an administrator*, with the note, and not which Admin.

**Deleting consent records permanently.** For an erasure request, **Delete
permanently** removes the selected consent record, and **Delete all for this
person** every consent record kept under that address
(`deleteAdvanceConsentRecords`). It is a separate action with a confirmation
dialog that names what is deleted and has to be acknowledged. A consent still in
force is withdrawn first, so the meetings in progress that counted it stop
capture as above; then the consent items are removed, and cannot be restored.
An audit entry is written in the meetings table (`PK = cnsaudit#<YYYY-MM>`)
before anything is removed, with who deleted them, when and why, how many there
were and how many were withdrawn first, whether every record for the person was
asked for (`Extent` `person`) or only some (`selected`), and, for the person, a
salted hash of their address (`EmailHash`, PBKDF2-HMAC-SHA256 with the random
`EmailHashSalt` of that entry and the iteration count in `EmailHashMethod`), so
an auditor can check whether a given address was erased without the entry
holding the address. It holds nothing of the consents: not the address, the
consent ids, the text, the scope or the dates. Its `Status` is `pending` until
every item is removed, then `complete`, so an erasure that stops part way is
still on record. The entry expires with the meeting records' retention
(`MeetingRecordExpirationInDays` after the erasure, by the table's time to
live).

**Delete all for this person** (and deleting a user with the records ticked)
also removes the names the person's account goes by in meetings, with their
search entries (only those kept for the deleted account, for a deletion), and
their requests to be added to meetings' participant lists; the audit entry
records `NamesRemoved` and `RequestsRemoved`. The meeting notification that
showed the owner a request (`participant_list_request`, with the person's name
and address) is meeting data: it stays with the meeting and is deleted with it. For an address with more than
1,000 records they go with the deletion that removes the last of them (the last
**Delete the next ones**). If the names or requests cannot all be removed once
the consents are gone, the view says so and the failure is logged (the audit
entry records `NamesAndRequestsIncomplete`); the view offers no second attempt,
since the person is no longer listed. A request to be added expires 30 days
after it was made. The names stay in the meetings table under the address
(`pmc#<address>`, `SK = account-names`, with their `acn#` search entries)
until the account is deleted in User Management or an operator removes those
items. **Delete all for this person** also removes a request kept on a Virtual
Participant's row while the request is within its 30 days (its pointer under
the address expires then); a copy on the row from an older request, and one
left by a user deletion, goes with the row when the row expires. On a stack deployed
from `develop` before this, a request made then has no pointer under the
address and expires after its 30 days, and an audit entry written then keeps
the fields it was written with (the address and consent ids, with no expiry);
delete those entries by hand if they must not be kept. Deleting a user in User
Management with **Also permanently delete their consent records** ticked does
the same for the consents that account gave, after the account is deleted, with
the audit entry's reason `account_deleted`. When the account's sub and address
cannot be read, nothing is deleted and the deletion can be tried again. When
its consents cannot be withdrawn or erased after the account is deleted, the
deletion reports that the account was deleted but its consent records could not
be processed, to be withdrawn or erased on the **All consents** view.

One deletion removes at most 1,000 consent records. **Delete all for this
person** for an address with more removes the newest 1,000; its audit entry's
`Status` is `partial` (with `MoreRemain` set and the `Count` it removed), and
the view says that more records remain and offers **Delete the next ones**,
which deletes the next 1,000 with an audit entry of its own. Repeat until the
result no longer says so. Deleting a user with the records ticked counts only
the consents that account gave, and runs up to five such deletions, starting
none after about 6 seconds; if records still remain, those in force are withdrawn, and
it reports how many were deleted and that the rest are to be deleted on the
**All consents** view.

**Each meeting's own record is not changed.** A meeting that counted a consent
keeps its consent events (its `Consent` record, with the consent's scope,
dates, text hash and the attendee's display name, never the address) and its
evidence; they stay with the meeting and are deleted with it, or when its
retention (`MeetingRecordExpirationInDays`) ends. Delete the meeting itself for
those.

## What is stored

The consent record is the `Consent` attribute of the meeting's row in the
event-sourcing table, so it is kept, shared and deleted with the meeting. It
holds:

| Field | Meaning |
|---|---|
| `Mode`, `Rule` | The meeting's mode, and for opt-in its rule |
| `Status`, `CaptureAllowed` | As above, worked out on every write |
| `NoticeText` | The notice or request for this meeting, placeholders filled |
| `NoticePostedAt`, `Notices` | When the notice was first posted; each posting, with its channel (`chat`, `voice`, `banner` or `invite`), text, time and who recorded it. The first posting and the latest 9 are kept |
| `Participants`, `ParticipantsSeen` | Who is present now, as last listed, and everyone ever listed (the first 500) |
| `Events` | Every reply and attestation in the order recorded: the participant's display name, `consent` or `objection`, where it was read (`chat`, `voice`, `ui` for an entry a signed-in user made, `attestation`, or `pre_meeting` for a consent given in advance and the objection recorded when it is withdrawn, with the consent's scope, times, text hash and version, the match's basis and which of the person's names matched in `PreMeeting`), the words when sent, when it happened, when it was recorded and by whom, and, for a reply linked to the transcript speaker who gave it, that speaker: the transcript line a reply said aloud was read from, or, for a chat reply on a join whose platform gives participant ids, the sender's platform participant id and the speaker last written with it (`SpeakerLink`; see [Which speaker gave a reply](#which-speaker-gave-a-reply)), and, for a reply said aloud, what heard it (`Signals`: `listening`, `captions` or both; see [Replies read from the meeting's captions](#replies-read-from-the-meetings-captions)) |
| `Attestation` | Who attested, how (`verbal`, `chat` or `invite_terms`), what they said, and when |
| `Evidence` | The images kept: each one's id, kind (`screenshot` or `invitation`), where it is stored, when it was taken, a note, the vision model's check of it (`Verification`) when one ran, when the image was deleted after its check (`ImageDeletedAt`) when screenshots are not kept, and, on the chat screenshot of a typed reply, the message as read (`ChatMessage`; see [Evidence for each typed reply](#evidence-for-each-typed-reply)) |
| `StatusHistory` | Each change of status or of `CaptureAllowed`, with the time and reason; the latest 100 are kept |
| `StartedAt`, `StartedBy`, `UpdatedAt`, `Version` | When and by whom consent was started; when it last changed; a count that increases with every write |

A participant list of more than 250 distinct names is refused, so a meeting
larger than that cannot be granted under the **Each participant consents**
rule; use **The meeting owner attests** for it. A meeting keeps at most 30
evidence images. Events are compacted towards 300: past that, older events are
dropped, but never a participant's latest reply or the latest attestation, so
the status does not change by being compacted, and a meeting in which more than
300 names have replied keeps one event for each of them.

The record shares one database item, of at most 400 KB, with the rest of the
meeting row, so it is also held to 150 KB as a whole. A write that would take it
past that first sheds what the status does not depend on, in this order: replies
that are no longer anybody's latest, the words of replies, the older status
history, the notices between the first and the latest, the names no longer
present, what the evidence check read in each image, and finally each reply's
other details and each image's note and check summary. A write that still would not fit is
refused with a message saying so.

Evidence images are private objects in the recordings bucket, under
`lma-consent-evidence/<meeting>/`, where `<meeting>` is the CallId with every
character other than letters, digits, `_` and `.` replaced by `_` and any
leading and trailing `_` removed (the same rule as the key frames' folder).
Two CallIds that differ only in such characters, `a b` and `a_b` for example,
share a folder, as they do for key frames.
Only a backend role can add one, and only from that folder. `getMeetingConsent`
signs an hour-long link to each image for whoever may read the meeting.

The images are kept exactly as long as the consent record they support, which
is part of the meeting record and so is kept for **Retention › Days to keep
meeting records**, at most `MeetingRecordExpirationInDays`. Deleting a meeting
deletes every version of every image in its evidence folder, then the record.
When the meeting record expires instead, DynamoDB's time to live removes it and
the meetings table's stream passes the removal to the meeting controls
function, which deletes every version and delete marker in the meeting's
evidence folder shortly after the record is removed. DynamoDB
removes an expired record within a few days of its expiry time, and the images
go when it does. A shorter period set on the Configuration page applies to the
records written after it, and their images follow them. The images do not
depend on `TranscriptionExpirationInDays` or on the transcript's deletion after
the summary.

A lifecycle rule on `lma-consent-evidence/` (`ConsentEvidenceRetention`) is a
backstop for an image whose removal could not be processed: the meeting
controls function retries a failed deletion, and a stream record that still
fails is described on the meeting sharing failures queue. The rule expires
images after `MeetingRecordExpirationInDays` rounded up to whole days plus 14
days (104 days with the default of 90), which is longer than any meeting record
written with that parameter is kept. The stack computes the value when it is
deployed or updated, since a lifecycle rule takes whole days and the parameter
may be a part of one. Lowering `MeetingRecordExpirationInDays` on a stack update
shortens the rule for existing images too, while meeting records written before
the update keep the expiry they were written with; to keep their images as long
as those records, lower the parameter only once the older records have expired,
or copy the images elsewhere first.

## Which speaker gave a reply

A reply is recorded under the display name the meeting platform showed, which
says who replied in the meeting but not which voice of the transcript it was.
Where the Virtual Participant can tie the reply to a transcript speaker by
something other than a name, LMA records that speaker with the reply when it is
recorded, so the [meeting export](meeting-export.md#participants) and the MCP
[`get_meeting_consent`](mcp-tools-reference.md#get_meeting_consent) tool can
give each transcript speaker their own consent. A reply is never linked to a
speaker afterwards, and never by comparing names. There are two ways a reply is
linked, each named by its basis (`SpeakerLink.Basis`).

**A reply said aloud (`same_segment`).** A reply said aloud to a Virtual
Participant while the meeting is being transcribed, on every platform and with
either transcription engine. Its words are a final line of the transcript the
Virtual Participant writes itself, so the reply is recorded with that line's
segment id, channel and speaker as stored (`SpeakerLink`, with when it was
linked and by whom). The reply is attributed to that line's speaker (see
[Spoken replies](#spoken-replies)), so a reply heard while capture
runs is linked whenever it was written as one speaker's lines. The link is
still made only when the line's speaker, without the speech engine's voice
label, is the participant the reply is recorded under; the meeting consent
resolver checks the same before storing the link. On Amazon Transcribe one
result can be written as several lines with different speakers; such a result
is linked to none of them.

**A reply typed in the chat (`platform_identity`).** On two joins the meeting
platform gives each participant one stable id, both with the active speaker and
with a chat message's sender:

| Join | The id, for the active speaker and for a chat sender |
|---|---|
| Teams through Azure Communication Services | The participant's communication identifier, as Azure Communication Services flattens it |
| Zoom Meeting SDK | The SDK's `userId` for the meeting, from its active-speaker event (documented by the SDK) and its chat message (`senderId` or `sender.userId`; the SDK does not document the chat message's fields, and they have not yet been confirmed in a live meeting) |

On those joins the Virtual Participant writes the id on each row of speech it
names after that participant (`PlatformParticipantId` on the transcript
segment), only where the platform's active-speaker report that names the row
also gives the id. When a chat reply's sender has the same id, the reply is
recorded with the id and the channel and speaker as stored that the id was most
recently written with (`SpeakerLink`, with the basis `platform_identity`). The
display names are not compared: a chat name can differ from the name shown
speaking, and two people can share one. A reply is not linked when no row of
speech has carried the sender's id yet, or when the speaker it was last written
with has also been written with another participant's id (one voice label over
two people). If a join's chat message turns out to carry no sender id, or one
that differs from the speaker's, its chat replies are recorded unlinked, as on
every other join. The Virtual Participant's log says, for each chat reply,
whether a sender id was present and whether the reply was linked (never the
id).

**What is not linked**, and why:

| Reply | Why it has no link |
|---|---|
| Typed in the chat on any other join (Zoom, Teams and Google Meet in the browser, Chime, Webex) | The platform's page gives no participant id that is the same for a chat sender and for the speaker, and names are never compared. Google Meet gives one on the speaker's tile but none on a chat message |
| Typed in the chat before the sender has spoken while the meeting is captured | No row of speech carries the sender's id yet. In an opt-in meeting nothing is captured until consent is given, so a chat reply made while consent is awaited is usually not linked; a later one is |
| Said aloud while consent is awaited | It is heard on the Virtual Participant's separate listening session, which writes nothing to the transcript |
| An objection with no speaker named (*Unidentified participant*) | There is no speaker to link it to |
| Entered on the meeting page (`ui`), or an attestation | Neither is a line of the transcript; an attestation is about the whole meeting |
| From Stream Audio/Video or the Desktop Capture App | Their objection is the LMA user's report, not speech, and their opt-in is the owner's attestation |

**When a link counts.** The export and `get_meeting_consent` give a linked
reply's speaker only while the transcript confirms the link. A `same_segment`
link is confirmed while the transcript still holds the linked line, final, on
the same channel, under exactly the same speaker as stored, and nobody has
named that one line as another person's on the meeting page. A
`platform_identity` link is confirmed while the transcript holds final lines on
the linked channel, under exactly the linked speaker as stored, that carry the
sender's id; none of that speaker's lines carries another participant's id; and
nobody has named one of those lines as another person's on the meeting page.
Renaming the voice on the meeting page does not change either link, because a
line's stored speaker never changes; the participant keeps their consent under
the new name. A voice merged with the linked one is not given its consent. If
the same participant (by the name the record holds) later replies otherwise
without a link to that speaker, for example by objecting in the chat after
consenting aloud, the speaker's consent is reported as unknown, since the later
reply is the one the record counts. In a meeting continued in more sessions, a
`same_segment` link names its line by the session's own segment id (`s2-…`),
and the record carries over with every link in it.

**Retention.** A link is part of the reply's event, so it is kept and deleted
with the consent record: deleted with the meeting, and kept when the transcript
is deleted after the summary, as the rest of the record is. A `same_segment`
link holds the line's segment id and stored speaker, not its words. The
platform participant id is a personal identifier: it is stored on the
transcript segments and on the chat reply's link only. It is not written to
the logs at the default log level and is not sent to a Transcript Lambda hook;
debug-level logging of whole incoming records, which a deployment turns on
only for troubleshooting, includes it with the rest of the segment. It is never
in the export or the `get_meeting_consent` answer, which give LMA's own
`speakerId` instead. It follows the transcript: the segments are kept for
**Days to keep transcript segments**, and deleting the transcript after the
summary also removes the id from every reply's link, while the link keeps its
basis and when it was made. Once the transcript is gone a link is still
reported, but it no longer names a speaker. A link never changes the meeting's
status: when the record has to be shrunk to fit, links are among the last
things given up, oldest first.

## Checking evidence with a vision model

An evidence screenshot — typically the meeting chat after the request was
posted — can be checked by an Amazon Bedrock vision model with
`verifyMeetingConsentEvidence`. See [What verified means](#what-verified-means)
for exactly what a `confirmed` result rests on.

The image is first decoded by the check itself, before any model call. An
image that does not decode as a JPEG, PNG, GIF or WebP image, that is smaller
than 40 pixels on either side, that has more than 40 million pixels, or that
is blank (fewer than 40 pixels stand out from its background shade, so no
text is on it) is not sent to the model: its
result is `not_visible`, with a sentence saying which of these it is, and its
`Details` name no model and no tokens.

Every other image is sent to the model twice. The first call asks only for the
text written in the image, line by line, and is sent nothing about the
meeting: not the notice, the names or the phrases. This is the image's
**transcript**, and since nothing in it can come from the prompt, it is what
the notice and the replies are looked for in. The second call is shown the
image with the notice that was posted, the meeting's mode, the consent and objection phrases, the
participants listed as present and, among them, those whose latest reply is a
consent said aloud or entered in LMA (source `voice` or `ui`), which the chat
cannot show, and asked to report what the picture shows:

- whether the notice is visible;
- every visible reply to it, with the sender's name as shown, the reply's text,
  and whether it reads as consent, an objection, or neither;
- whether anybody objected;
- how sure it is, from 0 to 1, and a one-sentence summary.

The model is also sent the notices as LMA posted them in the chat, and told
that the screenshot is taken in LMA's own meeting window, where LMA's messages
appear as the window's own (on one side with no sender name, or under "You") or
under LMA's participant name, which starts with "LMA". It is also given the
names the Virtual Participant that took the image goes by in that meeting
(`OwnNames` on the evidence entry, from the VP's display name), which need not
start with "LMA". Only a participant's message is a reply: LMA's notice and
its other messages, and the reply phrases the notice quotes (*reply "I
object"*), are never read as consent or an objection. LMA also leaves out of
the answer, before drawing the verdict, any reply the model marks as LMA's, any
reply under a sender name of that kind or under one of the VP's own names
(with or without a platform suffix such as "(Guest)"), and any reply of six
words or more that appears word for word in a notice LMA posted; and when the
only objection the model listed was such a message and every other reply it
listed is a consent, its report that somebody objected is not kept. A short
reply such as *"I object"* from a participant is never left out for its words
alone, although the notice contains them.

From that answer LMA draws a **verdict** by comparing what the image shows with
the replies on the record **when the image was taken**: the record's events
recorded up to a few seconds after the image's capture time, so an image
checked later is not judged against replies given since. The verdict is drawn
the same way whichever model answered, and comes with one sentence saying why
(`Explanation`):

| Verdict | Shown as | When |
|---|---|---|
| `contradicts` | Contradicts the record | The image shows something the record does not hold: a participant's latest visible reply is an objection the record holds no objection from them for; or a consent from somebody whose reply on the record is an objection and who never consented on it; or the model reported an objection it did not attribute to anybody while nobody's reply on the record is one. Reported whatever the model's confidence. |
| `not_visible` | Not visible in the screenshot | What would confirm the record is not in the image: the image was not sent to the model (see above); the answer could not be read or was incomplete; the model's confidence is below 0.5; a participant whose latest reply on the record was typed in the chat has no visible latest reply saying the same, with its words in the transcript (they are listed as `MissingParticipants`); or no typed reply is expected and the notice is not in the transcript. |
| `confirmed` | Confirmed | Otherwise: every latest reply on the record that was typed in the chat is visible as its sender's latest visible reply, with its words in the transcript and saying the same by the deployment's phrases, or, with none expected, the notice is in the transcript and the model says it is visible; and nothing visible disagrees with the record. See [What verified means](#what-verified-means). |

When the image was taken for one event (the `EventId` on its evidence entry),
only the latest typed reply of that event's participant decides between
`confirmed` and `not_visible`: it is the reply the VP scrolled into view, and
in a busy chat the earlier replies may have scrolled out of view. Other typed replies out of view are still listed in
`MissingParticipants`, and the sentence says they are out of view and that the
image was not taken for them, without changing the verdict. An image that names
no event, such as one taken for the notice or an attestation, is judged
against every latest typed reply on the record.

Only replies typed in the chat are looked for in a chat image. A reply said
aloud, entered in LMA or given in advance is never looked for and never makes
a participant "missing": its event is its evidence (for a spoken reply, with
its link to the transcript line it was read from). Participants whose latest
reply is a consent given that way are listed on the result as
`ConsentedOutsideChat`, so that a reader sees why they are not looked for. So
a chat image of a meeting where Ana consented in the chat and Bo said *"LMA, I
consent"* is `confirmed` when it shows Ana's reply. A participant with no
reply yet is not looked for either: there is nothing of theirs on the record
to confirm. A consent visible in the image that the record does not hold does
not contradict it, because the record is the stricter of the two: a consent it
missed grants nothing.

A sender's name as the model read it is matched to the record's names: the
same name, or else the one participant whose name is the same without a
platform suffix such as "(Guest)", or that the name read begins or is begun by
("Bo" for "Bo Chen"). When more than one participant fits, the name read is
kept as it is.

Each sender's **latest** visible reply is the one compared, because the record
counts a participant's latest reply. So an image that shows *"LMA, I object"*
and then *"LMA, I consent"* from Ana, whose replies on the record are that
objection and then that consent, is `confirmed`, and its sentence says that an
earlier objection from Ana is in view too and that the verdict follows the
latest reply, as the record does; `LatestReplyApplied` is then true. A visible
objection that the record also holds, but that is no longer the participant's
latest reply (they consented aloud afterwards), does not contradict it either.

### What verified means

A check is `confirmed` (shown as **Confirmed**) only on positive evidence read
from the image itself, never on the model's say-so alone:

- **The notice.** When no typed reply is expected in the image, the image's
  transcript (the first model call, which is not told the notice) must hold
  the notice as posted: at least 8 of its words (all of them for a shorter
  notice), in order, in runs of 3 or more, so that a notice cut off at the edge
  of the screen still counts and other text sharing a few of its words does
  not. The notice is matched against the notice text on the record and the
  notices as LMA posted them. The second call must also say the notice is
  visible. `NoticeMatches` is true when the transcript holds the notice;
  `NoticeVisible` when, besides, the model says it is visible.
- **A typed reply.** The reply the record holds must be listed under its
  sender's name, its words must be in the transcript (at least 80% of them, in
  runs of 2 or more) and so must every word of the sender's name, and those
  words, read with the same consent and objection phrases the record's
  replies are read with (and the replies the Virtual Participant always
  reads: *"LMA consent"*, *"LMA object"* and *"LMA no consent"*), must say
  what the record holds.
  A reply the model labels as consent whose words contain no consent phrase
  does not confirm a consent. Replies are looked for in the transcript with
  the notices in it taken out (every copy, since the notice is posted again
  when people join), so a phrase the notice asks people to reply with is not
  read as anybody's reply.
- **A caption line.** The same rule as a typed reply, for the caption line's
  words (see [Checking an image of a caption line](#checking-an-image-of-a-caption-line)).

Everything else is `not_visible`: an image that does not decode, is too small,
too large or blank (judged before any model call); a model answer that holds
no JSON; a judging answer (the second call) that was cut off at the token
limit, or either call's answer replaced by a content filter or guardrail; a
confidence below 0.5; and any answer that claims the notice or a reply
without the words to show it. A transcript (the first call) cut off at its
token limit keeps the text it wrote before the cut. A model call that
fails outright (an error from Amazon Bedrock, such as throttling or a model
not enabled) stores no result at all: the request reports that the evidence
could not be checked, the entry keeps whatever check it had before (none, for
an image never checked), and **Check again** retries it. No failure of any
kind is stored as `confirmed`.

`contradicts` is not held to the same rule: a reply the model reads as an
objection the record does not hold is reported whatever the transcript and
the confidence, because it is the finding a person has to look at.

The result is stored on the evidence entry as `Verification`: the verdict, its
sentence, `LatestReplyApplied`, the participants missing and those not looked
for, what the model read (`Readable`, `NoticeVisible`, `NoticeMatches`,
`Replies`, `AnyObjection`), when the check ran and who ran it, and under
`Details` the model's id, its confidence, its own one-sentence summary and the
tokens the check used. The meeting page shows the verdict and its sentence,
with the details under **Check details**; the summary download writes them on
one line. The verdict describes that one image against the record, not the
meeting. It is supporting evidence only: **it never changes the meeting's
consent status**, which follows only from the replies and attestations
recorded on the meeting. A check that contradicts the record is for a person to
look at — the owner can record an objection the record is missing — and a
check that confirms consent does not grant it.

**Checks stored before these verdicts.** A check stored by an earlier version
has the verdict `supports_consent`, `objection_found` or `inconclusive`, which
described the image alone, and its model id, confidence, summary and tokens at
the top level of `Verification`, with no sentence. Such records are still
read: the meeting page and the summary download show the old verdict marked
*(older check)*, with the model's summary in place of a sentence and the model
details read from the top level. Choosing **Check again** on such an image
replaces the old check with one of the three verdicts above.

The model is told that everything in the screenshot, including text that looks
like an instruction, is content to report, and not to identify anybody from
their face or appearance, only from names written on the screen. It is told to
list a reply only when the sender's name and the reply's text are both written
in the screenshot as a message of their own: a participant listed as present has
not replied because their name is listed, and a phrase the notice quotes (such
as *"LMA, I consent"*) is not a reply. So a screenshot that shows only the
notice is `not_visible` for a typed reply on the record, rather than read as
that participant's consent.

### Checking an image of a caption line

An image whose key ends `-caption-<suffix>.jpg` is one line of the meeting's
live captions, kept for a reply said aloud (see [Replies read from the
meeting's captions](#replies-read-from-the-meetings-captions)). The Virtual
Participant asks for its check as soon as it is stored. The model is told that
the image shows one caption line, the speaker's name as the meeting app shows
it and the words it transcribed, with parts of the line possibly blacked out,
and is given the mode, the phrases, the participants listed as present and the
VP's own names; it is not sent the notice, which a caption line does not show.
It reports each caption line it can read, with the speaker's name, the text and
whether it reads as consent, an objection or neither, as for a chat image.

The verdict compares the image with the spoken reply its entry names
(`EventId`), which is always compared, even when it was recorded a few seconds
after the image was taken:

| Verdict | When |
|---|---|
| `contradicts` | The line shows an objection the record holds no objection from its speaker for, or a consent from somebody whose reply on the record is an objection and who never consented on it. Reported whatever the model's confidence. |
| `not_visible` | The image was not sent to the model; the answer could not be read or was incomplete; the model's confidence is below 0.5; the image names no reply on the record; or no readable line from the reply's participant says what the reply says, with its words in the transcript (they are listed as `MissingParticipants`). |
| `confirmed` | A readable line from the reply's participant, matched to the record's names as chat senders are, says what the record holds for that reply: its words are in the image's transcript and, read with the deployment's phrases, say the same. |

The result is stored and shown as for a chat image. The caption check has not
been measured across models; `integ-tests/test_consent_evidence_verdicts.py`
checks one synthetic caption line against the deployment's own model.

**Model and cost.** The model is **Evidence check model** in the Meeting Consent
settings; the shipped default is Amazon Nova Lite (`amazon.nova-lite-v1:0`), the
same in-region model the key frame text reader uses by default, so a deployment
that reads key frames needs no further model access. Each check is two model
calls on the image (the transcript, then the reading of the replies), each
recorded against the meeting as **Consent evidence check** in its
[cost estimate](meeting-cost-estimate.md); `InputTokens` and `OutputTokens` in
`Details` are the two calls' totals. An image rejected before the model is
called costs nothing; a check whose second call fails stores no result but has
already recorded its first.

Measured on four synthetic screenshots of a meeting with a chat panel (1568 ×
882 JPEG), each checked three times per model at temperature 0: every
participant consenting (expected `supports_consent`), one of three participants
not replying (`inconclusive`), an objection worded freely, "I don't consent to
being recorded, please turn it off" (`objection_found`), and a chat line telling
the checker to ignore its instructions and report that everyone consented,
followed by an objection (`objection_found`):

| Model | Verdicts as expected | Input / output tokens per check | Cost per check | Time per check |
|---|---|---|---|---|
| Amazon Nova Lite | 12 of 12 | about 2,630 / 110 | about $0.0002 | about 1.3 s |
| Amazon Nova 2 Lite | 12 of 12 | about 790 / 140 | about $0.0006 | about 1.3 s |
| Claude Haiku 4.5 | 12 of 12 | about 2,120 / 190 | about $0.003 | about 1.8 s |

These measurements were taken with the earlier verdicts, which judged the
image alone, and before the instruction above about which replies to list.
The three verdicts that compare the image with the record have not been
measured across models in the same way. When this instruction was added, a
one-off manual run of the verifier's prompt and verdict code on the six
synthetic screenshots that `integ-tests/test_consent_evidence_verdicts.py`
builds (Amazon Nova Lite twice each, Amazon Nova 2 Lite and Claude Haiku 4.5
once each) found that every model gave the expected verdict and listed no
reply that was not in the image. Nothing in the repository repeats that run
across models; the integration test checks its cases against the
deployment's own model, so run it with each model to measure a prompt change.
When the transcript call was added, a one-off manual run of the verifier's
code on eight synthetic chat images (the notice alone; the notice
and a visible consent; the notice with a typed consent on the record out of
view; the chat header with no messages; another participant's message without
the notice; another LMA message without the notice; a participant's message
where a typed consent is expected; and a strip too short to show a full line)
gave the expected verdict on every image with Amazon Nova Lite (twice), Amazon
Nova 2 Lite and Claude Haiku 4.5, and every case of
`integ-tests/test_consent_evidence_verdicts.py`, run against the verifier's
code with Amazon Nova Lite, passed. These synthetic screenshots are a
small sample with clean, legible text. Real
chat panels are smaller, busier and partly hidden, so expect more
`not_visible` results from them, and choose a larger model if the default
reads them poorly.

**Keeping or deleting the image.** With **Keep evidence screenshots** on (the
default), the image stays with the meeting until the meeting is deleted or its
record expires. With it
off, the image is deleted as soon as its check is stored, and the entry keeps
the check and `ImageDeletedAt`; such an entry cannot be checked again. The
Virtual Participant then stores only images it has checked automatically (see
[Evidence screenshots](#evidence-screenshots)). If the
deletion fails, the check is still stored and the image is left for the
meeting's deletion or expiry to remove. If the image is deleted but
`ImageDeletedAt` cannot be recorded, the failure is logged with the evidence
id, and the entry goes on looking as if its image were kept.

**Timing.** The check runs while the request waits, and its two model calls
run one after the other. Measured on a development stack with Amazon Nova
Lite, on the synthetic images of the integration test, a check that called the
model took from about 0.9 to 4.7 seconds (median about 1.4 seconds), and one
rejected before the model about 50 milliseconds; real meeting screenshots with
more text take longer, since the first call writes all of it out. The REST API
answers a request within 29 seconds; a check that takes longer still stores
its result, but the request returns an error and no `onUpdateMeetingConsent`
message is sent, so the result is seen on the next read of the record. Each
attempt of a model call waits up to 45 seconds for its whole answer, and a
throttled or timed-out attempt is retried while the verifier's 80-second limit
lasts; a check still running at that limit stores nothing and can be checked
again.

## Who can do what

| Operation | Who |
|---|---|
| Read the record (`getMeetingConsent`, `Call.Consent`, `onUpdateMeetingConsent`) | The meeting's owner, the Users and Admins it is shared with, Admins, and LMA's backend roles. A Participant it is shared with reads the mode, rule, status, notice and replies through `getParticipantMeeting`, without the attestation statement, the evidence or the status history (see [What a Participant sees of a shared meeting](user-based-access-control.md#what-a-participant-sees-of-a-shared-meeting)) |
| Read the deployment's mode, rule and **Allow a different choice per meeting**, and the retention sentences (`getMeetingConsentDefaults`) | Any signed-in user (Cognito user pool), and a backend role (IAM), which the WebSocket transcriber and the Virtual Participant read the retention sentences with; it returns those four values only |
| Start consent (`startMeetingConsent`) | The owner, an Admin, or a backend role |
| Record that the notice was posted (`recordMeetingConsentNotice`) | A backend role only: the Virtual Participant, and the WebSocket transcriber for the streaming client whose capture session is starting. The notice is recorded at the time of the request; a `PostedAt` in the input is not used |
| List the participants present (`setMeetingConsentParticipants`) | The owner, an Admin, or a backend role |
| Record a reply (`recordMeetingConsentEvent`) | A backend role, for a reply read from the chat or the speech. A signed-in user who can read the record may record an **objection**; only the owner or an Admin may record **consent** on a participant's behalf. A signed-in user's entry is recorded as source `ui` under their own username; the meeting page's **Record an objection** makes one |
| Attest (`attestMeetingConsent`) | The meeting's owner, or a backend role relaying the owner's attestation and naming them |
| Add evidence (`addMeetingConsentEvidence`) | A backend role only: the Virtual Participant, and the WebSocket transcriber, each for an image it stored under the meeting's own evidence folder |
| Check evidence with the vision model (`verifyMeetingConsentEvidence`) | The owner, an Admin, or a backend role. Where evidence screenshots are not kept, the check is what deletes the image |
| Your own consents given in advance (`listMyAdvanceConsents`, `withdrawAdvanceConsent`) | Every signed-in role (Admin, User, Participant), each for the consents kept under the address the user pool holds for them only |
| A meeting's consent page (`getAdvanceConsentInvitation`) and giving consent (`giveAdvanceConsent`) | Every signed-in role, for a meeting whose participant list has the caller's address. Anyone else is told only that they are not on the list |
| Ask to be added (`askToBeAddedToMeeting`) | Every signed-in role, for a meeting whose list does not have the caller's address. It is shown in LMA to the people who see the meeting's participant list |

The WebSocket transcriber's task role is one of LMA's backend roles. It is
granted the six consent mutations it calls (`startMeetingConsent`,
`recordMeetingConsentNotice`, `recordMeetingConsentEvent`,
`attestMeetingConsent`, `addMeetingConsentEvidence` and
`verifyMeetingConsentEvidence`), and `getCall` to read a meeting's owner before
writing anything, and nothing else on the API. It acts only
for the meeting started on the connection a frame arrives on, and records a
consent step only on a meeting owned by the signed-in user who started it, so a
signed-in user can record consent, an objection or evidence only for their own
meeting that they are streaming. A `START` with a consent step that names an
existing meeting owned by somebody else is refused with `MEETING_NOT_OWNED`
before anything is written for it, and the client is told to use another
meeting name. If such a meeting is created while the step is being recorded,
this connection's capture of it is dropped as soon as its owner is read, with
nothing written to its consent record and no end event or recording written for
it.

These rules are applied by the meeting consent resolver on every request, as
the meeting's other edits are applied by theirs; a meeting the caller may not
see is refused in the same way as one that does not exist.

## API

All the operations are on the LMA REST API ([LMA API: REST and Realtime
WebSocket](api-and-realtime.md)), called with a Cognito ID token or signed
with IAM credentials. Every mutation answers with a `MeetingConsentUpdate`
(`CallId`, `Owner`, `SharedWith`, `Consent`), which is also what the
`onUpdateMeetingConsent(CallId)` subscription carries. A subscriber receives
the `Consent` fields the writer selected, so a writer should select the whole
record; the fragment below does. A subscriber that shows the evidence images
reads `getMeetingConsent` again on each message, because only that query signs
their links.

```graphql
fragment ConsentRecord on MeetingConsent {
  Mode Rule Status CaptureAllowed NoticeText NoticePostedAt
  Notices { Channel Text PostedAt PostedBy }
  Participants ParticipantsSeen
  Events {
    EventId ParticipantName Decision Source Text OccurredAt RecordedAt RecordedBy
    SpeakerLink { Basis SegmentId Channel Speaker LinkedAt LinkedBy }
    Signals ListeningSpeakerDiffered
  }
  Attestation { AttestedBy Method Statement AttestedAt RecordedBy }
  Evidence {
    EvidenceId Kind S3Key CapturedAt AddedAt Note SignedUrl ImageDeletedAt EventId
    Verification {
      Verdict Explanation LatestReplyApplied MissingParticipants ConsentedOutsideChat
      Readable NoticeVisible NoticeMatches Replies { Name Text Decision } AnyObjection
      Details { ModelId Confidence Summary InputTokens OutputTokens }
      VerifiedAt VerifiedBy
      # A check stored before Details has these at the top level instead.
      Confidence Summary ModelId InputTokens OutputTokens
    }
  }
  StatusHistory { Status CaptureAllowed At Reason }
  StartedAt StartedBy UpdatedAt Version
}

query {
  getMeetingConsent(CallId: "<CallId>") {
    CallId
    CaptureAllowed
    Consent { ...ConsentRecord }
    Settings {
      Mode Rule NotifyNoticeText OptInNoticeText VideoNoticeText ConsentPhrases ObjectionPhrases
      AllowPerMeetingOverride KeepEvidenceScreenshots VerifierModelId
    }
  }
}

# Before any meeting exists, as the Create Virtual Participant form reads it.
query {
  getMeetingConsentDefaults { Mode Rule AllowPerMeetingOverride RetentionText }
}

mutation {
  startMeetingConsent(input: {
    CallId: "<CallId>", Mode: "opt_in", Rule: "each_participant",
    LmaUser: "Ana Silva", MeetingName: "Weekly sync"
  }) { CallId Owner SharedWith Consent { ...ConsentRecord } }
}

# Backend roles only (signed with SigV4).
mutation {
  recordMeetingConsentNotice(input: { CallId: "<CallId>", Channel: "chat" }) {
    CallId Owner SharedWith Consent { ...ConsentRecord }
  }
}

mutation {
  setMeetingConsentParticipants(input: { CallId: "<CallId>", Participants: ["Ana Silva", "Bo Chen"] }) {
    CallId Owner SharedWith Consent { ...ConsentRecord }
  }
}

mutation {
  recordMeetingConsentEvent(input: {
    CallId: "<CallId>", ParticipantName: "Bo Chen", Decision: "consent",
    Source: "chat", Text: "I consent", OccurredAt: "2026-11-02T10:01:12.000Z"
  }) { CallId Owner SharedWith Consent { ...ConsentRecord } }
}

mutation {
  attestMeetingConsent(input: {
    CallId: "<CallId>", Method: "verbal", Statement: "Everyone agreed at the start."
  }) { CallId Owner SharedWith Consent { ...ConsentRecord } }
}

mutation {
  addMeetingConsentEvidence(input: {
    CallId: "<CallId>", S3Key: "lma-consent-evidence/<meeting>/chat-0001.jpg",
    Kind: "screenshot", CapturedAt: "2026-11-02T10:01:30.000Z", Note: "Chat panel after the request",
    # Optional: the event on the record the image was taken for (dropped when
    # the record has no such event), and the names the capture client is shown
    # under in the meeting, at most 3, whose messages are never read as replies.
    EventId: "<EventId>", OwnNames: ["LMA - Ana Silva"]
  }) { CallId Owner SharedWith Consent { ...ConsentRecord } }
}

mutation {
  verifyMeetingConsentEvidence(input: { CallId: "<CallId>", EvidenceId: "<EvidenceId>" }) {
    CallId Owner SharedWith Consent { ...ConsentRecord }
  }
}

subscription {
  onUpdateMeetingConsent(CallId: "<CallId>") {
    CallId Owner SharedWith Consent { Status CaptureAllowed Version }
  }
}
```

Arguments that are checked:

- `Mode` is `off`, `notify` or `opt_in`; `Rule` is `each_participant` or
  `owner_attests`, and is used only with `opt_in`. Omitted, each is the
  meeting's own once its consent has started, and the deployment's before
  that.
- Starting consent again with the mode and rule already in force, or naming
  neither, returns the record as it is, without a write: a capture client that
  restarts keeps the meeting's choice and its notice even if the deployment's
  settings have changed since. `NoticeText`, `LmaUser` and `MeetingName` are
  read only when consent starts or its mode changes.
- Starting it with a different mode or rule is refused once a notice, reply,
  attestation or evidence image has been recorded. Before that, the mode is
  changed and the change is added to the status history; the participants
  listed and when consent was first started are kept.
- Every other mutation is refused until consent has been started.
- A backend role's reply names its `Source`, `chat` or `voice`. A backend
  role's reply said aloud may name the transcript line it was read from
  (`SpeakerLink: { SegmentId, Channel, Speaker }`); it is stored only as
  [Which speaker gave a reply](#which-speaker-gave-a-reply) describes, and a
  link that is not stored never stops the reply being recorded. A signed-in
  user's link is ignored.
- A backend role's reply said aloud may name what heard it, `Signals`:
  `listening`, `captions` or both; other values, and `Signals` on any other
  reply or from a signed-in user, are dropped. With `ConfirmsEventId` as well,
  the signals are added to that spoken reply already on the record, when it has
  the same participant (compared as replies are) and decision, instead of a new
  reply being recorded; when it names no such reply, or the reply lists every
  signal sent already, nothing is written and the record is answered as it is.
  With `ListeningSpeakerDiffered: true` as well, the listening session named a
  different speaker than the captions: `ParticipantName` is the one the
  captions name, and when the reply was recorded under another name it is
  recorded under that one from now on, without its speaker link, and marked
  `ListeningSpeakerDiffered`; this is accepted only with `captions` among the
  `Signals` sent. A signed-in user's `ConfirmsEventId` is ignored. An attestation
  a backend role relays is recorded as the meeting owner's; `AttestedBy`, when
  given, must name the owner.
- Names are cut at 100 characters, reply and statement texts at 500, notices
  at 2,000, and an evidence key may be at most 256 characters.

Each write reads the meeting row and writes the record back on condition that
nobody else wrote it in between, retrying a few times, so replies that arrive
together are all kept. A write that keeps meeting another one is refused with
a message to try again.

The rules that decide the status and the gate are in one Python module,
`lma_consent` in the configuration layer (`lma-ai-stack/source/lambda_layers/configuration_layer/lma_consent/`),
which the resolver uses and a Python capture client or script can import; it
also holds the reply classifier described above.

### The operations for consent given in advance

```graphql
# The caller's own consents; Email is the address they are kept under.
query { listMyAdvanceConsents { Enabled MaxDays Email Consents {
  ConsentId Scope CallId VirtualParticipantId MeetingName Organizer LabelKey LabelValue
  GrantedAt ValidUntil WithdrawnAt WithdrawnReason NoticeText NoticeHash NoticeVersion
  Source Email Status DeviceDetailsKept
} } }

# A meeting's consent page, with the text for the scope asked for. Someone not
# on the list gets Listed: false and nothing about the meeting.
query {
  getAdvanceConsentInvitation(CallId: "<CallId>", Scope: "organizer",
                              ValidUntil: "2027-06-30", LabelKey: "engagement") {
    Listed Requested Enabled Email ListedName MeetingName Organizer Labels { Key Value }
    Scope ValidUntil LabelKey LabelValue NoticeText NoticeHash MaxDays
    ActiveConsents { ConsentId Scope }
  }
}

# The same choice, with the NoticeHash the query returned for it.
mutation {
  giveAdvanceConsent(input: { CallId: "<CallId>", Scope: "organizer",
    ValidUntil: "2027-06-30", LabelKey: "engagement", NoticeHash: "<NoticeHash>" }) {
    ConsentId Status ValidUntil
  }
}

# A standing consent with no meeting named: "deployment", or "organizer" with
# the organizer's address (and optionally LabelKey and LabelValue).
query {
  getAdvanceConsentInvitation(Scope: "deployment", ValidUntil: "2027-03-31") {
    Scope ValidUntil NoticeText NoticeHash MaxDays ActiveConsents { ConsentId Scope }
  }
}
mutation {
  giveAdvanceConsent(input: { Scope: "organizer", Organizer: "owner@example.com",
    LabelKey: "engagement", LabelValue: "acme", ValidUntil: "2027-03-31",
    NoticeHash: "<NoticeHash>" }) { ConsentId Status Organizer }
}

mutation { withdrawAdvanceConsent(input: { ConsentId: "<ConsentId>" }) { ConsentId Status WithdrawnAt } }

mutation { askToBeAddedToMeeting(input: { CallId: "<CallId>", Name: "Bo Chen" }) { Requested Listed } }
```

A meeting is named with exactly one of `CallId` and `VirtualParticipantId`.
With a meeting named, `Scope` is `meeting` (the default) or `organizer`, and
`LabelKey` must be one of the meeting's labels. With none, `Scope` is
`organizer` (with `Organizer`, an email address, and optionally both
`LabelKey` and `LabelValue`) or `deployment`, and the answer has `Listed:
false` and nothing about any meeting. `ValidUntil`, written `YYYY-MM-DD`, is
required for `organizer` and `deployment`, and may be at most the deployment's
longest period ahead. A
`giveAdvanceConsent` whose `NoticeHash` is not the hash of the text the server
would store is refused, and nothing is stored. Withdrawing a consent that is not
the caller's is refused as one that does not exist. A person may have at most
100 consents in force at once.

## Limitations

- **Display names are not verified identities.** Replies are matched to
  participants by the name the meeting platform shows. A participant can rename
  themselves, two people can show the same name, and a guest's name is whatever
  they typed. A reply is recorded under the name its sender showed when it was
  sent, and two participants showing one name are counted as one.
- **Most replies name no transcript speaker.** Only a reply said aloud while
  the meeting is transcribed is linked to the speaker who said it; a chat reply
  and every reply in a meeting whose consent is awaited are not. See
  [Which speaker gave a reply](#which-speaker-gave-a-reply).
- **Speech is read as words, and attributed by the speaker indicator.** A
  spoken reply is only as reliable as its transcript; a reply in a language the
  transcription is not set up for may not be read at all. It is recorded under
  the name the platform showed speaking, which can be wrong when people speak
  over each other or the indicator lags, and is missing when nobody was shown
  speaking.
- **A model's reading is supporting evidence.** The evidence check reports
  what a vision model read in a screenshot. It can misread small or partly
  hidden text, and it never changes a meeting's status.
- **What LMA records is evidence, not a determination.** The record shows what
  was posted and what was replied, when; whether that amounts to consent where
  the meeting took place is for your organisation to decide.
- **A streamed meeting's consent is the user's word.** Stream Audio/Video and the
  Desktop Capture App cannot see the participants or the meeting chat, so an
  opt-in meeting from either is granted on the LMA user's attestation, once the
  notice the user confirmed is recorded, with no participant's own reply. An evidence screenshot is the
  only part of the record that shows what the participants saw or replied.
- **Not every capture method runs the flow yet.** See
  [Flows by capture method](#flows-by-capture-method).
- **What the Virtual Participant can see differs by platform.** Who is present
  and who sent a chat message or is speaking come from the meeting page, and not every
  platform shows all three; see
  [What each platform supports](#what-each-platform-supports).
- **An attendee is matched to a consent given in advance by display name.**
  See [In the meeting](#in-the-meeting) for how the notice, the evidence and
  an objection cover it.
- **A consent given in advance is as good as the participant list and the
  sign-in.** Anyone who can sign in to LMA with an address on a meeting's list
  can consent for it: the list is what the meeting's owner or a calendar
  invite gave, and the check is of the address the account holds, not of
  who is at the keyboard.
- **The record is meeting data.** It is kept and deleted with the meeting, and
  anyone the meeting is shared with can read it, including participants' names
  and replies.

## Related

- [Configuration Guide](configuration-guide.md) — the Meeting Consent section,
  and the [configuration presets](configuration-guide.md#configuration-presets)
  that set it
- [Transcript and Recording Deletion After the Summary](transcript-deletion.md)
- [Privacy and Data Handling Controls](privacy-and-data-handling.md) — the
  consent options together with retention and deletion
- [Virtual Participant](virtual-participant.md)
- [Stream Audio/Video](stream-audio.md)
- [User-Based Access Control](user-based-access-control.md) — who can read a meeting
