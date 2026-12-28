---
title: "Transcript and Recording Deletion After the Summary"
deployment: [cloud]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Transcript and Recording Deletion After the Summary

Some organisations need a meeting's transcript to exist only while it is being
used: to power the meeting assistant during the meeting and to write the
summary at its end. LMA can delete each meeting's transcript permanently once
the meeting is summarized, either immediately or 15, 30 or 60 minutes later,
and keep the summary.

The meeting's audio and video recordings can be deleted the same way, by a
setting of their own. Nothing in LMA reads a recording after the meeting has
ended and been summarized, other than a person playing or downloading it, so a
deployment that keeps the summary and the transcript can still choose not to
keep the recordings, and the other way round. The two settings are independent:
either can be on without the other.

This is a stronger guarantee than a short retention period. The **Days to keep
transcript segments** setting gives each segment a DynamoDB time to live, and
DynamoDB removes expired items in the background, typically within a few days
of their expiry rather than at it. Deletion after the summary does not rely on
that: it deletes the transcript at the minute it is due. In the same way,
deleting the recordings after the summary does not wait for the recordings
bucket's lifecycle rule, which removes recordings after
`AudioRecordingExpirationInDays` days.

See also [Privacy and Data Handling Controls](privacy-and-data-handling.md),
which brings together the consent options, what LMA stores and for how long,
and the deletion controls.

- [Turning it on](#turning-it-on)
- [When the transcript and the recordings are deleted](#when-the-transcript-and-the-recordings-are-deleted)
- [What is deleted and what is kept](#what-is-deleted-and-what-is-kept):
  [the transcript](#the-transcript), [what the transcript deletion removes](#what-the-transcript-deletion-removes)
  and [the recordings](#the-recordings)
- [What users see](#what-users-see)
- [How it is carried out](#how-it-is-carried-out)
- [When the meeting itself is deleted](#when-the-meeting-itself-is-deleted)
- [Copies outside LMA's stores](#copies-outside-lmas-stores)
- [Limitations](#limitations)

:::local
In a local deployment, this deletion does not happen: the deletion function is not
part of it, and audio and video are not recorded there. Delete a local deployment's
data with `./lma-local reset`.
:::

## Turning it on

There are two settings in the **Retention** section of the Configuration page,
which an Admin can change at any time:

- **Delete the transcript after the summary** deletes the transcript.
- **What the transcript deletion removes** says whether that deletion also
  removes what is drawn from the transcript; see
  [What the transcript deletion removes](#what-the-transcript-deletion-removes).
- **Delete the recordings after the summary** deletes the audio and video
  recordings.

The two deletion settings ship set to Off, and both offer the same choices:

| Choice | Effect |
|---|---|
| Off (the default) | The transcript is kept for **Days to keep transcript segments**, and the recordings for `AudioRecordingExpirationInDays`, as before. |
| Immediately | Deleted as soon as the summary is stored. |
| 15, 30 or 60 minutes after the summary | Deleted that long after the summary is stored, which leaves time to read, play or download it. |

**What the transcript deletion removes** has two choices:

| Choice | Effect |
|---|---|
| The transcript and everything drawn from it (the default) | The deletion removes the transcript and everything listed under [The transcript](#the-transcript), the meeting's whiteboards, chat attachments and files attached to meeting assistant conversations among them. |
| Only the transcript itself: keep whiteboards, attachments and links | The deletion removes the transcript, its files and the live guidance drawn from it, and keeps the whiteboards, the chat attachments, the files attached to meeting assistant conversations and the links shared in the meeting chat. |

A saved change applies to the next meeting that ends: the deletion reads each
setting as saved each time a meeting ends or is summarized. **What the
transcript deletion removes** is read when the meeting's transcript is deleted,
and recorded on the meeting; the check ten minutes later, and any later run
for the meeting, follows what was recorded. If it cannot be read then, the
run deletes nothing and fails, and is tried again as any failed run is, rather
than guess which choice applies. Whiteboards and chat attachments written
while it was **The transcript and everything drawn from it** expire with the
transcript segments, so a meeting during which it was changed to **Only the
transcript itself** keeps those earlier items only for that shorter period.
Once a meeting's transcript has been deleted, a whiteboard written to it
afterwards follows the choice recorded on the meeting, not the setting as it is
now. A meeting that has
already ended keeps the deletion time it was given, and a meeting that ended
while a setting was off keeps what that setting governs for its usual period.
A deployment that is updated to a version with the recordings setting keeps its
recordings as before: the setting starts as Off unless a preset that sets it is
applied.

The configuration presets set both:

| Preset | Delete the transcript after the summary | Delete the recordings after the summary |
|---|---|---|
| **Standard**, **Internal meetings – notify participants** | Off | Off |
| **Regulated – consent required, transcript not retained**, **Regulated – notify with opt-out, transcript not retained** | 15 minutes after the summary | Immediately |
| **Team-hosted (external meetings)**, **Customer account** | Off | Off |
| **Minimised content – summary only** | Immediately | Immediately |
| **Full record (external meetings)** | Off | Off |
| **Full record, transcript deleted (external meetings)** | 15 minutes after the summary | Off |

Every preset sets **What the transcript deletion removes** to **The transcript
and everything drawn from it**, except **Full record, transcript deleted
(external meetings)**, which sets **Only the transcript itself: keep
whiteboards, attachments and links**. Its consent request and its advance
consent text state the retention with the `{retention}` placeholder
([The retention placeholder](meeting-consent.md#the-retention-placeholder)).

The two Regulated presets and the Minimised content preset also turn **Record
meeting audio**, **Record screen video from streaming clients** and **Record
Virtual Participant meeting video** off, so under them most meetings have no
recording at all. A recording can still be stored: an uploaded meeting keeps
the file that was uploaded as its recording, and an Admin may turn a recording
setting back on while keeping the preset's retention. All three presets delete
any such recording as soon as the summary is stored, because they are meant to
keep no recording, and nothing that comes after the summary needs one. Under
the two Regulated presets the transcript keeps its 15 minutes, in which it can
be read or downloaded; under Minimised content it is deleted at once too.

See [Configuration presets](configuration-guide.md#configuration-presets),
which also lists the retention stack parameters a preset cannot set, and
[Meeting Consent](meeting-consent.md).

## When the transcript and the recordings are deleted

The transcript and the recordings are each deleted by the rules below, counted
from the same events but each with its own setting's delay, so one can be
deleted while the other is kept, or later.

- **When the summary is stored**, the delay starts counting. With
  **Immediately**, the transcript (or the recordings) is deleted at that point.
- **If no summary has been stored 60 minutes after the meeting ends** (the
  summary step failed, or is still running), the delay counts from then
  instead. The transcript is deleted whether or not a summary was ever written.
  Until then an Admin can regenerate a failed summary from the meeting page;
  once the transcript is deleted, Regenerate is refused.
- **On a deployment with no end-of-meeting summary** (`EndOfCallTranscriptSummary`
  set to `LAMBDA` with no `EndOfCallLambdaHookFunctionArn`), the delay counts
  from the end of the meeting.
- **After a transcript deletion**, whether made immediately or at its
  scheduled time, the meeting is checked once more ten minutes later. That
  removes anything written for the meeting after the deletion, such as a
  meeting assistant answer that was still being written, a segment the speech
  engine corrected after the meeting ended, or a file attached to a meeting
  assistant conversation through an upload link signed just before the
  deletion (each link lasts five minutes).

- **When the meeting is reopened** by a Virtual Participant
  [rejoin](virtual-participant.md#rejoin), or continued from the Desktop Capture
  App ([Continue an existing meeting](desktop-capture-app.md#continue-an-existing-meeting)),
  while the setting is on, a pending
  deletion is cancelled once the rejoined session starts capturing, because the
  meeting is being captured again. The rejoined session's end schedules the
  deletion afresh, by the rules above. A summary written while the meeting is
  in progress, such as the earlier session's summary arriving after the
  rejoined session has started, neither deletes the transcript nor schedules
  a deletion; the rejoined session's own summary does. A cancel that reaches the deletion
  function only after that session has ended changes nothing. While the
  setting is off, a rejoin keeps the pending deletion: it runs at its time,
  during the rejoined session if that is still going on, as the next paragraph
  describes. A rejoin whose session never starts (its launch fails, or
  the Virtual Participant is not admitted to the meeting) does not reopen the
  meeting, and the pending deletion runs at its time. A meeting whose
  transcript has already been deleted cannot be reopened, and a deletion that
  runs between the rejoin and the start of its session stops the meeting from
  reopening: the relaunched Virtual Participant is ended. Transcript segments
  that arrive for a meeting whose transcript has been deleted are not written.

A scheduled deletion runs at its time even if the setting has since been
turned off. Participants may have been told the transcript would be deleted,
and turning the setting off does not undo that promise for meetings that have
already ended.

The recordings follow the same rules for the delay, the summary wait, a
deployment with no summary, the check ten minutes after a deletion made
immediately, and a rejoin or continued meeting that starts capturing while a
deletion is pending. Three things differ, because a recording is stored after
its session has ended rather than during it:

- **A recording stored after the deletion is deleted when it arrives.** The
  WebSocket transcriber stores a session's audio, and its screen video, after
  the session's END, and a video can take longer to store than the summary
  takes to write. Once a meeting's recordings have been deleted, any recording
  stored for it afterwards is deleted as soon as its link reaches the meeting
  record, whatever the setting says by then.
- **This includes a later session's recordings.** A meeting whose recordings
  have been deleted can still be rejoined or continued, unlike one whose
  transcript has been deleted. Its later sessions' recordings are deleted as
  they arrive, so they are not kept until that session's summary and are not
  offered for playback or download.
- **Reopening is not refused.** Deleting the recordings does not stop a meeting
  from being rejoined, continued or summarized again.

## What is deleted and what is kept

### The transcript

Deleted, for the meeting, by **Delete the transcript after the summary**, with
**What the transcript deletion removes** at its default, **The transcript and
everything drawn from it**:

- every turn of the transcript, partial or final, from the meeting's
  transcript records in DynamoDB, including the meeting chat messages a
  Virtual Participant added to it;
- every meeting assistant answer stored with the transcript;
- the **Issues detected** field, which quotes the transcript, on a meeting
  recorded by a version of LMA before 0.4.0 that still carries it;
- the transcript file in the recordings bucket that the summary step writes for
  the transcript knowledge base, its metadata file, and, for an uploaded
  meeting, the Amazon Transcribe output file. Every version of each file is
  deleted, not only the current one;
- those files' entries in the transcript knowledge base, when the deployment
  has one. The knowledge base takes no removal while a sync of it is running,
  so the deletion waits for the sync, for up to about half a minute; if the sync
  is still running then, the check ten minutes later removes the entries, and
  the knowledge base's next sync, within 15 minutes, would remove them in any
  case, because their files are gone;
- the platform participant id on each consent reply linked to its speaker by
  that id (a chat reply on Teams through Azure Communication Services or the
  Zoom Meeting SDK); the link keeps its basis and when it was made, and no
  longer names a speaker;
- the page element (its HTML, `Snippet`) and the platform's message id on each
  typed consent reply's message as read (`ChatMessage`); the message keeps its
  sender and text, the time the platform showed, when it was read, and the
  element's SHA-256 and length, and a message recorded after the deletion is
  stored without them;
- the quote in each piece of [checklist](meeting-context-and-checklist.md)
  evidence, which is transcript content. Its segment id and time are kept, and
  a quote sent after the deletion is not stored;
- the meeting's [notifications](meeting-notifications.md) of category
  `guidance`, which may quote the transcript, including the guidance an MCP
  client pushed with `push_meeting_guidance`;
- the live guidance analyzer's state for the meeting, which holds a summary of
  the meeting so far;
- the meeting's [whiteboards](meeting-whiteboards.md), every version of them
  and the assistant's notes, which are drawn from the transcript; this includes
  whiteboards written entirely by hand;
- the meeting's [chat attachments](virtual-participant.md#chat-attachments):
  their records, with each one's AI title and summary, and every version of
  every file in the meeting's attachments folder. They belong to the chat lines
  of the transcript;
- every version of every file attached to a
  [meeting assistant conversation](meeting-assistant.md#attaching-files) about
  the meeting, by anyone. A file attached through an upload link signed just
  before the deletion is removed by the check ten minutes later;
- every archive prepared for download from the meeting (**Download ›
  Everything (.zip)**, **Key frames (.zip)**, **All attachments (.zip)** and
  **Meeting export (.json)**, and the MCP `get_meeting_export` tool's export
  file), every version, since an archive can hold a copy of the transcript and
  the chat attachments. An archive still being prepared when the transcript is
  deleted is removed as soon as it is finished, and the meeting page says the
  transcript was deleted while it was being prepared; choosing the download
  again prepares an archive without the transcript. A `get_meeting_export`
  export file written while the transcript is being deleted is removed at once,
  and the tool answers with an error asking for the export again.

Kept:

- the summary, on the meeting and in the transcript knowledge base, so the
  meeting can still be found and asked about. Whatever the summary quotes from
  the transcript, or from the meeting chat (a link a participant shared, for
  example), stays in it;
- the meeting record: its title, times, participants, agenda, speaker names
  and sentiment, and its labels, audience, meeting context and checklist
  (without the evidence quotes);
- the audio and video recordings, which follow **Delete the recordings after
  the summary**, below, and otherwise `AudioRecordingExpirationInDays`. Turn
  **Record meeting audio** off on the Configuration page if the audio must not
  be recorded at all;
- shared-screen key frames and the text read from them, which follow
  **Days to keep transcript segments** in full;
- the consent record, which is the evidence that participants were told,
  including the transcript line each spoken reply was linked to (its segment
  id and stored speaker, not its words, and the stored speaker each chat reply
  was linked to, without its platform participant id; see
  [Which speaker gave a reply](meeting-consent.md#which-speaker-gave-a-reply));
- the meeting's notifications of other categories, and each user's dismissals
  and mutes.

### What the transcript deletion removes

With **What the transcript deletion removes** set to **Only the transcript
itself: keep whiteboards, attachments and links**, the deletion removes:

- every turn of the transcript, including the meeting chat lines and the
  meeting assistant answers stored with it;
- the transcript files and their entries in the transcript knowledge base;
- the live guidance notifications and the live guidance analyzer's state;
- every archive prepared for download, which can hold a copy of the
  transcript;
- the evidence quotes in the checklist, and the platform participant ids and
  message elements on the consent record, as above.

It keeps, beyond what the default keeps:

- the meeting's whiteboards and every version of them. People who may change
  the meeting can still read, edit, add and delete whiteboards. The assistant
  writes to them from the transcript, so it has nothing more to write: its
  updates are not run, cannot be turned on or run on request, and a meeting
  playbook cannot be applied;
- the meeting's chat attachments, with their AI titles and summaries, which the
  meeting page, the archives and the MCP server's `get_meeting_record` still
  give;
- the files attached to meeting assistant conversations, for the day each is
  kept. A new file cannot be attached once the transcript is deleted, with
  either choice, because the assistant no longer has the transcript a question
  about it would be read with;
- the links shared in the meeting chat. The chat lines are deleted with the
  transcript, so the deletion first keeps each address on the meeting record
  (`ChatLinks`), once, with when it was first shared and the sender as shown.
  The [meeting export](meeting-export.md) and `get_meeting_record` give them.
  At most 64,000 characters are kept for a meeting, counting each link's
  address, its sender and the fields it is stored with. If they cannot be
  written to the meeting record, the failure is logged and the transcript is
  deleted all the same, so its links are not kept: keeping them never holds the
  transcript past its deletion time.

The [meeting export](meeting-export.md) still leaves out the participants: they
are read from the transcript's speakers.

### The recordings

Deleted, for the meeting, by **Delete the recordings after the summary**, every
version and delete marker of each file:

- every audio recording the meeting record links to, in every capture session
  of a meeting that was rejoined or continued, whether it was stored by the
  WebSocket transcriber, a Virtual Participant or an upload;
- the raw audio the WebSocket transcriber stores beside each of its WAV
  recordings;
- every meeting video recording the meeting record links to, from a Virtual
  Participant or from a streaming client, in every session;
- a Virtual Participant's video segments still under `lma-video-chunks/`;
- the meeting record's links to the recordings, so that the meeting page no
  longer offers them to play or download, and an archive prepared from the page
  afterwards says why they are not in it.

Kept:

- the summary, and the transcript, which follows its own setting;
- shared-screen key frames and the text read from them, which follow **Days to
  keep transcript segments**. They are taken from the video while the meeting
  runs, so they do not depend on the recording;
- chat attachments, which follow the transcript and **What the transcript
  deletion removes**;
- the consent record and its evidence images;
- the meeting record, its notifications and its whiteboards;
- a download archive prepared before the deletion, for the day it is kept (see
  [Copies outside LMA's stores](#copies-outside-lmas-stores)).

## What users see

While deletion is pending, the meeting page shows above the transcript when it
will be deleted, so anyone who needs a copy can download it first. Once it is
deleted, the page says when and what was kept, and the transcript download is
no longer offered. After a deletion of the transcript alone, it says that the
summary, the whiteboards, the files shared in the meeting and the links shared
in its chat are kept.
A meeting page that is open when the meeting ends shows the deletion time a few
seconds after the summary appears. It shows that the transcript has been deleted
the next time it is loaded.

The **Details** tab's **Capture and processing** section says the same under
**Transcript retention**: when the transcript is to be deleted or was deleted,
that the **Delete the transcript after the summary** setting did it, how many
transcript segments and files were removed, and that the summary and the
meeting record are kept while the recordings follow their own setting. For a
meeting whose transcript is
not deleted after the summary, it says that the transcript is kept for the days
set to keep transcript segments.

For the recordings, while a deletion is pending and the meeting has a
recording, the meeting page shows above the transcript when the recordings will
be deleted, so they can be played or downloaded first. Once they are deleted,
the page says when, the player and the recording downloads are no longer
offered, and the **Details** tab's **Capture and processing** section says
under **Recording retention** that the **Delete the recordings after the
summary** setting deleted them, how many recording files were removed, and
what is kept. Its **Audio recording** and **Video recording** rows read **Deleted
after the summary**; a meeting that had no recording to delete keeps the
rows' usual reason, such as **Not recorded**. A meeting whose recordings are not
deleted after the summary is shown as keeping them as the deployment's
recording retention says.

After the transcript is deleted:

- **Regenerate** on the summary is refused, because a new summary would be
  written from no transcript and replace the one that was kept. Editing the
  summary by hand still works.
- The meeting assistant has no transcript of the meeting to read. Questions
  about past meetings are answered from their summaries.
- The meeting is counted the same way in the meetings list and in usage and
  cost records.

## How it is carried out

The call event processor tells the transcript deletion function when each
meeting ends and when its summary is stored. The function either deletes the
transcript there and then, or creates a one-time
[EventBridge Scheduler](https://docs.aws.amazon.com/scheduler/latest/UserGuide/what-is-scheduler.html)
schedule that invokes it at the minute the deletion is due. The schedule
deletes itself once it has run. A deletion is only ever moved earlier, never
later, so a repeated end-of-meeting event cannot postpone it. The time each
meeting is due is written onto the meeting record, as
`TranscriptDeletionScheduledFor`.

When the deletion has run, the meeting record also carries
`TranscriptDeletedAt`, `TranscriptDeletionScope` (`everything` or
`raw_content`), `TranscriptSegmentsDeleted` and `TranscriptFilesDeleted`.
Together these are a record that the deletion happened, and of what it
removed, readable through `getCall`. A meeting whose transcript was deleted by
a version of LMA that did not record the scope has no
`TranscriptDeletionScope`, and was deleted with everything.

The recordings are deleted by the same function, on the same events, with a
schedule of their own, so moving or cancelling one deletion never changes the
other. The meeting record carries `RecordingDeletionScheduledFor` while a
deletion is due, then `RecordingsDeletedAt` and `RecordingFilesDeleted`, also
readable through `getCall`. The call event processor also tells the function
each time it stores a recording link on a meeting; for a meeting whose
recordings have been deleted, the function then deletes the new recording and
its link. The deletion removes the links only once it has deleted the files
they name, and only if no link was added meanwhile: if one was, it reads the
meeting again and deletes that recording too. A link that names no recording in
the deployment's recordings bucket fails the deletion before anything is
removed, so the meeting keeps its links and the failure goes to the
dead-letter queue described below. The call event processor tells the function
of every recording link it stores, on every deployment and with the setting
Off too; for a meeting whose recordings have not been deleted, that costs one
asynchronous invocation and one read of the meeting record, and changes
nothing.

Every step is safe to repeat. A deletion that fails is retried: by Lambda for
an asynchronous invocation, and by EventBridge Scheduler for a schedule, for up
to 24 hours. A recording link the call event processor cannot pass on to the
function fails the record, which the stream delivers again. A deletion that
still has not completed, of either kind, is kept on a dead-letter queue, and the
`transcript-deletion-dead-letter-queue-depth` alarm notifies the operational
alerts topic (see [Monitoring & Alerting](monitoring.md)). A failed recording
deletion removes no link and records nothing, so until it is run again its
files are still stored and the meeting record still links to them. The first
deletion of a meeting's recordings that fails therefore leaves them shown on the
meeting page. A later one, such as a recording stored after the meeting's
recordings were deleted whose own deletion fails, is shown only by the alarm:
once a meeting's recordings have been deleted, the page offers none, and the
**Details** tab says they were deleted after the summary.

A `meeting-ended` or `summary-written` message on the queue may be for either
kind of deletion, because those events act on both settings; the function's
log line for the failure names the kind (`the transcript deletion of …` or `the
recordings deletion of …`). Run again only the kind that failed. A `meeting-deleted` message is the removal
of a deleted meeting's knowledge base entries; running it again removes nothing
else. A `scheduled`
run deletes whatever the setting says now, so running a transcript deletion for
a meeting whose recordings failed would delete a transcript the settings keep.
The alarm's description says the same.

As a backstop, while deletion is on each transcript segment and meeting
assistant answer is also written with a DynamoDB time to live of at most two
days. Key frames keep their usual expiry. If a deletion never ran at
all, DynamoDB still removes the segments, on its own schedule.

## When the meeting itself is deleted

Deleting a meeting, from the meetings list, the meeting page, `lma meetings
delete` or the MCP server's `delete_meeting` tool, removes all of it whatever
these settings say, the summary included; [Deleting a
meeting](privacy-and-data-handling.md#deleting-a-meeting) lists every part. Two
of those parts are kept apart from the meeting's own items:

- **Its entries in the transcript knowledge base**, for both the transcript and
  the summary files. Once the files are deleted, the meeting deletion invokes
  the transcript deletion function with the trigger `meeting-deleted`, which
  removes the entries, usually within a minute, and does nothing else. It waits
  for a sync of the knowledge base that is running, for up to about two
  minutes, and raises if a data source has not taken the removal by then, for
  that or any other reason, so that Lambda runs it again, twice. A removal that
  still fails is kept on the dead-letter queue below; the next sync removes the
  entries within 15 minutes all the same.
- **The consents given in advance to that one meeting**, and each request to be
  added to its participant list with the pointer to it, which are kept under
  each person's address. They are deleted before the meeting record. A
  person's consent for an organizer's meetings or for every meeting is theirs
  and is kept, and the meeting is taken off the meetings it records having
  counted it.

The expiry of a meeting record deletes the consents given in advance to it and
its requests to be added in the same way, as far as they can be found without
the record; a consent for an organizer's meetings or for every meeting may then
keep the meeting's ID among those it counted in until it expires itself. The
transcript and summary files
follow `TranscriptionExpirationInDays` instead, and the knowledge base's next
sync after the lifecycle rule removes them, within 15 minutes, removes their
entries. See [Deleting a meeting](privacy-and-data-handling.md#deleting-a-meeting)
for what an expiry finds without the meeting's participant list.

## Copies outside LMA's stores

The deletion removes the transcript, and the recordings, from where LMA stores
them. Copies also pass through these places, each with its own lifetime:

| Where | How long | What to set |
|---|---|---|
| The Kinesis call data stream | 24 hours, the shortest Kinesis allows | Nothing; records age out on their own |
| The meetings table's DynamoDB stream | 24 hours | Nothing; records age out on their own |
| The realtime catch-up journal, which a page that reconnects or polls reads | 24 hours of references to the items that changed, and 15 minutes for an assistant answer's completion marker | Nothing. The journal stores references and reads current data, so deleted transcripts are never returned; an answer's completion marker is not returned once the transcript has been deleted. See [What the journal holds](api-and-realtime.md#what-the-journal-holds) |
| The meetings table's point-in-time recovery | `MeetingDataPointInTimeRecoveryDays` days, 35 by default: a deleted transcript can be restored, into a new table, until then | For the deletion to be final with no restorable copy, set `MeetingDataPointInTimeRecoveryDays` to `0`. Point-in-time recovery is a safety protection, so 0 also means the table cannot be restored after an accidental write or deletion. A short window keeps that protection and limits the copy: with `1`, a deleted transcript stays restorable for one day after its deletion and not after. AWS Backup plans and on-demand backups are separate copies the parameter does not change. See [Point-in-time recovery of the DynamoDB tables](privacy-and-data-handling.md#point-in-time-recovery-of-the-dynamodb-tables) |
| Lambda and container logs | `CloudWatchLogsExpirationInDays` | Keep `LogLevel` at `INFO` (the default) or above. At `DEBUG`, functions log the transcript text they handle |
| The GraphQL API's log group, `/aws/appsync/apis/<api id>`, on a stack updated from 0.4.2 or earlier | The retention it had before the update | Nothing new is written to it: the stack no longer deploys AppSync. Entries written at `AppSyncFieldLogLevel` `DEBUG` or `ALL` before the update hold request content, transcript segments included; delete the log group once you no longer need them |
| Amazon Bedrock model invocation logging | As configured for the account | Off by default. If the account has it on, every prompt is logged, including summary prompts that contain the whole transcript |
| The summary | Kept with the meeting | Summary prompts can be written not to quote the transcript; see [Transcript Summarization](transcript-summarization.md) |
| A download archive (**Download › Everything (.zip)**) prepared before the recordings were deleted | One day after it was prepared, up to about two | Nothing; the archive's lifecycle rule removes it. Deleting the transcript deletes the meeting's archives at once (see [The transcript](#the-transcript)). A person who downloaded an archive, or a recording, keeps their copy |
| The WebSocket transcriber's and the Virtual Participant's local working files | Removed by the container once the recording is stored | Nothing |

## Limitations

- Each setting applies to the whole deployment. There is no per-meeting choice.
- The delay is counted to the minute: EventBridge Scheduler runs a one-time
  schedule within the minute it is set for.
- A meeting that ended before the setting was turned on keeps its transcript
  for **Days to keep transcript segments**, and its recordings for
  `AudioRecordingExpirationInDays`.
- A recording is found only through its link on the meeting record, never by
  its file name: the producers turn the meeting's ID into a file name by
  replacing characters, so two meetings can be given the same file name, and a
  name is not proof of which meeting a recording belongs to. A recording with
  no link on the meeting record is not deleted after the summary, and follows
  `AudioRecordingExpirationInDays`. That happens when a recording's upload
  succeeded but the event announcing it was lost, and when a session's
  recording name was already taken (a client that reconnected within one
  session, for example): the WebSocket transcriber then keeps the first
  recording linked and stores the later one beside it, under the same name
  with a time added, without a link.
