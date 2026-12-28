---
title: "Virtual Participant"
deployment: [cloud, local]
---

# Virtual Participant

:::local
In a local deployment, the Virtual Participant runs in a container on your computer
and joins Zoom, Teams and Google Meet meetings as a guest with its browser, one meeting
at a time unless you set `LMA_LOCAL_VP_SLOTS`. There is no live view of its screen,
no voice assistant or avatar, no video recording, no stored Zoom account and no Zoom
Meeting SDK join, and it works with the local speech engine only. Meeting platforms
see it as coming from your computer's network. See
[Local Deployment › Virtual Participant](local-deployment.md#virtual-participant).
:::

## Table of Contents

- [Overview](#overview)
- [When to use Virtual Participant](#when-to-use-virtual-participant)
- [Several people behind one attendee](#several-people-behind-one-attendee)
  - [Cost of voice separation](#cost-of-voice-separation)
- [How Speaker Names Are Assigned](#how-speaker-names-are-assigned)
  - [Naming rows from the voice as well](#naming-rows-from-the-voice-as-well)
  - [Live rows](#live-rows)
  - [Naming voices from the meeting's captions](#naming-voices-from-the-meetings-captions)
- [Supported Platforms](#supported-platforms)
  - [Google Meet](#google-meet)
  - [Zoom passcodes and join links](#zoom-passcodes-and-join-links)
  - [Government meeting clouds (ZoomGov, Teams GCC High and DoD)](#government-meeting-clouds-zoomgov-teams-gcc-high-and-dod)
- [Joining a Meeting](#joining-a-meeting)
  - [Reviewing the launch settings](#reviewing-the-launch-settings)
  - [Joining the same meeting again](#joining-the-same-meeting-again)
- [Status Lifecycle](#status-lifecycle)
  - [The status detail line](#the-status-detail-line)
  - [How the VP decides a meeting has ended](#how-the-vp-decides-a-meeting-has-ended)
- [Join again](#join-again)
  - [Starting a new meeting](#starting-a-new-meeting)
  - [Rejoin](#rejoin)
    - [What a rejoin does](#what-a-rejoin-does)
    - [One transcript timeline](#one-transcript-timeline)
    - [Consent on a rejoined meeting](#consent-on-a-rejoined-meeting)
    - [Recordings and playback](#recordings-and-playback)
    - [Limitations of rejoin](#limitations-of-rejoin)
- [Manual Action Required (CAPTCHA, 2FA, SSO)](#manual-action-required-captcha-2fa-sso)
- [AI-driven self-healing](#ai-driven-self-healing)
- [Zoom Sign-in](#zoom-sign-in)
- [Meeting Scheduling](#meeting-scheduling)
  - [Changing a scheduled Virtual Participant](#changing-a-scheduled-virtual-participant)
- [Participant list](#participant-list)
  - [One list at a time](#one-list-at-a-time)
  - [Inviting the people on the list to consent](#inviting-the-people-on-the-list-to-consent)
- [Meeting Invitation Parsing](#meeting-invitation-parsing)
- [VNC Preview](#vnc-preview)
  - [How a viewer is authorized](#how-a-viewer-is-authorized)
    - [Known limitations](#known-limitations)
  - [Opening the preview from the meeting assistant, and closing a failed session](#opening-the-preview-from-the-meeting-assistant-and-closing-a-failed-session)
- [Launch Types](#launch-types)
  - [MicroVM launch type (default)](#microvm-launch-type-default)
- [EC2 Instance Types](#ec2-instance-types)
- [Auto-Scaling](#auto-scaling)
- [Transcription Engine](#transcription-engine)
- [Chat Introduction Message](#chat-introduction-message)
- [In-meeting Chat Commands](#in-meeting-chat-commands)
- [Meeting Chat in the Transcript](#meeting-chat-in-the-transcript)
- [Chat Attachments](#chat-attachments)
- [Meeting Consent](#meeting-consent)
- [Troubleshooting](#troubleshooting)
- [Developer Testing](#developer-testing)
- [See Also](#see-also)

## Overview

> **Not sure which capture option to use?** See [Meeting Sources](meeting-sources.md) for a side-by-side comparison of the Chrome Extension, Stream Audio/Video, and Virtual Participant.

The Virtual Participant (VP) is a headless Chrome browser that joins meetings as a separate participant, driven by Playwright. It runs on ECS (EC2 or Fargate) or, where available, in an AWS Lambda MicroVM — see [Launch Types](#launch-types). It captures audio and metadata, sending them to the LMA Kinesis Data Stream for transcription and processing.

## When to use Virtual Participant

- **Attendees on native desktop or mobile apps**: Participants are free to use native meeting apps (Zoom, Teams, etc.) instead of being limited to the browser — the Chrome Extension and Stream Audio/Video require joining from the web client.
- **Independent attendance**: The VP can join before you arrive, stay after you leave, or attend meetings you do not join at all — including scheduling it in advance.
- **Voice Assistant**: The VP is the only capture option that supports the Voice Assistant (wake phrase, push-to-talk, always-on modes).
- **Open VP live view**: Use the Meeting Assistant's "Open VP live view" feature to see the bot's browser view of the meeting in real time.

See [Meeting Sources](meeting-sources.md) for the full comparison.

## Several people behind one attendee

A Virtual Participant names speakers from the meeting roster, which is exact for
an ordinary remote attendee and useless for a conference room: everybody sharing
one speakerphone shares one roster entry, so a whole room arrives as a single
speaker.

**Virtual Participant voice separation**, in the **Transcription Engine** section of
**Configuration ▸ Configuration**, fixes that, and is on by default. With it on, the
VP tells apart the distinct voices behind one attendee and labels them
`Conference Room (spk_0)`, `Conference Room (spk_1)` and so on — the roster name
for who the platform says is talking, the voice id for which voice within it.

It also helps ordinary remote attendees, which is why it is on by default. Once a
voice has been heard long enough alongside one attendee, its rows are named after
that attendee even where the platform's active-speaker indicator is late or
flickers, which is where short replies used to get the previous speaker's name (see
[Naming rows from the voice as well](#naming-rows-from-the-voice-as-well)).

To turn it off, clear **Virtual Participant voice separation** in the
**Transcription Engine** section and save. Every VP that starts after the save then
names its rows from the meeting roster alone, with no voice ids. A meeting already
running keeps the setting it started with. A deployment upgraded from 0.3.x where an
administrator saved the Transcription Engine page keeps the value saved then, which
was off unless someone turned it on, and so does a Custom configuration profile that
holds the switch; turn it on there to get the new default. What it costs is
described under [Cost of voice separation](#cost-of-voice-separation).

Name them on the
[Speakers panel](transcription-and-translation.md#naming-the-voices), which
lists one row per voice and relabels every segment that voice produced.

The voice ids are shown only where they tell people apart. Each roster name is
shown as **one person** — `Bob Strahan` for every line, however many voice ids
separation gave him and however long each of them spoke — unless it reads as a
room (`Conference Room`, `ConfRm_1`, a room device) or its voices were given
different names, in which case it is shown as **several people**:
`Conference Room · Voice 1`, `Voice 2`. How many voices a name has, or how much
each said, does not make it several people, because separation splitting one
person's voice into two or three labels looks exactly like that. The
one-person / several-people icon beside the name's chips on the
**Transcript** tab (and beside the name in the Speakers panel) corrects either
guess with one click, and in **Several people**
each voice can be named in place; see
[One person or several people](transcription-and-translation.md#one-person-or-several-people).
So an attendee whose name does not read as a room, with several people behind it
(a shared laptop, a room named after a person), shows as one person until somebody
switches it.

The other two naming routes do **not** apply to a Virtual Participant today, and
it is worth knowing which:
[naming from what people say](transcription-and-translation.md#finding-the-names-automatically)
only considers voices whose base name is a placeholder such as
`Other Participant`, and a VP's base name is always a real roster name; and
[voiceprints](voice-enrollment.md) are seeded only into streaming sessions, not
into a VP's.

It works on either transcription engine. On Amazon Transcribe the turns are
recovered from Transcribe's own per-item speaker labels; on the
[on-demand engine](microvm-asr.md) they come from that engine's own separation.
Either way the switch is read once at the start of each meeting, so it takes
effect on the next meeting with no redeployment.

Three limits are worth knowing.

Labels arrive only when a segment finalises. Amazon Transcribe caps a result at
about thirty seconds, so the live transcript can show one roster name, and no
voice ids, for that long before the row splits into voices. The words themselves
are not lost; a watcher simply sees the separation late.

Accuracy depends on the audio, and on which engine. A room heard through a
speakerphone, compressed by the meeting platform and mixed with everyone else,
is the hardest input separation gets.

Measured on a deployed stack with four synthesised voices mixed onto one
channel, 33 seconds, identical audio to both engines:

| Engine | Distinct labels for 4 voices | Time-weighted purity |
|---|---|---|
| Amazon Transcribe | 2 | 57% |
| [On-demand engine](microvm-asr.md) | 3 | 79% |

Purity here is the share of labelled time whose label maps to a single real
person; 100% would mean every label belongs to exactly one speaker. **Prefer the
on-demand engine for rooms.** On Amazon Transcribe each label straddled more
than one person, so naming those rows attaches a real name to a substantial
share of somebody else's words — which is worse than the unseparated
`Conference Room`, because that at least claims nothing it cannot support.

Both engines merged the speaker whose turns were under about a second
("Agreed.", "Fine by me."): too little audio to characterise a voice. Expect
short interjections to be attributed to whoever spoke around them.

Synthesised voices may be more alike than real ones and the test had no room
reverb or background noise, so treat the figures as directional rather than a
guarantee for your room.

To see how a particular room separated, set the stack's **LogLevel** parameter
to `DEBUG`. The Virtual Participant then logs one `[DIARIZATION]` line per
Transcribe result, giving the number of segments it produced and the speaker it
assigned to each — which is what tells you whether the labels or the platform's
active-speaker signal is the thing going wrong.

Note what that writes: the speaker names on those lines are **participant
names**, so at `DEBUG` they reach CloudWatch Logs. No transcript text is
written by this line. Turn the level back down once you have what you need.

Where the two signals disagree on Amazon Transcribe, the finer boundary wins: a
voice label running across a change of platform speaker is split at the change,
and the platform's name is the one each part carries. The exception is a voice
that has been proven to one attendee, whose turn is kept whole under that
attendee (see
[Naming rows from the voice as well](#naming-rows-from-the-voice-as-well)). A turn split in two
can be put right with **Only this segment** on the meeting page, which is the
affordance for a single turn attributed to the wrong voice; a turn merged under
one name cannot be separated at all. (Renaming on the Speakers panel would not
help here — it is per voice, so it would rename every turn that voice produced,
not the one that was misattributed.)

The voice assistant's own speech is transcribed on a channel of its own on both
engines, so it never acquires a voice id.

### Cost of voice separation

What turning voice separation on costs depends on the engine the meeting runs on.

**On Amazon Transcribe** it costs nothing extra. The Virtual Participant asks
Transcribe for per-item speaker labels (`ShowSpeakerLabel`) on every session
whether the switch is on or off; the switch only decides whether the VP reads
them. The request, and so what Transcribe bills for it, is the same either way.

**On the [ASR MicroVM engine](microvm-asr.md)** it does not change what is billed
but does add work. A meeting gets one MicroVM whatever the switch says, sized by
the deployed bundle (8192 MiB for every bundle in the shipped catalog), and a
MicroVM is billed for its size and lifetime, not its load; see
[Cost and sizing](microvm-asr.md#cost-and-sizing). With the switch on, the engine
also runs its speaker diarizer (Sortformer, in the default bundle) on the
participants' session, which it skips when the switch is off. The voice
assistant's channel is never diarized. What has been measured, and what has not:

- On the 58-minute, two-person Zoom meeting described under
  [Naming rows from the voice as well](#naming-rows-from-the-voice-as-well), run
  with voice separation on, the engine's per-minute load line read about 32% of the
  MicroVM's 16 CPUs in every minute but one. The same meeting was not run with
  separation off, so how much of that load the diarizer adds is **not measured**.
- In that meeting one diarizer step took 34.1 s. The engine stopped returning text
  for about 35 s while its bounded audio backlog filled, and it dropped about
  1.66 s of audio, which was never transcribed. The load that minute fell to 18%,
  so the engine was blocked rather than short of CPU. Why the step took that long is
  not known, and how often it happens is not known: it is one occurrence in one
  meeting. Rows after a drop keep their place on the meeting's timeline, and the
  drop is logged (`sortformer step ... took` and `engine behind, dropped ...`); see
  [Cost and sizing](microvm-asr.md#cost-and-sizing).
- Whether diarization delays when a row reaches the transcript has not been
  measured.

**Amazon Bedrock.** Speaker naming (**Identify speakers**, which calls Amazon
Bedrock) works only on voices under a placeholder name such as `Unknown`, or under
a channel's own label. A meeting the Virtual Participant captured carries that in
its record (its capture source), and its roster names are never treated as a
channel label. So voice separation splitting an attendee into two voices, even
the only attendee who spoke, starts no automatic naming passes and adds no call to
the end-of-meeting pass; only voices under a placeholder name can cost a Bedrock
call. A meeting recorded before LMA stored the capture source has none, and there
a single roster name split into several voices is still treated as a channel label
and named (see
[Finding the names automatically](transcription-and-translation.md#finding-the-names-automatically)).

## How Speaker Names Are Assigned

A participant row is named after **the attendee the meeting platform showed as
speaking during that row's audio**, not after whoever is showing when the row
reaches the transcript, which is a second or more later. The Virtual Participant
notes each change of active speaker on the transcription audio clock at the moment
the platform reports it, so the change and the words are on the same clock.

- **On Amazon Transcribe** each word goes to the attendee shown for most of that
  word, and a result is cut into separate rows wherever that changes. A partial
  (in-progress) row carries the attendee shown for most of it until its final
  arrives and is cut.
- **On the [on-demand engine](microvm-asr.md)** the engine has already cut the rows,
  and each row goes to the attendee shown for most of it.
- The Virtual Participant's own name is never used for a participant row, and when
  the platform shows nobody speaking the last attendee shown carries on.

On Google Meet and Teams, with voice separation on, the platform's own live
captions are used as well: each caption line carries the name of the person who
said it, and a voice whose rows match those lines is named after that person. See
[Naming voices from the meeting's captions](#naming-voices-from-the-meetings-captions).

The platform reports a change slightly after it happens, so each change is moved
back by an allowance before rows are matched to it:

| Platform | Allowance | Why |
|---|---|---|
| Zoom, web client | 0 s | The page reports the change as it happens. On a three-person Zoom meeting it showed the Virtual Participant as speaking 0.08–0.36 s (median 0.16 s) after the Virtual Participant's own audio started, and other attendees' changes landed in the pause before their first transcribed word. |
| Zoom, Meeting SDK | 2 s | The SDK monitor polls every 3 seconds. |
| Teams, Chime, Webex, Google Meet | 0.75 s | The default for the other platforms. |

The `ASR_ROSTER_LAG_SECONDS` environment variable on the Virtual Participant task
overrides the allowance for every platform.

### Naming rows from the voice as well

With [voice separation](#several-people-behind-one-attendee) on, every row also
carries the engine's voice label, and the Virtual Participant uses it to correct
the platform's name rather than only appending it. The two signals fail in
different ways. The platform's active-speaker indicator names real people, but it
lags and flickers: on a two-person Zoom meeting the speaker view held each switch
for about 2.7 s and briefly showed a listener for a backchannel "mm-hmm", so a
short reply was often named after whoever had spoken before it. The voice label
names nobody, but it follows the voice.

So each voice label keeps a running, time-weighted count of the attendees the
platform showed while that voice was speaking:

- **A voice is proven** once it has at least 20 s of speech that the platform
  attributed to somebody, and one attendee holds at least 70% of it. From then on
  each of its rows is named after that attendee, whatever the platform shows at
  that moment. When the voice changes mid-conversation, the new row takes the new
  voice's attendee as soon as the engine finishes it, without waiting for the
  platform to catch up. On Amazon Transcribe, a proven voice's turn is also no
  longer cut where the platform's indicator flickers under it.
- **Until a voice is proven**, and for a row with no voice label, the row is named
  by the platform exactly as described above.
- **Hysteresis.** A proven voice keeps its attendee while that attendee holds at
  least 60% of the count, so a name does not flap as the count moves by a point.
  Below that it falls back to the platform's name.
- **A voice that turns out to be two people.** The platform's indicator is
  unreliable on short rows and reliable on long ones. A row of 3 s or more that
  the platform shows as somebody else for at least 90% of its length is named by
  the platform. Once such rows add up to 8 s (older ones count for less, with a
  half-life of 120 s of that voice's speech), the voice is demoted to platform
  naming for the rest of the engine session. That pattern is what the engine
  giving two people one voice label looks like. A demoted voice is not proven
  again in the same session, so the worst a false demotion can do is return that
  voice to platform naming.
- **A short row the platform held on somebody else.** A row shorter than 3 s is
  no evidence against a proven voice on its own, because the indicator's hold and
  flickers are about that long. The platform still names such a row when it had
  been showing one other attendee, without a change, from at least 3 s before the
  row began until the row ended, and no other voice was heard in those 3 s (the
  platform showing the Virtual Participant itself, or nobody, is a change). The
  indicator is then past its hold, and it is not holding a previous speaker,
  whose voice would have been heard, so it is showing whoever this voice is. That
  is what one person's short interjections given another person's voice label
  look like. Such rows do not count towards demoting the voice: the merged
  interjections are short, and demoting the voice would return all of its proven
  attendee's rows to platform naming for the rest of the session. A row the
  platform changed under, or one that follows another voice within 3 s, keeps
  its voice's name. A platform that reports the same attendee again (the Chime
  and Webex readers report every change they see on the page, repeats
  included) restarts the 3 s, so there the rule applies less often.
- **A name from [voice enrollment](voice-enrollment.md)** stands on its own and is
  never outvoted, should the engine report one.
- Voice labels restart with each engine session (a MicroVM reconnect, or a new
  Amazon Transcribe session), so the count starts again. Rows already written are
  never renamed. When the on-demand engine re-sends a finished row to correct its
  text, the row keeps the name it was first given.

**How the voice id is shown.** A row carries its voice id only under the attendee
the voice is attributed to: the proven attendee, or before then, the attendee
holding most of its count. Any other row carries the bare name, so a voice id
never appears under two names. A room's voices, all of which are counted for the
room, still read `Conference Room (spk_0)`, `Conference Room (spk_1)`. A remote
attendee's row that the engine happens to give a voice it mostly hears from
somebody else reads just `Ana Ruiz`, not `Ana Ruiz (spk_3)` alongside
`Sam Lee (spk_3)`. Before this change, an on-demand engine row always carried the
platform's name plus its voice id, so one voice could appear under two names. The
Speakers panel then counted those rows as a second voice of the wrong person,
which could push a one-person name towards **Several people**.

So a stored speaker is either `Name (spk_N)` or the bare `Name`, and both are
intended. Every reader shows the two the same way while the name is shown as one
person: the transcript, its chips and the page header, the Speakers panel, the
downloads, the summary and agenda prompts, and the Meeting Assistant all read
`Bob Strahan` for both. The meeting page counts a name's bare-name rows as that
name's lines, not as a voice of their own: they are not listed as a second voice
in the Speakers panel, and the speaker dialog does not offer to combine them.

**What it does on a real meeting.** The thresholds were chosen by replaying a
58-minute, two-person Zoom meeting (web client, on-demand engine, 415 rows)
through this code. The platform's speaker changes and the rows' times were taken
from the meeting's logs and transcript. Who actually spoke was judged from the
content for every row where the signals disagreed, and assumed correct where they
agreed. The meeting ran before the engine kept its timeline across dropped
audio: midway through, it dropped 1.66 s of audio, and every later row sat that
much early. The replay moves those rows back by 1.66 s, which is where the engine
now places them. On the uncorrected times, the platform alone named 37 rows
wrongly and both signals together named 6.

| Naming | Wrong rows (of 415) | Speech wrongly named |
|---|---|---|
| Platform indicator alone (before this change) | 10 | 46 s |
| Voice label alone, mapped to attendees over the whole meeting | 6 | 5 s |
| Both, as described above | 6 | 5 s |

Both voices were proven after 95 s and 105 s of the meeting, and neither was
demoted. The same 6 rows remain wrong with every evidence requirement from 5 s to
30 s and proving share from 60% to 80%. Those 6 are the first row of the meeting
and five sub-second fragments that the engine itself labelled with the wrong
voice; no naming rule can fix them. Every row then carried its voice id under one
name only. Before, 33 s of one person's speech and 25 s of the other's sat under
the wrong voice id.

To check the guard against one voice carrying two people, the replay was repeated
with one attendee's later speech relabelled as the other's voice. Counted from
the point where that relabelling starts:

| Relabelled | Platform alone | Voice label alone | Both |
|---|---|---|---|
| The second person, from 25 min | 7 | 62 | 11 |
| The second person, from 42 min | 3 | 37 | 7 |
| The first person, from 25 min | 7 | 176 | 8 |

The rule for short rows the platform held on somebody else (above) was added
later and replayed on the same meeting, on the corrected times. It renamed one row:
a 1.4 s fragment of one person's sentence that the engine had given the other
person's voice, which the platform named correctly. It left every other row's name
unchanged, proved both voices at the same moments and demoted neither, and it
renamed the same row with any lead from 2 s to 5 s. With the condition that no
other voice was heard in the lead dropped, the rule would have renamed three more
such fragments correctly, but it would also name a short reply that follows a long turn after the
previous speaker whenever a platform switches more slowly than the Zoom web
client, which is the error the voice label is there to correct. On the relabelled
replays above it changed at most one row in each (counted against the voice
labels, not against the content judgements of the first table). The original
content judgements were not kept, so those counts are not directly comparable.

It was also replayed on a two-person Zoom meeting on Amazon Transcribe (web
client, voice separation on), where one attendee said a 1.6-1.8 s objection
three times under the other attendee's proven voice while the platform showed
the speaker. Before the rule all three rows, and the objection recorded from
them, were named after the voice's attendee. With it, the second and third rows
are named after the speaker, whom the platform had then been showing for 9.1 s
and 15.1 s. The first keeps the voice's name: it began 1.7 s after a row under
another voice, and 2.5 s after the platform switched (within about 0.5 s, the
precision of the replay's clock). A short row of the voice's own attendee in
that exchange, 1.3 s after the switch, keeps the voice's name as before.

Treat these as directional. They come from one meeting, with two people, on one
platform. Teams, Chime, Webex and Google Meet report the active speaker
differently and have not been measured. Amazon Transcribe's labels are much less
pure on meeting audio (one label coincided with all three people of a three-person
Zoom standup), so on that engine fewer voices are proven and more rows keep the
platform's name. To see how a meeting was named, compare its rows' voice ids with
their names: a voice id that appears under one name throughout, and names that
change at the voice changes, mean the voices were proven.

### Live rows

A row is shown live, as partial results, while the person is still speaking, and its
final replaces it when the engine closes the row. On the
[on-demand engine](microvm-asr.md) with voice separation on, the Virtual Participant asks
the engine for a provisional voice label on each partial too. The label is read from the
most recent second of the row's own audio (see
[Partials name nobody](microvm-asr.md#partials-name-nobody)). Each partial is then named
the same way as a final:

- **When the partial's voice is proven,** the live row takes that voice's attendee at
  once, whatever the platform shows at that moment. A reply that begins while Zoom still
  shows the previous speaker is named after the person replying from its first partials,
  rather than only when its final arrives.
- **Before the voice is proven,** or when a partial has no label yet (the first fraction
  of a second of a row, an engine that does not send one, or Amazon Transcribe, which
  never labels partials), the live row is named by the platform as before.
- **No flicker.** A live row keeps the name it shows until a different name is
  confirmed. A proven voice's name replaces a platform name at once. Any other change
  needs two partials in a row (about a second) to agree on it, so a single reading, such
  as a backchannel "mm-hmm" or a diarizer blip, never renames the row, and a row cannot
  go back and forth between two names on single readings.
- **The final decides.** The final is named exactly as described in
  [Naming rows from the voice as well](#naming-rows-from-the-voice-as-well), and it is
  the row that is stored. Partials add nothing to a voice's count. When the final's name
  differs from the name its live row last showed, the Virtual Participant logs
  `[ASR] row … renamed at its final: <live name> (<source>) -> <final name> (<source>)`,
  so how often it happens can be counted from the log.

**What it does on a real meeting.** This was replayed on a 33-minute, three-person Zoom
meeting (web client, on-demand engine, voice separation on), whose log records the time
and text of every partial and every change of active speaker. The log does not record
the name each partial was sent with. On the shipped code that name is the platform's
majority over the row so far, which the replay recomputes. The replay compares each
partial's name with the name of the final row that covers the words being spoken at that
moment, which is the name the reader sees once the row is corrected. The voice labels
the engine would have sent on the partials are not in the log either. They are estimated
from the finals' labels, which come from the same diarizer frames, read 1 s behind the
partial, as the engine's refresh allows, and named after each voice's proven attendee.
Every voice in this meeting was proven early, so the estimate leaves out the platform
fallback that would apply before a voice is proven.

| Live-row naming | Time a live row showed a name other than the corrected one | Name changes on live rows | Changes back to a name already left |
|---|---|---|---|
| Platform indicator (before this change) | 146.8 s of 1,412.9 s | 31 | 3 |
| Voice when proven, no hold | 58.6 s | 50 | 18 |
| Voice when proven, with the hold described above | 66.3 s | 28 | 4 |

Of the 157 live rows, 116 were spoken by one voice. On the platform indicator, 5 of those
were still showing the wrong name when their final arrived, against none with the voice.
The other 41 were closed by the engine as one utterance spoken by two or more voices, and
split at the final. Those rows are corrected at their final whatever the live name was,
because the final gives the row's own place in the transcript to the first voice and puts
each later voice's words on a new row. A live row follows the voice currently speaking,
so on those rows the change at the final goes the other way. That case is what was
reported in this meeting: an attendee's reply was shown under the previous speaker's name
until the end of the utterance. With the voice, his name would have appeared 2.1 s into
his 4.7 s reply; the platform's majority reached him only after he had finished. The row
would still have been split when it closed. Closing a row as
soon as the voice changes, rather than at the end of the utterance, is what would remove
that correction, and the on-demand engine does not do this with the Sortformer diarizer.

With the engine's labels 0.4 s behind instead of 1 s, the wrong-name time is 58.3 s; at
2 s behind it is 111.9 s, with 46 name changes, which is why the engine refreshes its
labels for partials about once a second. All of this comes from one meeting on one
platform, with an estimate of the partials' labels rather than the labels themselves. It
has not run in a live meeting, and what it costs the engine has not been measured (see
[Partials name nobody](microvm-asr.md#partials-name-nobody)).

### Naming voices from the meeting's captions

Google Meet and Microsoft Teams can show live captions, and every caption line
carries the name of the person who said it. The platform knows that name from whose
audio the words came, not from the speaking indicator, so it does not lag or
flicker the way the indicator does. With **Virtual Participant › Name voices from
the meeting's captions** on (the default), a Virtual Participant on Google Meet, or
on Teams through the browser, turns its own captions on and uses those names as
evidence for naming [voice labels](#several-people-behind-one-attendee).

**What it needs.** Voice separation must be on for the meeting, because the
captions name voice labels and a meeting without separation has none; with it off
the captions are still turned on, but never read. It works on either transcription
engine.

**How a caption line is matched to a row.** Each final row that carries a voice
label is compared with the caption lines shown within 20 seconds of it on the
transcription audio clock. Both texts are reduced to lower-case words without
accents or punctuation, and a line matches the row when it contains at least 60%
of the word pairs of the shorter of the two, and each has at least four words.
Containment rather than overlap is used because the two are cut differently: a
Google Meet caption block holds a whole turn, a Teams caption line one utterance,
and an Amazon Transcribe row can hold several. Word pairs rather than single words
keep two people who use the same common words from matching. A row matches at most
one line; a long Google Meet block can match several rows. A row that finds no line
when it arrives is tried again as later rows arrive, for up to 90 seconds.

**When a voice is named.** Every match is one vote, for the caption's speaker, on
the row's voice label. A voice is named from the captions once at least two of its
rows have matched a line and at least 75% of its matches name one person. From then
on each of its rows, and its live rows on the
[on-demand engine](microvm-asr.md), reads `Name (spk_N)` under that name, whatever
the speaking indicator shows. The share is checked again after every match, so a
voice label that turns out to carry two people (the second person's lines bring the
share below 75%) loses its caption name at once, and its rows go back to the naming
described above rather than all being given the first person's name. Rows already
written are never renamed, and a new engine session (a MicroVM reconnect, or a new
Amazon Transcribe session) starts the evidence again, because its voice ids are new.

**Which name wins.** A name from [voice enrollment](voice-enrollment.md) is never
outvoted. Then come the captions, then a voice proven against the speaking
indicator, then the speaking indicator alone. A name somebody set on the meeting
page is never overridden: while the captions are in use the Virtual Participant
reads the meeting's [speaker names](transcription-and-translation.md#naming-the-voices)
every 30 seconds, and if somebody has named, locked or merged the speaker a voice is
being written under, it keeps writing that voice's rows under the same speaker, so
the name they gave goes on applying to the new rows. A caption name is written with
the roster's spelling of it where the two differ only in case, accents or a marker
such as `(Guest)` or `(External)`, so the same person does not appear under two
spellings.

**Caption text is evidence only.** It is never written into the transcript, never
stored, and never logged at any level. A line is kept in the Virtual Participant's
memory while it is on screen and until 90 seconds after its text last changed,
the time it can still be matched, and lines are read only
while the meeting is being transcribed: after consent where the meeting asks for
it, and not while transcription is paused from the chat. Until then the captions
are on but the page's caption area is not read, and when reading starts or resumes,
the lines already on screen, which were said before, are skipped until they leave
the screen; only lines that appear afterwards are used.

**Captions are hidden from the picture.** They are turned on as soon as the
Virtual Participant is admitted, before it posts anything in the chat, and hidden
at the same moment: the caption area is made fully transparent on the Virtual
Participant's page, so the [meeting video recording](#meeting-video-recording), the
key frames, the consent evidence screenshots and the [VNC preview](#vnc-preview) do
not show them. Captions on both platforms are a per-person view, so turning them on
is not expected to be announced to the other participants; that has not been
checked in a live meeting either. On Google Meet the space the caption area takes may still show as
an empty band at the bottom of the picture; that has not been checked.

| Platform | How the Virtual Participant turns captions on | When it cannot |
|---|---|---|
| Google Meet | The toolbar's **Turn on captions** button, or on the first attempt only, Meet's `c` shortcut when the button is not found (that attempt is made before the chat is opened, so the letter cannot be typed into the chat; later attempts use the button alone). Any participant, a guest included, can turn captions on for themselves. | Meet offers no captions for the meeting's language, or the button and the shortcut both fail. |
| Teams (browser join) | **More** › **Captions** on the anonymous client, or **More** › **Language and speech** › **Turn on live captions** on the full client. | The organiser's meeting policy withholds live captions, or the menu does not offer them. |
| Zoom, Webex | Not yet. Zoom's web client shows its caption text without the speaker's name, and Webex's caption markup has not been examined. | — |
| Chime, Teams through Azure Communication Services, Zoom Meeting SDK | Not supported: there is no caption area on the page the Virtual Participant reads. | — |

Where captions cannot be turned on, the Virtual Participant tries three times, a
minute apart once the meeting is being transcribed, then names rows exactly as
described above for the rest of the meeting. It also turns them on again if the
caption area has been gone for 30 seconds. The log says what happened:
`[captions] google-meet captions are on`, `[captions] teams captions could not be
turned on (unavailable, attempt 1 of 3)`, and for each voice
`[captions] voice spk_0 is named from the captions (3 of 4 matched lines agree)` or
`... is no longer named from the captions`. Those lines carry counts, not names; at
`DEBUG` a further line gives the names, which are participant names.

To turn it off, clear **Name voices from the meeting's captions** in the
**Virtual Participant** section of **Configuration** and save; every Virtual
Participant that starts after the save stops using the captions for names. No
configuration preset sets it. The captions are also read for spoken consent
replies, before consent too, when the meeting runs a consent flow with
**Meeting Consent › Read spoken replies from the meeting's captions** on; the
Virtual Participant then turns them on even with this setting off, and reads
them for those replies only. Only the reply's words and an image of its line
are kept from them; see
[Replies read from the meeting's captions](meeting-consent.md#replies-read-from-the-meetings-captions).

**What has not been measured.** The thresholds (20 s, 60%, four words, two matches,
75%) are the design's, not the result of a measurement, and neither platform's
caption markup has been confirmed in a live meeting by this project: the page
selectors are modelled on the platforms' published markup and tested on synthetic
copies of it. How often the captions name a voice, how much they change the
transcript, and whether Teams lets an anonymous participant turn them on in every
tenant are not known yet.

## Supported Platforms

- Zoom, including ZoomGov (see [Government meeting clouds](#government-meeting-clouds-zoomgov-teams-gcc-high-and-dod))
- Microsoft Teams, including GCC, GCC High and DoD meetings (from the browser through the Teams web client by default, or through Azure Communication Services when an ACS connection string is configured, falling back to the browser when the meeting's tenant refuses ACS; see [Teams ACS SDK Join](teams-acs-sdk.md))
- Amazon Chime
- WebEx
- Google Meet (see [Google Meet](#google-meet) for what the meeting's organiser has to allow)

### Google Meet

The VP joins a Google Meet meeting as a guest from its browser, without a Google account, under its display name (`LMA - <your user name>` by default, set on the Configuration page; see [More than one LMA in a meeting](#more-than-one-lma-in-a-meeting)). On the create form choose **Google Meet** and enter the meeting code (`abc-defg-hij`) or paste the meeting link (`https://meet.google.com/abc-defg-hij`); Meet meetings have no password, so the form does not ask for one, and a link is stored as its code. A `meet.google.com/lookup/<name>` link is not accepted: it uses a meeting nickname, which Google lets only signed-in members of the organiser's Google Workspace use, and the VP joins as a guest, so enter the meeting's code instead. Pasting a Meet calendar invitation into **Paste Invitation** fills the form in the same way. The `lma vp create --platform GOOGLE_MEET` command, the SDK, and the meeting assistant's `start_meeting_now` and `schedule_meeting` tools accept Meet too.

On the pre-join screen, when Meet first offers a choice of signing in with Google or continuing as a guest, the VP presses **Continue as guest**; that choice is not raised as a manual action, while a sign-in prompt with no guest option still is. The VP then types its name under *What's your name?*, turns the microphone off (unless a voice assistant needs it) and the camera off (unless the Simli avatar is its camera), and presses **Ask to join**, or **Join now** when Meet lets it straight in. It then waits, for up to five minutes, until it is in the meeting, posts its introduction in the meeting chat (*In-call messages*) and starts transcribing.

**What the meeting's organiser has to allow.**

- **Guests from a browser.** Meet has to accept a guest who is not signed in to a Google account. Google offers this for meetings organised from a Google Workspace account whose administrator allows participants from outside the organisation and without a Google account; a meeting organised from a personal Google account may not accept such guests at all. When Meet does not accept the VP, it shows *"You can't join this video call"*, either before any name field or a moment after the VP clicks **Join now** / **Ask to join**. The VP then reloads the page (and, after a refusal at the join click, enters its name and clicks join again), up to four times in all for the join, after pauses of 4, 8, 15 and 20 seconds (about 50 seconds in all, plus the page loads), and clears the browser's Google cookies before the second and later reloads. If Meet still refuses it, the VP stops with **FAILED** and the detail *"Google Meet did not let the participant join"* (`endTrigger` `pre-join:meet-refused`).
- **Being let in.** Somebody in the meeting has to admit the VP when it asks to join, unless the meeting lets guests in without asking. With a Google Workspace organiser, setting the meeting's **Meeting access** to **Open** is meant to let anyone with the link join without being admitted. In live attempts a guest with no Google account joined an Open meeting without being admitted. A request that is declined ends the join with `pre-join:meet-denied`, and one that nobody answers within five minutes with `pre-join:not-admitted`.
- **Chat.** The chat commands (`LMA leave`, `LMA pause` and the rest) and the introduction need the meeting chat. If the organiser has turned chat off for participants, the VP posts nothing and cannot be dismissed from the chat; remove it from the meeting from Meet's People panel instead, or end it from LMA.

What has been observed in live attempts, from a browser on an Amazon EC2 host and not signed in, to a meeting whose organiser had set Meeting access to Open: every join that reused the browser profile saved from an earlier Meet join was refused with *"You can't join this video call"*, and the first join from a fresh profile got in. A page load that Meet refused has also been followed by a reload that showed the name field, which is why the VP reloads before giving up. So a Google Meet join always starts from a fresh browser profile, and the VP never saves its profile after a Meet meeting, unlike the per-user profile kept for the other platforms (see [Zoom Sign-in](#zoom-sign-in)). Meet's reasons for refusing a guest are not documented, so these are observations rather than an explanation; treat Google Meet as working only where a test meeting shows it does.

**What is not available, or not yet confirmed, on Google Meet.**

- **Confirmed in a live meeting:** joining, the introduction and the chat (including `LMA ask` and the assistant and translator switches), the voice assistant, and leaving when the host ends the meeting for everyone. The VP opens Meet in English (`hl=en`) whatever the browser's language, and falls back to the [AI resolver](#ai-driven-self-healing) for the join controls and the chat button.
- **Speaker names are not confirmed yet.** The VP reads the audio-level indicator on each participant tile to tell who is speaking. That reading is built from one live meeting and has not yet been confirmed while people speak, so transcript lines may still carry the voice-separation label (`spk_0`, `spk_1`) rather than participants' names; name the voices in the Speakers panel. When no tile reads as speaking and exactly one other named participant is in the meeting, the VP names that participant as the speaker, so a two-person meeting is attributed either way. The VP logs each change in a tile's speaking state (`[meet] tile … speaking=…`, the first 50 per meeting), the structure of the first tiles and, at debug level, which tile elements change while people speak (`[meet] tile … activity`) over the first 45 seconds of the meeting, or until it ends if that is sooner.
- **Meeting consent:** Notify, both Opt-in rules and objections are offered. A consent typed in the chat is recorded under the sender the VP reads from the chat, as on Zoom and Chime, and one said aloud under the participant the VP shows speaking. The chat sender reading is confirmed in a live Meet meeting: on 2026-11-30, with three guests typing their replies, the VP thanked each guest by name and named the one who objected. The speaking-tile reading used for spoken replies is not confirmed yet (see the speaker names above), so where participants may reply aloud and who replied matters, use the owner-attests rule; see [Meeting Consent](meeting-consent.md#what-each-platform-supports).
- **Screen-share key frames:** key frames are judged only while a participant tile shows a presentation ("(Presentation)" or "is presenting"), so the camera grid is not kept when nobody presents. See [Screen-share signal per platform](meeting-video.md#screen-share-signal-per-platform).
- The Simli avatar has not been tested on Meet. Joining with a Google account signed in to the VP's browser profile is not supported; the VP joins as a guest.

### Zoom passcodes and join links

A Zoom meeting can be given to the VP in two ways: as the numeric meeting ID with the meeting passcode, or as the meeting's full join link.

- **Meeting ID and passcode.** The passcode is the one the invitation text shows, for example `Passcode: 1234 5678`. Zoom limits a passcode to 10 characters ("By default, a passcode can only have a maximum length of 10 characters", in the `password` field of Zoom's [Create a meeting](https://developers.zoom.us/docs/api/meetings/) API reference). The VP removes the grouping spaces from a numeric passcode and types it into the passcode box on Zoom's join screen.
- **Join link.** For Zoom, the meeting ID may be the full join link, such as `https://us05web.zoom.us/j/81234567890?pwd=...`, in the create form, `lma vp create`, the SDK, or the meeting assistant's `start_meeting_now` and `schedule_meeting` tools. The VP reads the meeting number and the link's `pwd` value from links of the forms `/j/<number>`, `/wc/<number>/join` and `/wc/join/<number>` on `zoom.us` or any of its subdomains, and on ZoomGov's `zoomgov.com` and `zoomgov.mil` (see [Government meeting clouds](#government-meeting-clouds-zoomgov-teams-gcc-high-and-dod)). If a passcode is also given, the VP uses the passcode.
- **Personal meeting link.** A personal meeting link, `https://<name>.zoom.us/my/<room>` with or without `?pwd=...`, does not carry the meeting number, so before it joins the VP asks Zoom for the link once, without following the redirect, and takes the meeting number from the `/j/<number>` link Zoom redirects to. The `pwd` value comes from the personal link, or else from the redirect, and is used as a join link's is; a passcode given separately is used instead. Only the host and the meeting number are logged. If the request fails or Zoom does not redirect to a meeting, the join ends with `pre-join:zoom-link-unresolved` and the message *"Zoom did not resolve this personal meeting link; create the Virtual Participant with the meeting ID and passcode instead."* Zoom redirects a room name it does not know to a meeting number too, so a mistyped name is found out only on the join screen, where Zoom says the meeting does not exist and the VP stops with *"Invalid meeting ID"* (`error:meeting-not-found`). The create form lists the Zoom link forms that work under the field when a link is entered.

The `pwd` value of a join link is not the passcode: it is an encoded form of it, usually 32 characters ending in `.1`, and the passcode box refuses it. A meeting password that is longer than 10 characters, or ends in a period followed by digits, is therefore treated as a link's `pwd` value. The VP's web-client join opens the meeting at `/wc/<number>/join?pwd=<value>`, as the link does, and does not type the value. If Zoom still asks for a passcode, for example because the value was cut off, the VP sets `MANUAL_ACTION_REQUIRED` with the message *"The meeting password looks like the pwd value from a Zoom link and Zoom did not accept it; enter the meeting passcode from the invitation and select Join."* Enter the passcode and select **Join** in the live view; if nobody does within five minutes, the join ends with `pre-join:passcode-not-entered`.

The meeting assistant's `start_meeting_now` and `schedule_meeting` tools check a Zoom meeting before creating the VP. A password longer than 10 characters is refused unless it has the shape of a whole `pwd` value (at least 30 letters and digits, then a period and digits, the shape seen on Zoom links) or the meeting ID is a join link with its own `pwd` value, and a meeting ID that is a link must be a Zoom join link of one of the forms above.

The Zoom Meeting SDK join (used when Zoom Meeting SDK credentials are configured) passes the password to the SDK unchanged. Whether the SDK accepts a link's `pwd` value in place of the passcode has not been tested, so give the SDK path the passcode from the invitation.

### Government meeting clouds (ZoomGov, Teams GCC High and DoD)

The VP joins meetings on the US government clouds of Zoom and Microsoft Teams, each on that cloud's own web client. Give it the meeting's join link from the invitation: the link's host is what tells the VP which cloud the meeting is on. The create form, the invitation parser, `lma vp create`, the SDK and the meeting assistant's `start_meeting_now` and `schedule_meeting` tools all keep a government-cloud link whole.

| Cloud | Hosts the VP recognises | Join links read | Web client the VP opens |
|-------|-------------------------|-----------------|-------------------------|
| Zoom | `zoom.us` and its subdomains | `/j/<number>`, `/wc/<number>/join`, `/wc/join/<number>`, `/my/<room>` | `https://zoom.us/wc/<number>/join` |
| ZoomGov | `zoomgov.com`, `zoomgov.mil` and their subdomains | the same forms | `https://zoomgov.com/wc/<number>/join` (`zoomgov.mil` for a link on that domain) |
| Teams (commercial, and GCC) | `teams.microsoft.com`, `teams.cloud.microsoft`, `teams.live.com` | `/meet/<id>?p=<passcode>`, `/l/meetup-join/...` | `https://teams.microsoft.com/v2/?meetingjoin=true#<route>&anon=true` |
| Teams GCC High | `teams.microsoft.us`, `gov.teams.microsoft.us` | the same forms | the same route on `https://gov.teams.microsoft.us` |
| Teams DoD | `dod.teams.microsoft.us` | the same forms | the same route on `https://dod.teams.microsoft.us` |

The Teams web-client hosts are the ones Microsoft lists for each cloud ([GCC High endpoints](https://learn.microsoft.com/en-us/microsoft-365/enterprise/microsoft-365-u-s-government-gcc-high-endpoints), [DoD endpoints](https://learn.microsoft.com/en-us/microsoft-365/enterprise/microsoft-365-u-s-government-dod-endpoints)). Teams GCC uses the commercial Teams domains, so a GCC meeting needs nothing extra and is joined like any other Teams meeting. A GCC High link on `teams.microsoft.us` itself is opened on `gov.teams.microsoft.us`, because `teams.microsoft.us` answers HTTPS with a certificate for other names. `<route>` is the link's own path and query for a `meetup-join` link, and `/meet/<id>?p=<passcode>` for the newer form; a passcode given separately is used instead of the link's.

**ZoomGov meeting numbers without a link.** ZoomGov meeting numbers look like Zoom's. `zoom.us` answers a ZoomGov meeting number with a redirect to the ZoomGov host that serves it (`www.zoomgov.com`, or `www.zoomgov.mil` for some numbers), so a bare meeting number given with its passcode still reaches a ZoomGov meeting. When the cloud matters before the join (the Zoom Meeting SDK join method, or a stored Zoom account the VP would sign in with), the VP asks `zoom.us` once, without following the redirect, which cloud the number is on.

**What changes on a government cloud.**

- **ZoomGov is joined as a guest with the web client.** The stored Zoom account (see [Zoom Sign-in](#zoom-sign-in)) is a `zoom.us` account and does not sign in to ZoomGov, and the deployment's Zoom Meeting SDK app is a `zoom.us` Marketplace app, so neither is used for a ZoomGov meeting. The log says so in a `[zoom]` line.
- **Teams GCC High and DoD are joined with the browser, not Azure Communication Services.** An ACS identity is issued by an Azure resource in the commercial cloud, and the ACS join has not been tried against a government tenant, so a GCC High or DoD meeting uses the browser join whatever `MEETING_TEAMS_METHOD` says. The log says so in a `[teams]` line.
- **The anonymous Teams client on GCC High and DoD is the full web client.** On these clouds the anonymous pre-join is the `/v2/` client's own screen (name field and **Join now**, the same `prejoin-display-name-input` and `prejoin-join-button` elements the VP reads), not the light-meetings client commercial Teams sends guests to.
- The browser extension recognises `zoomgov.com` and `zoomgov.mil` meeting tabs as Zoom; it already recognised GCC High and DoD Teams tabs (`teams.microsoft.us` and its subdomains).

**What has been observed, and what has not.** On 2026-12-28, from a browser on an Amazon EC2 host, not signed in: `zoom.us/wc/<number>/join` redirected numbers beginning `160` and `161` to `www.zoomgov.com` and one beginning `162` to `www.zoomgov.mil`; the GCC High and DoD web clients showed their pre-join screen (name field and a disabled **Join now**) for a `meetup-join` link whose meeting does not exist; and for a `/meet/<id>` meeting ID that GCC High did not know, the GCC High client opened the commercial Teams launcher in a new window and left its own page blank, so a VP given such a link ends at the pre-join step with `pre-join:no-name-input`. VPs launched the same day on a development stack, for meetings that do not exist, went as follows: a ZoomGov link and a bare ZoomGov meeting number both opened the ZoomGov web client (`zoomgov.com`, and `www.zoomgov.com` through Zoom's redirect), where ZoomGov said the meeting link is invalid and the VP ended with `error:meeting-not-found`; a GCC High `meetup-join` link opened the GCC High pre-join, where the VP typed its name, turned the microphone and camera off and pressed **Join now**, and stayed on the pre-join screen; and a GCC High `/meet/<id>` link ended with `pre-join:no-name-input`. A join into a real ZoomGov, GCC High or DoD meeting, admission from the lobby, and the in-meeting steps (chat, captions, roster) on these clouds have not been tried; they need a meeting organised in a government tenant.

## Joining a Meeting

1. Navigate to **Virtual Participant** in the LMA UI.
2. Enter meeting details: URL, platform, meeting ID/password, and meeting name.
3. Click **Join Now**.
4. The VP starts in approximately 20-25 seconds (MicroVM, the default), 30-60 seconds (EC2), or 1-2 minutes (Fargate).
5. Once joined, the VP posts an introduction message in the meeting chat.
6. View VP status in the UI as it progresses through its lifecycle (see [Status Lifecycle](#status-lifecycle)).

### How a Virtual Participant is launched

**Create** (and the embeddable VP loader) writes the Virtual Participant's record with `createVirtualParticipant` and then asks the server to launch it with `startVirtualParticipant`, which names the record only. The server launches it for the Virtual Participant's owner or an Admin, once: a record that has been started, is scheduled, or has a meeting is refused. A record the SDK, CLI or the meeting assistant's tools created to start now counts as started, since they launch it themselves. The launch is built from the record and the signed-in user: the meeting is created for the record's owner, and the owner's browser profile and, when the record asks for it, stored Zoom account are used. An Admin starting someone else's Virtual Participant launches it as a guest, without either. A launch that cannot be started marks the Virtual Participant `FAILED`.

A scheduled Virtual Participant is launched from its record at the meeting time by the scheduler, with the owner, browser profile and Zoom account its record holds; for a record created by a signed-in user, those are the user's own. The web UI's AWS credentials do not start the launch state machine themselves; the backend functions, the SDK and CLI (with the operator's AWS credentials), and the meeting assistant's tools do.

### How the VP gets the meeting password

The meeting password is saved on the Virtual Participant's record when it is created (or changed on a scheduled one), and the launch request does not carry it. When the Virtual Participant starts, before it opens the meeting, it reads the password from its own record in the VirtualParticipant DynamoDB table, using its ECS task role or, under `MICROVM`, its MicroVM execution role (the same role). The read asks for the record's id and password only, and the role may read nothing else from that table. This is the same on every launch type and for every way a Virtual Participant is launched: the **Create** button, a scheduled meeting, [Rejoin](#rejoin), [Join again](#join-again), the embeddable VP loader, the SDK and CLI, and the meeting assistant's tools. A record without a password means the meeting takes none.

If the record cannot be read, the Virtual Participant reads it again, four times in all over about seven seconds. If it still cannot, the Virtual Participant does not join: it is marked `FAILED` with the status detail *"Could not read the meeting password from this Virtual Participant's record, so it did not start. Try again."* (`endTrigger` `startup:meeting-password-unreadable`).

The record is read whenever there is one, on every launch type, and its password is the one used. On the ECS launch types (`EC2` and `FARGATE`), a launch request queued by an earlier release, such as an EventBridge schedule created before a stack update, can still put the password in the container's environment. That value is used only when the record has no password or cannot be read, so a password changed on a scheduled Virtual Participant after the update still applies. Under `MICROVM` the launcher does not pass such a password on, and the record is read as for any launch.

### Reviewing the launch settings

The Virtual Participant page has a **Launch settings** section (collapsed by default) that lists what the Create Virtual Participant form asked for, in three groups:

- **Meeting**: meeting name, platform, meeting ID, URL or Google Meet code, whether a meeting password was given (the password itself is never shown), the Zoom account choice for Zoom meetings, the meeting time (**Start now**, or the scheduled time in the time zone it was entered in and in yours when they differ), and the agenda.
- **Capture**: whether the meeting video (screen) is recorded. Audio recording and the transcript are not a per-meeting choice.
- **Consent**: the meeting consent choice for this meeting, or **Not set (deployment default)** when the deployment's [Meeting Consent](#meeting-consent) setting applies.

A setting the form did not send, such as on a Virtual Participant started from an MCP client or created before the setting was recorded, reads **Not set (deployment default)** or **Not recorded**.

### Joining the same meeting again

To send a Virtual Participant to a meeting that an earlier one attended, such as a recurring meeting link or a meeting the earlier one left early, open the earlier Virtual Participant's page and choose **Join again** in its **Actions** section. It opens this form filled in from the earlier Virtual Participant, with a choice between continuing the earlier LMA meeting and starting a new one, and the saved meeting password is used without being entered again. See [Join again](#join-again).

## Status Lifecycle

The VP reports a granular status as it boots, joins, and runs. The UI uses these to give a precise picture of where in the startup sequence the VP is:

| Status | What's happening |
| --- | --- |
| `INITIALIZING` | Step Functions has submitted the ECS RunTask request (or `RunMicrovm` under `MICROVM`); the VP is being scheduled |
| `WAITING_FOR_CAPACITY` | The task is queued waiting for compute placement (typically 60-90 seconds). On **EC2**, the capacity-provider auto-scaler may be launching a new host (see [Auto-Scaling](#auto-scaling)); on **Fargate**, this is the brief serverless provisioning / networking step. The UI tailors this message to your deployment's `VPLaunchType`. |
| `BOOTING` | Container started; pulling Chrome image, starting Xvfb / VNC / PulseAudio |
| `REGISTERING_NETWORK` | Registering the task with the live-view ALB (typically 30-60 seconds). Skipped under `MICROVM`, which has no ALB — each MicroVM exposes its own HTTPS endpoint. |
| `HYDRATING_PROFILE` | Restoring the per-user Chromium profile (cookies, "trusted device" markers) from S3 |
| `LAUNCHING_BROWSER` | Launching Chromium via Playwright (`chromium.launchPersistentContext`) |
| `VNC_READY` | Browser is up; live-view viewer can connect |
| `CONNECTING` | Initializing audio/video pipelines (Nova Sonic, Simli avatar, agent mic) |
| `JOINING` | Navigating to the meeting URL; signing in to Zoom if credentials are stored |
| `MANUAL_ACTION_REQUIRED` | A CAPTCHA, 2FA, SSO, consent dialog, or other Zoom verification step needs human input — see [Manual Action Required](#manual-action-required-captcha-2fa-sso) |
| `ACTIVE` / `JOINED` | VP is in the meeting and capturing audio |
| `COMPLETED` / `ENDED` | Meeting ended cleanly (host removed the VP, all attendees left, or the VP got "lonely"). The owner or an Admin can send it back into the same meeting with [Join again](#join-again). |
| `FAILED` | The VP could not join. The DDB record carries an `errorMessage` describing what went wrong (e.g. *"Meeting join failed: …"*, *"Zoom login failed: invalid credentials"*, *"ECS RunTask soft-failure: agent not connected"*) |

When ECS reports a "soft failure" on RunTask (returns HTTP 200 with a non-empty `failures` array — typically the container instance agent is briefly disconnected), the state machine catches it explicitly and writes `FAILED` plus the original failure reason to the VP record, instead of leaving the VP stuck in `INITIALIZING` indefinitely. That write is conditional on the row not having reached a terminal status, so a task that did start and is reporting its own outcome keeps it.

### The status detail line

Alongside `status`, the VP record carries two fields describing the current status in more detail:

| Field | Contents |
| --- | --- |
| `errorMessage` | The prose the UI shows under the status. It is the detail line for every status, not only failures: the reason a meeting ended on `COMPLETED` (*"Asked to leave by Jeremy."*), the current sub-step while the VP is still `JOINING` (*"Waiting to be admitted…"*), and the error on `FAILED`. |
| `endTrigger` | The machine-readable counterpart: which branch the VP exited through, from the vocabulary below. Written on `COMPLETED` and `FAILED`, so join outcomes across many meetings can be counted with a query over the VP table instead of a search through container logs. |

A third field, `joinMethod`, records how the VP joined, once it is admitted; it is shown on the Virtual Participant's page under **Connection Details → Join method** and is not cleared by later status changes. Only Teams writes it today: `acs`, `browser`, `browser:acs-refused:<subCode>` when the browser join took over from a refused Azure Communication Services join, or `browser:acs-unavailable` when it took over because Azure Communication Services could not be used (see [Teams ACS SDK Join › Which method joined](teams-acs-sdk.md#which-method-joined)).

Reaching `JOINED`, `ACTIVE` or `COMPLETED` without a new detail to show clears `errorMessage`, so a message from earlier in the same run — a join sub-step, or an attempt that did not work out before a later one did — is not still displayed next to a VP that is in the meeting.

Most values are one of these fixed strings:

| Group | Values |
| --- | --- |
| Never got in | `pre-join:not-admitted`, `pre-join:no-join-button`, `pre-join:no-name-input`, `pre-join:goto-failed`, `pre-join:ai-error-screen`, `pre-join:meet-refused`, `pre-join:meet-denied`, `pre-join:meet-invalid-code`, `pre-join:meet-ended`, `pre-join:passcode-not-entered`, `pre-join:zoom-link-unresolved`, `acs-not-admitted`, `sdk-not-admitted`, `enterprise-login-timeout` |
| Asked to leave in chat | `chat` |
| Left after a participant objected to recording ([Meeting Consent](meeting-consent.md#objections)) | `consent-objection` |
| The meeting ended | `post-meeting-screen`, `dialog-watchdog` (also for a removal), `meeting-ended-text`, `meet-ended-screen`, `HANGUP_BUTTON_HIDDEN`, `REJOIN_BUTTON_APPEARED`, `ZOOM_END_DIALOG`, `SDK_HOST_ENDED`, `SDK_REMOVED`, `SDK_DISCONNECTED` |
| Everyone else left, or the VP was removed | `meet-removed-screen`, `attendees-left`, `acs-participants`, `sdk-participants`, `participants-watchdog`, `participants-ui:counter-gone`, `participants-ui:page-dead`, `attendee-badge-missing` |
| Ran out of time, or lost the page | `meetingTimeout`, `renderer-crash`, `navigated-away`, `meet-left-screen`, `URL_CHANGE_BLANK`, `ZOOM_END_DIALOG_ABORTED` |
| The join threw, and the message matched one of the container's six classes | `error:renderer-crashed`, `error:password`, `error:meeting-not-found`, `error:meeting-ended`, `error:permission-denied`, `error:unclassified` |

The rest are a fixed prefix plus a detail that came from the platform, so the prefix is what groups and what follows the colon varies:

| Form | Written when | Detail after the colon |
| --- | --- | --- |
| `ACS_REMOVED:…`, `ACS_DISCONNECTED:…` | The Teams SDK reported the call disconnected, or the VP removed from it | The SDK's own `code` and `subCode`, or `no-endreason` |
| `webex-text:…` | A Webex meeting-end phrase appeared on the page outside chat, captions and transcripts, with the in-meeting controls gone (or the phrase stayed for 2 minutes in a silent meeting) | Which of five phrases matched |
| `error:…` | The Webex watcher threw while waiting for the meeting to end — so, after the VP was admitted | The start of the underlying browser message |
| `poll-error:…` | The Chime meeting-end poll threw | The start of the underlying browser message |

Note that `error:` appears in both tables and means different things in each. The six values in the first are written by the container's own classifier when a *join* throws, and are fixed. An `error:` value that is not one of those six came from the Webex watcher *after* admission, and its detail is whatever the browser said — so **the value space is open**, and this page cannot list it. Group those by prefix and read `errorMessage` for the detail, which is where prose belongs.

Whatever follows the first colon is reduced to a lower-case, hyphenated slug before the value is stored, and the whole value is capped at 100 characters. That is what keeps the second table countable: two reports of the same failure become the same string whatever the wording or punctuation around them. A trigger with no colon is stored exactly as it is.

`COMPLETED` means the VP was in the meeting. A VP that never got in — not admitted, or stuck on the pre-join screen — ends as `FAILED` with *"Could not join the meeting (was not admitted, or stuck on the join screen)."*, on every platform.

### How the VP decides a meeting has ended

The VP leaves on its own so an abandoned meeting is not recorded (or billed) indefinitely. It uses several signals, in order of confidence:

1. **An in-meeting chat command** — `LMA leave` and its synonyms; see [In-meeting Chat Commands](#in-meeting-chat-commands).
2. **A positive end-of-meeting signal from the platform** — on Teams, the post-meeting screen ("You left the meeting", "The meeting has ended") or a post-meeting URL, checked before anything else on every poll, so a meeting Teams announces as over is detected on the first poll. The hang-up button disappearing is a second such signal, watched continuously rather than on the poll cycle. It counts only once the rest of the call interface has gone with it: the VP then re-checks every 5 seconds and leaves when neither the hang-up button nor any other in-meeting control (the chat, People and microphone buttons, the call toolbar, the meeting stage) has been visible for three checks in a row, about 15 seconds. A toolbar that collapses or redraws hides the hang-up button while the meeting is still running, and while another in-meeting control is visible the VP stays; if Teams leaves such a control behind after the meeting ends, the watchdog described below still ends it.
3. **A sustained empty roster** — the participant count is present and reads one or fewer for several consecutive polls.
4. **A sustained absence of the whole meeting UI** — neither a readable participant count nor any in-meeting controls. This is the backstop for the case where none of the above fires.

A VP that joins before anybody else waits for the first attendee. Until the attendee count has shown somebody other than the VP, a count of one or fewer ends the meeting only once five minutes have passed since the VP joined, on every platform and join path (Zoom, Chime, Teams, Google Meet, the Zoom SDK and the Teams ACS join). The VP's log says when it is waiting (*"Nobody else has joined yet … waiting up to N s more for the first attendee"*). Once somebody else has been in the meeting, the rules below apply as before, and a VP still alone when the five minutes are over leaves then, so one sent to a meeting that never starts does not stay until its maximum duration.

On Zoom (browser join) and Amazon Chime, the VP no longer leaves as alone on a single reading of the attendee counter: the counter's change events leave only once it has stayed at one or fewer — the VP by itself — for 60 seconds (Zoom's separate participants check, two samples 30 seconds apart, still applies); any higher reading in that time cancels it, so a counter that redraws for a moment does not end the meeting. On Chime, the page counts as gone only after 15 failed checks in a row (about 30 seconds), not after one.

Zoom's participants check, every 30 seconds, also ends the meeting as a removal (`participants-ui:counter-gone` or `participants-ui:page-dead`) when the attendee counter is missing from the page, or the page cannot be read. That now needs four checks in a row (about 2 minutes) with no participant activity in the last 10 minutes (the activity described below for Teams); while participants are speaking, a missing counter is not counted, because a hidden or redrawn toolbar takes the counter with it in a meeting that is still running. Zoom's own end and removal dialogs are the prompt signal: the VP leaves on the dialog that says the meeting has ended or that it was removed (`ZOOM_END_DIALOG`). Only those dialogs count, recognised by their text; a primary button elsewhere on the page does not. When the AI dialog watchdog reads a removal or meeting-ended notice first, the VP ends the meeting as removed or ended by the host (`dialog-watchdog`) rather than asking for manual action; on the other platforms such a notice is left to the handler's own end detection.

On Webex the end signal is the text of Webex's end screen (*"This meeting has ended"*, *"You have left the meeting"*, *"Meeting disconnected"*), checked every 2 seconds. Text in chat messages, captions and transcripts is not read, and the phrase ends the meeting only once Webex's in-meeting controls (the microphone, camera, participants and leave buttons) are gone. If the phrase stays on the page for 2 minutes with a control still visible and no participant has spoken in the last 10 minutes, the VP leaves as well, so an end screen that leaves a control behind does not keep it until the meeting timeout.

On Google Meet the same four signals are read from Meet's page. The end-of-meeting signal is Meet's own screen once its **Leave call** button has gone (*"You've been removed from the meeting"*, *"The call has ended"*, *"You left the meeting"*), or the page leaving meet.google.com; the screen's wording is only read once the button has gone, so chat text that happens to contain it is not mistaken for the end of the meeting. The participant count is the number Meet shows beside **People** in the call's controls (the VP included), and an unreadable count with the Leave call button still on screen does not count towards leaving, as with Teams below. Meet uses the default bounds below; the three Teams settings do not apply to it.

The distinction between the third and fourth signals matters, and getting it wrong is what caused [#660](https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/issues/660). Teams removes the roster button, and with it the participant-count badge, whenever the meeting toolbar collapses — most commonly during a content share or in full-screen layouts. An unreadable badge therefore says nothing on its own: it is equally the signature of a meeting that ended and of a meeting where someone is presenting. So before an unreadable count counts towards leaving at all, the VP checks whether the rest of the in-meeting interface (the stage, the calling screen, the call controls) is still present, and while it is, the VP stays. That matters because nothing in the VP moves the pointer, so a toolbar that auto-hides during a share can stay hidden for the whole presentation.

That check is itself bounded, deliberately, because Teams is not reliable in the other direction either: it sometimes leaves in-meeting controls on screen after a meeting has ended, which is how a Virtual Participant once kept recording long after everyone had gone. So the in-meeting interface can hold the VP in a meeting with an unreadable roster for about 30 consecutive minutes, after which the unreadable count starts counting again and the VP leaves about five minutes later. A readable count at any point restores the full allowance, so a meeting containing several long shares is fine; it is one unbroken half-hour with no readable roster at all that is treated as suspicious. The worst case in either direction is therefore bounded: a share is safe for half an hour at a stretch, and a meeting whose end Teams announces to nobody is left about 45 minutes after a participant last spoke at the default cadence (the 10-minute activity window described next, then about 35 minutes of unreadable count) — and never more than about 70 minutes after, whatever the settings below.

Two things keep that bound from ending a meeting that is still running. First, **participants speaking keep the meeting live**: while a participant other than the VP has spoken within the last 10 minutes (a transcript on the participants' channel, or the platform's active speaker changing to someone other than the VP), an unreadable count does not count towards leaving at all, so the 30-minute allowance only runs in a meeting that is both unreadable and silent. A meeting that ended sends no participant audio, so this does not hold a VP in a meeting that is over: the unreadable-count bounds start counting 10 minutes after a participant last spoke. The same applies on Google Meet. Second, on the **Teams light-meetings client** (the web client used when Teams refuses the ACS join, which often shows no participant-count badge), the VP reads the count from the People pane's *In this meeting (N)* heading, at most once a minute, once the list in the open pane has stayed the same for 2 seconds (the client receives the live list only while the pane is open, so the list it first shows can be out of date), and uses it as the attendee count while it is under three minutes old. To keep the pane's opening and closing to a minimum, the watchdog uses a recent count that shows others present as it is, and opens the pane itself only when no participant has spoken for two minutes, when a badge it could read on the previous check has gone (Teams has been seen to remove the badge when the VP is left alone), or to re-check a count of one or fewer. The sustained-empty-roster rule then works there too, decided on consecutive pane reads (about once a minute) rather than on every check, so a VP left alone leaves about three minutes after the badge goes, or about four to five minutes after a participant last spoke when there was no badge. Where no count can be read at all — on light-meetings when the People pane gives no list or the VP has stopped opening it because the chat did not come back after it closed, and on the full Teams client while its badge is hidden — only the unreadable-count bounds above remain, and a VP left alone in such a meeting leaves about 45 minutes after a participant last spoke.

Three settings control the timing, in the **Virtual Participant** section of the [Configuration page](configuration-guide.md), where they can be changed while the stack runs, with no stack update. They apply to the **Teams browser join path** only — Zoom has its own equivalent, and the Teams ACS SDK join path (used when `AcsConnectionString` is configured) gets deterministic roster events instead and needs none of this. Both the ECS and MicroVM launch types honour them. The defaults suit Teams as it behaves today; change them only if a deployment is consistently leaving meetings early, or lingering after they end:

| Setting | Default | Meaning |
| --- | --- | --- |
| **Teams: milliseconds between meeting checks** | `20000` | How often the VP samples the meeting UI, in milliseconds. Range 1000–120000. |
| **Teams: checks alone before leaving** | `3` | Consecutive polls reading one or fewer attendees before the VP leaves — about 60 seconds at the default cadence. Range 1–90. |
| **Teams: checks without a meeting before leaving** | `15` | Consecutive polls with neither a readable attendee count nor any in-meeting controls before the VP leaves — about 5 minutes at the default cadence. Range 1–90. |

A value saved on the Configuration page takes effect on the next Virtual Participant to start. Editing the VP task definition by hand does not work: both launch types reference a specific task-definition revision, so a revision registered outside CloudFormation is never used. To change one, an Admin makes and activates a Custom configuration profile (see [Configuration profiles](configuration-guide.md#configuration-profiles)) and saves the setting there.

Inside the container the three values are the `VP_ATTENDEE_POLL_MS`, `VP_POLLS_BEFORE_END` and `VP_POLLS_BEFORE_END_MISSING` environment variables, and a value saved on the page replaces the variable when the Virtual Participant starts; the variables are also how they can be set when [running the container locally](virtual-participant-local-dev.md). The container also bounds them on its own, in both directions: a value that is not a whole number in range is ignored in favour of the built-in default, and each tolerance is held inside a wall-clock window however the cadence and the count combine: 4 to 30 minutes for an unreadable meeting, and 30 seconds to 10 minutes for an empty one. So lowering the cadence for more frequent logging cannot accidentally narrow a tolerance to seconds, and raising a count cannot leave a VP running without a backstop. A count outside its window is adjusted rather than honoured, with a line in the log saying so — at the default cadence, for instance, **Teams: checks without a meeting before leaving** below 12 is raised, despite the page accepting 1.

Every decision the watchdog makes is logged. The resolved values appear once per meeting next to `Listening for attendee changes`; each poll logs its running counter against the bound that applies to it; and a poll held back by the in-meeting interface reports which element it matched, along with how much of the 30-minute allowance is left. If a Virtual Participant ever leaves a meeting that was still running, or lingers after one ended, those lines are what to look at first.

### How the VP leaves the meeting

When the VP ends while it is still in the meeting, it leaves through the platform's own controls before it closes its browser, so the meeting stops listing it straight away. Closing the browser alone leaves the VP on the participant list until the platform times out the connection, which took several minutes on Zoom. This applies when the VP is ended from LMA (the **End** button, `endVirtualParticipant`, `lma vp end` or the SDK), and when it leaves on its own after a chat command, an objection, being left alone, or reaching its maximum meeting duration. It does not apply when the host ended the meeting or removed the VP.

The VP clicks **Leave** and, where the client asks, confirms (on Zoom, **Leave Meeting**; it never chooses **End Meeting for All**). The Zoom and Teams SDK joins leave through the SDK. The leave has 8 seconds; if the VP cannot find the control or the click does not finish in that time, it carries on with its shutdown and the platform removes it when the connection times out, as before.

Ending a VP from LMA stops its ECS task or terminates its MicroVM. ECS sends the container `SIGTERM` and stops it 30 seconds later, and the MicroVM's terminate hook allows 30 seconds, waiting up to 25 for the VP to finish. The VP leaves the meeting first, then does the same end-of-meeting work as when a meeting ends on its own: it stops the consent flow (waiting at most 3 seconds for its evidence, rather than 15), stops key-frame sampling and transcription, uploads the audio and video recordings and sends their links to the meeting, and sends the meeting's END event. It then records its status and saves its browser profile. The leave and the consent waits take at most 16 seconds together; the uploads take as long as the recordings need, and one still running when the grace period ends is cut off. Its log has `Received SIGTERM`, then `Leaving the meeting (stopped by SIGTERM)` and `Leave the meeting: left` (or `not-left`, `timeout` or `failed`).

## Join again

**Join again**, in the **Actions** section of a Virtual Participant's page, sends a Virtual Participant back to the meeting an earlier one attended: a meeting it left too early (the host removed it, it crashed, or somebody ended it by mistake), or a recurring meeting link. The button is shown to the Virtual Participant's owner and to Admins, once it is no longer waiting for a scheduled launch, and the server holds the same rule.

Join again opens the **Create Virtual Participant** form on the Virtual Participants list, titled **Join again** and filled in from the earlier Virtual Participant: the meeting name, platform, meeting ID or link, agenda, meeting preparation (labels, audience, meeting context and checklist), meeting consent choice and video recording setting. At the top of the form is a choice between two ways to join:

- **Continue meeting "<meeting name>"** sends the same Virtual Participant back in, and it adds to the same LMA meeting. This is a [rejoin](#rejoin). It is the default when it is available.
- **Start a new meeting** starts a new Virtual Participant, which records a new LMA meeting. See [Starting a new meeting](#starting-a-new-meeting).

**Continue** is available when the Virtual Participant has left (status `ENDED`, `COMPLETED` or `FAILED`), it started an LMA meeting, the meeting still exists and its transcript has not been deleted. Otherwise the choice is shown greyed out with the reason, and the form opens on **Start a new meeting**. Some reasons are known only when the form is submitted, for example that the Virtual Participant's earlier run is still shutting down; the form then shows the server's reason and stays open.

Continuing joins now: the form has no meeting time, and the meeting name, password, agenda, meeting consent choice and video recording setting are those the Virtual Participant was started with, shown but not editable. The Meeting preparation section is not shown: a continued meeting keeps the preparation it has, and it is changed on the meeting page. The platform and meeting ID or link can be edited, but editing either names another meeting, so the choice moves to **Start a new meeting** and a note under the choice says so. Choosing **Continue** again restores the original meeting details and settings.

In both cases the user does not have to enter the meeting password again. LMA stores it on the Virtual Participant and never returns it to the browser, so the form cannot show it; when the earlier Virtual Participant had one, the password field says **The saved password will be used**. A meeting link carries its own password and is copied with it.

### Starting a new meeting

**Start a new meeting** creates a new Virtual Participant, owned by the user who starts it, and it records a new LMA meeting with its own transcript and summary; nothing is added to the earlier meeting. Any field can be changed, and the new Virtual Participant can join now or be scheduled. The Zoom account choice, the stored browser profile and the acknowledgement checkbox are as for any new Virtual Participant: they belong to the user who starts it, and the checkbox has to be ticked again. The copied meeting consent choice is checked as on any new Virtual Participant: when the deployment's current [Meeting Consent](#meeting-consent) setting no longer allows it, the form goes back to the deployment's setting.

The meeting password follows these rules, which the server applies:

- With the platform and the meeting ID unchanged and the password field left empty, the earlier Virtual Participant's stored password is copied onto the new one. The password field says **The saved password will be used. Enter a password to use a different one.**
- A password typed into the field is always used instead.
- When the platform or the meeting ID changed, nothing is copied, and the password field works as on any new Virtual Participant.

The server launches the new Virtual Participant (or, when it is scheduled, the scheduler does at its time, as for any scheduled one), as it does for the plain **Create** button (see [How a Virtual Participant is launched](#how-a-virtual-participant-is-launched)). The launch does not carry the copied password: the new Virtual Participant reads it from its own record when it starts, as every launch does (see [How the VP gets the meeting password](#how-the-vp-gets-the-meeting-password)). A launch that cannot be started marks the new Virtual Participant `FAILED`. The operation is available to API clients as the `joinAgainVirtualParticipant` mutation, for the earlier Virtual Participant's owner and Admins; its answer, like every read, carries no meeting password.

### Rejoin

**Continue meeting** relaunches the Virtual Participant into the same online meeting, and it adds to the same LMA meeting as before: the same CallId, the same meeting page and transcript, under the meeting's original date in the meeting list. A meeting already shown as **Done** is reopened.

A rejoin is refused for a Virtual Participant that was never admitted to its meeting, because no LMA meeting was created to reopen, and when the meeting's transcript has already been deleted by the Retention settings (see [Transcript deletion](transcript-deletion.md)); a deployment that deletes transcripts **Immediately** after the summary therefore cannot reopen a meeting once its summary is written. The server holds the rule on who may: the caller must be the Virtual Participant's owner or an Admin, and also the meeting's owner or an Admin. Being one of the people a meeting is shared with is not enough. The same operation is available to API clients as the `rejoinVirtualParticipant` mutation, and from the `lma` CLI and the SDK as `lma vp rejoin --id <vpId>` and `client.vp.rejoin(vp_id)` (see [LMA CLI](lma-cli.md#lma-vp--virtual-participant-operations)).

The streaming clients continue an existing meeting through the same sessions, with the `reopenMeeting` mutation: the Desktop Capture App, the Stream Audio/Video page and the browser extension each have **Continue an existing meeting…** (see [Continuing an existing meeting](websocket-streaming-api.md#continuing-an-existing-meeting)), and `lma meetings reopen` and `client.meetings.reopen` call it for any other client.

#### What a rejoin does

The meeting is captured in **sessions**. The first session is the one the Virtual Participant started; each rejoin adds one more, numbered from 2. A streaming client that [continues the meeting](desktop-capture-app.md#continue-an-existing-meeting) adds a session in the same way, numbered after every session before it, so a meeting can have sessions from both.

1. Rejoin resets the Virtual Participant to `INITIALIZING` and clears how its earlier run ended, records the new session number on the Virtual Participant and on the meeting record, and starts a launch as the **Create** button does. The relaunched Virtual Participant reads the meeting password from its record when it starts, as every launch does (see [How the VP gets the meeting password](#how-the-vp-gets-the-meeting-password)). It is started with a launch token of its own (the Virtual Participant's id and the session number), because a launch is idempotent on its token and the first launch used the Virtual Participant's id alone. If the launch cannot be started, the Virtual Participant is marked `FAILED` with the reason, and Rejoin can be tried again. Rejoin is refused while the Virtual Participant's earlier run may still be running: a failed run waiting for its failure to be acknowledged (**Got it** on the failure banner ends the wait), or one still shutting down. It is also refused while the meeting is being continued from a streaming client such as the [Desktop Capture App](desktop-capture-app.md#continue-an-existing-meeting), and for 15 minutes after a client reopened the meeting to continue it, unless that capture has started and ended by then.
2. The relaunched Virtual Participant joins as on any join. Its status line, live view, manual-action prompts and chat commands all work as before, and it posts the meeting's consent notice again (see [Consent](#consent-on-a-rejoined-meeting) below). When the meeting is transcribed by an [ASR MicroVM](microvm-asr.md), the session asks for a MicroVM of its own, named after the session, rather than the one the meeting's first session started. On the ECS launch types, a late notice that the earlier run's task has stopped does not mark the new run failed.
3. When it starts capturing, its START event names the session. The meeting has existed since the first session, so the event does not create it again: the call event processor sets it back to in progress (`STARTED`), once per session, and invokes the start-of-call hook again, with `SessionNumber` in its payload (see [`StartOfCallLambdaHookFunctionArn`](cloudformation-parameters.md#startofcalllambdahookfunctionarn)). A START that is delivered twice, or that names a session no rejoin allowed, changes nothing. The meeting keeps its existing transcript, recordings, consent record and summary text; its summary state is cleared, because it describes the earlier session. A transcript deletion that was scheduled when the meeting last ended is cancelled at this point while the Retention setting is on, and the session's END schedules it again. With the setting off, the pending deletion is kept and runs at its time, even during the rejoined session (see [Transcript deletion](transcript-deletion.md)).
4. When it leaves, its END event finds the meeting in progress, so the end-of-meeting work runs again: the speaker naming pass, the transcript deletion schedule, and the summary, which is generated again over the whole transcript. The post-call summary hook and the transcript knowledge base receive the new summary and transcript files as they do for any meeting. The Virtual Participant and the **End** button name the session in every END, the first session's included, so an END of an earlier session that arrives after a later one has started (a redelivery, for example) is ignored.

The meeting remains **Done** between the click and the moment the Virtual Participant starts capturing. If the launch fails, or the Virtual Participant cannot get into the meeting (it is not admitted, or the meeting has ended on the platform), the LMA meeting is not reopened, and a transcript deletion it had scheduled still runs at its time. If that deletion runs after the click but before the session starts capturing, the meeting is not reopened either: the relaunched Virtual Participant is ended, with the reason on its status line, and no transcript segment is written for a meeting whose transcript has been deleted.

#### One transcript timeline

Transcript times are seconds from the start of capture, and every session's own clock starts at 0. A rejoined session's segments would therefore start again at 0 and interleave with the earlier ones. Rejoin works out where the new session starts on the meeting's timeline. It takes the latest of three times: the latest end time of anything already in the transcript (speech, chat messages and meeting assistant answers), the meeting's recorded duration (`TotalConversationDurationMillis`), and the start of the previous session. It rounds that up to a whole second and adds one second. A meeting with nothing on its timeline yet starts the new session at 0. The Virtual Participant adds that offset to the start and end time of every segment it sends, and to the time of every key frame, so the new session follows the earlier ones. Inside the container everything keeps its own clock starting at 0, as in any meeting; the offset is applied only to what is sent.

The segment ids of a later session are prefixed with the session (`s2-…`, `s3-…`), because the ids the speech engines give restart with each run, and a repeated id would replace a segment of an earlier session.

The gap between the sessions in real time is not shown on the timeline: the new session starts at most two seconds after the earlier one's last segment.

#### Consent on a rejoined meeting

The consent record belongs to the meeting, so it carries over: the mode and rule, the notices already posted, the replies and the evidence. The rejoined Virtual Participant starts consent with the same choice, which leaves the record as it is, posts the notice again in the meeting chat, and records that notice on the same record beside the earlier ones. Replies to it are recorded on the same record too. See [Meeting consent](meeting-consent.md).

#### Recordings and playback

Each session is recorded in files of its own, which start at 0:00. The meeting record keeps the links of every session's files (`RecordingUrls` and `VideoRecordingUrls`, oldest first) with the session of each beside them (`RecordingUrlSessions` and `VideoRecordingUrlSessions`), and lists where each later session starts on the transcript timeline (`Sessions`, written when the session's START reopens the meeting). `RecordingUrl` and `VideoRecordingUrl` name the latest session's files. Deleting the meeting deletes every file these links name, with the video segments kept under the meeting's ID.

The meeting page's player plays one session's recording at a time, at that session's place on the transcript timeline: playing from a transcript row plays the recording of the row's session from the right point, the row being heard is highlighted, a session's recording plays on into the next session's when it ends, and a selector chooses a session. The **Details** tab lists each session's recordings. See [A meeting continued in more than one session](web-ui-guide.md#a-meeting-continued-in-more-than-one-session).

#### Limitations of rejoin

- **Meetings recorded before rejoin.** A meeting recorded by a release without rejoin keeps only its latest recording link. If it is continued after an upgrade, its first session's recording link is replaced by the continued session's, so the meeting page plays the continued session only. The Virtual Participant's first-session audio and video files stay in the recordings bucket, and deleting the meeting does not delete them, because it finds a Virtual Participant's files only through the links on the meeting record; delete them from the bucket by hand if needed. An audio recording named after the meeting's ID, as the streaming transcriber names its files, is deleted with the meeting.
- **An earlier session's summary.** If the earlier session's summary is still being generated when the rejoined session starts, it is shown on the meeting page when it arrives, until the rejoined session ends and the summary over the whole meeting replaces it. It does not delete or schedule the deletion of the transcript (see [Transcript deletion](transcript-deletion.md)).
- **Voice labels.** With speaker separation on, the speech engine numbers the voices it hears afresh in each session (`spk_0`, `spk_1`, …), and a name given to a voice on the meeting page applies to that label throughout the meeting. A voice named in one session can therefore carry its name onto a different person's voice in the next; check the names after a rejoin. Rows named from the meeting platform's roster are not affected.
- **Retention.** A rejoined meeting keeps the expiry it was created with, which is also when it leaves the meeting list.
- **Browser profile.** When an Admin rejoins someone else's Virtual Participant that was started immediately (not scheduled), the launch has no owner's browser profile and joins as a guest.
- **Join again from the CLI.** The `lma` CLI rejoins (`lma vp rejoin`) but has no join-again command; use the Virtual Participant page, or the `joinAgainVirtualParticipant` mutation.

## Manual Action Required (CAPTCHA, 2FA, SSO)

When the VP can't proceed without a human (Zoom 2FA passcode, CAPTCHA, SSO redirect, an unknown consent dialog the auto-dismiss handler can't classify), it sets status to `MANUAL_ACTION_REQUIRED` and surfaces:

- A persistent **Flashbar alert** at the top of the LMA UI with the action type and a link to the meeting detail page.
- An **action banner** on the Virtual Participant detail page above the live VNC viewer.
- A **browser notification + audio chime** if you've granted notification permission, so you can be tabbed-away or in another window.

Open the live VNC viewer for the affected VP, complete the challenge (type the passcode, solve the CAPTCHA, sign in via SSO, click the consent button — whatever the banner says), and the VP picks up automatically. The default timeout is 3 minutes; if no human response arrives, the VP fails the meeting cleanly.

The banner is dismissible — dismissed alerts are remembered in `localStorage` (per VP id) so the banner doesn't reappear on every page refresh after you've dealt with it.

Being removed from the meeting, or the meeting ending, is never a manual action: a dialog that says so ends the meeting as that exit. Once the VP's meeting has ended, or its end-of-meeting work has begun, the dialog watchdog stops reading dialogs, so nothing during the VP's teardown sets `MANUAL_ACTION_REQUIRED`.

## AI-driven self-healing

Every platform handler (Zoom, Teams, Webex, Chime, Google Meet) wraps its hard-coded CSS selectors in an AI fallback resolver. When a primary selector misses (because the meeting platform shipped a UI change), the resolver asks Claude (Bedrock, vision-capable) to find the right element by reading a compact DOM summary plus a screenshot of the current page. Successful resolutions are cached in a shared `DomSelectorCache` DynamoDB table (30-day TTL on `lastUsedAt`) so the cost is paid only once per platform UI change.

The same resolver classifies unknown popup dialogs:
- `CONSENT` / `RECORDING_NOTICE` → auto-clicked by the VP. It never clicks a button that would join without meeting audio (for example Teams' "Continue without audio or video"). It escalates a camera/microphone dialog to `MANUAL_ACTION_REQUIRED` when it has no safe button to click (no button, a button that would join without audio or has no label, or a failed click). Any other notice without a usable button is left alone unless the model says a human is needed, as before.
  - On a camera/microphone dialog, the manual-action message tells you not to choose "Continue without audio or video": the VP would stay in the meeting but capture no audio, so there would be no transcript and no recording. The VP grants camera and microphone to the meeting sites at launch, so this dialog normally does not appear.
- `CAPTCHA` / `LOGIN_REQUIRED` / `SSO_REDIRECT` / `BLOCKED` → escalated to `MANUAL_ACTION_REQUIRED` (see above) so a human can solve it via the live VNC viewer.

Disable the AI fallback by setting `BedrockDomResolverModelId` to an empty string at deploy time — the VP reverts to hardcoded-selector-only behavior.

For full details on the AI resolver and its interaction with the Zoom sign-in flow, see [Zoom Sign-in & Join Reliability](zoom-credentials-and-join-reliability.md).

## Zoom Sign-in

LMA can sign the VP in to Zoom using **per-user stored credentials** before navigating to the meeting URL. A signed-in session joins far more reliably ("We detected you may be a bot…" guest blocks become rare) and allows the VP to join meetings that disallow guests.

- Each user adds their own credentials via the **Zoom account** card in the Create Virtual Participant modal. Credentials live in AWS Secrets Manager keyed by Cognito sub, and the plaintext password is never returned to the React UI.
- The VP container reads the secret at runtime; it is never put on the task definition or in the Step Functions execution input.
- The sign-in flow is **AI-driven** end-to-end. After submitting the username, Claude inspects each subsequent page (password entry, OTP, passkey-binding upsell, phone-binding upsell, dashboard, etc.) and decides whether to fill, skip, click-through, wait, or escalate — so it tolerates Zoom's frequent post-login interstitials without code changes.
- **2FA / CAPTCHA / SSO challenges** that need human input fall through to `MANUAL_ACTION_REQUIRED` (see above).
- **Per-user persistent Chromium profile** in S3 means cookies and "trusted device" markers survive across meetings — after the first manual sign-in, subsequent VPs reuse the session and sign in cleanly without re-prompting.

For setup, caveats, and the full join-reliability stack, see [Zoom Sign-in & Join Reliability](zoom-credentials-and-join-reliability.md).

## Meeting Scheduling

Enter a future meeting time to schedule the VP to join a meeting later. The scheduling interface supports:

- Setting a specific date and time for the VP to join
- Starting a scheduled meeting immediately
- Stopping an in-progress scheduled meeting
- Deleting a scheduled meeting before it starts
- Changing a scheduled meeting before it starts

### Changing a scheduled Virtual Participant

While a Virtual Participant is waiting for its scheduled launch, its owner and Admins see an **Edit** button on the **Launch settings** section of its page. It opens the Create Virtual Participant form's fields, filled in with the stored values: the meeting name, platform, meeting ID or link, meeting time, agenda, meeting preparation (labels, audience, meeting context and checklist; see [Meeting Context, Labels, Audience and Checklist](meeting-context-and-checklist.md); and the [summary profile](transcript-summarization.md#summary-profiles)), [live guidance](live-guidance.md), the [meeting playbook](meeting-playbooks.md), meeting consent, video recording and, for Zoom, the stored Zoom account choice. The meeting password field starts empty, and leaving it empty keeps the current password. The stored Zoom account used is always that of the user who scheduled the meeting, whoever makes the change.

Changes are accepted until 5 minutes before the meeting time, and a new meeting time must also be at least 5 minutes away. The check is made again when the change is saved: if the Virtual Participant has started launching in the meantime, the change is refused and it launches as it was scheduled.

A saved change moves the launch schedule: the scheduler rewrites the one EventBridge Scheduler schedule created for the Virtual Participant, so it launches once, at the new time and with the new settings. If the schedule cannot be moved (for example because it no longer exists), no new schedule is created, and the Virtual Participant's status line says that it will launch as it was scheduled before; cancel it and schedule a new one to use the new settings. The meeting password, the agenda, the meeting preparation and the meeting consent choice are read by the Virtual Participant when it starts, so changes to them apply even without moving the schedule, and a change to the password alone does not move it.

## Participant list

A meeting can carry a **participant list**: the names and email addresses of the people expected to attend, as an organizer enters them or as a calendar invite lists them. The list is set in four places:

- the **Participants** field of the Create Virtual Participant form, for a meeting started now or scheduled, and of **Join again**;
- the scheduled Virtual Participant's **Edit** form (see [Changing a scheduled Virtual Participant](#changing-a-scheduled-virtual-participant));
- the `participants` input of the `createVirtualParticipant`, `updateScheduledVirtualParticipant` and `joinAgainVirtualParticipant` GraphQL mutations, and the `participants` argument of the `schedule_meeting`, `start_meeting_now` and `update_scheduled_meeting` MCP tools, so an assistant that reads a calendar invite can pass its attendees (see the [MCP Tools Reference](mcp-tools-reference.md));
- the **Participants** section of the meeting page and of the Virtual Participant's page, where the meeting's owner or an Admin can add and remove people at any time: before the meeting, while it is in progress and after it has ended (`updateCallParticipants`). The section shows **Add participants** while the list is empty and **Edit** once it has people on it;
- the optional **Meeting to invite them to** of **Create user** on the User Management page, which adds the new user's address to the list (see [Inviting a new user to a meeting](user-management.md#inviting-a-new-user-to-a-meeting)).

The Virtual Participant stores the list on its own record and puts it on the meeting record when it creates the meeting, as it does with the meeting preparation.

### One list at a time

A Virtual Participant and the meeting it creates each have a copy of the list, and only one of them is in use at a time:

- **Until the meeting record exists** (the Virtual Participant is scheduled, launching or waiting to be admitted), its page shows and changes the list on the Virtual Participant. The Virtual Participant reads that list once when it starts and again just before it creates the meeting, so a change made while it is joining reaches the meeting. If that second read fails or takes longer than five seconds, the meeting is created with the list read at startup. The meeting record appears a few seconds after the Virtual Participant asks for it; once it does (the Virtual Participant waits up to a minute for it), the Virtual Participant reads its own list a last time and, if it changed since the read before the meeting was created and the meeting's list has not been changed since, puts it on the meeting. So a change saved in those seconds is not left on the Virtual Participant.
- **Once the meeting record exists**, the Virtual Participant's page shows and changes the meeting's list, the same one the meeting page shows, and says so. The Virtual Participant's own copy keeps the last list saved to it before the meeting existed and is no longer changed.

The server decides which copy to change: `updateCallParticipants` named by `VirtualParticipantId` (its owner or an Admin) changes the meeting's list and answers the meeting once the meeting exists with the Virtual Participant's owner, and changes the Virtual Participant's list and answers `null` before that. A meeting created while such a change is being saved is given the change too. Named by `CallId` it changes the meeting's list, as before. Meeting Sharing follows the meeting's list, so a person added on either page after the meeting has started is shared with straight away.

In the form fields, enter one person per line as `Name <email>` or as an email address on its own; a list pasted from a calendar invite, separated by semicolons, also works. The list is checked the same way wherever it is set:

- each entry needs a well-formed email address (the form that a user account can be created for); the name is optional, trimmed, and at most 200 characters;
- an address listed twice, compared ignoring case, is kept once, with the first non-empty name given for it;
- a meeting lists at most 100 people. A longer list is refused rather than cut short.

With **Meeting Sharing › Share meetings with their listed participants** on, which it is by default and in every configuration preset, listing someone shares the meeting with their address, read-only, from the time the meeting record exists, and taking them off the list removes that share; see [Sharing with the participant list](user-based-access-control.md#sharing-with-the-participant-list). A person with a Participant account then reads it on their **Shared meetings** page, and a User or Admin in their meetings list. With the setting off, listing someone does not share the meeting. Either way the owner can share and unshare by hand with **Share** on the meeting, or the `shareWith` argument of the MCP tools.

### Adding a person who has an LMA account

The editor of the **Participants** section, on the meeting page and the
Virtual Participant's page, has **Add a person with an LMA account** above the
list: type at least three characters of the start of the person's display
name, one of their short names or their email address, and choose them from
the suggestions, which show each account's display name and address. The
person is added at the end of the list as `Name <email>` (or the address alone
when the account has no display name, or its display name is not confirmed by
an Admin, since a name on the list counts in a match); **Save** saves the list
as usual. A person already on the list is shown but cannot be chosen again.

The search is the server's (`searchAccounts`), for Admins and Users, never for
a Participant; the editor that offers it is shown to the meeting's owner and
Admins. It answers at most 10 accounts, each with its display name, its address
and whether that name is confirmed (`nameConfirmed`), nothing else, matched at
the start of a name or address and ignoring case and spacing; it offers no way
to page through or list the users, only enabled accounts with a verified
address are found, and a User can search at most 200 times a day (UTC). The
names an account goes by in meetings, its display name and short names, count
for matching attendees in every meeting that lists its address, alongside the
name the list entry gives; see [The match is by display
name](meeting-consent.md#the-match-is-by-display-name). The user pool compares
its own `name` attribute case by case, so an account known only by that
attribute is found when the text is typed as the name is written, all in lower
case, or with each word capitalised ("McDonald" is not found by "mcd"); a
display name set in LMA is found in any case.

### Who has an LMA account

The **Participants** section of the meeting page, and of a Virtual Participant's page, lists each person with their name and email address. The meeting's owner and Admins also see, for each person, whether they have an LMA account: an Admin sees **No account** or the account's role, **Participant**, **User** or **Admin**; the owner, when they are a User, sees **No account** or **Has an account**. The account is matched by email address, ignoring case. The lookup is made by the server (`getMeetingParticipantAccounts`), which answers only that status and nothing else about the account. A lookup the user pool throttles is tried again a few times with a pause between; an address still throttled after that, or not reached within the 15 seconds one answer spends on lookups, shows **Could not be checked**, and the others are answered as usual. **Create accounts for participants without one** offers only the addresses shown as **No account**, so to retry one that could not be checked, open the page again (which reads the list again); if the server's own lookup is throttled when the accounts are created, it creates no account for that address and reports it as not checked. A user the meeting is shared with sees the list without the status, and cannot change it.

### Creating accounts for the people on the list

The meeting's owner or an Admin can choose **Create accounts for participants without one**. LMA then creates an account with the **Participant** role for each person on the list who has none, and Cognito sends each of them its invitation email with a temporary password. The [Participant](user-based-access-control.md#participant) role reads only the meetings shared with it, read-only, and captures nothing. Accounts that already exist are left exactly as they are. See [Participant accounts for a meeting](user-management.md#participant-accounts-for-a-meeting) for the limits that apply, including the email domain restriction and Cognito's daily email limit.

On a Virtual Participant's page, the list, the status and the button all use the list in use (see [One list at a time](#one-list-at-a-time)): the Virtual Participant's own before its meeting exists, so for a scheduled one the accounts can be made ahead of the meeting, and the meeting's from then on.

### Inviting the people on the list to consent

The meeting's owner can choose **Invite participants to consent**, in the same **Participants** section of the meeting page or of the Virtual Participant's page, whenever the list has people on it: before, during and after the meeting, and at any status of the Virtual Participant. It builds one email to everyone on the list, with one link to the meeting's consent page, to send from the owner's own mail client (**Open in mail app**) or to copy (**Copy text**); LMA does not send it. From the link, each person signs in to LMA and can consent in advance to the meeting's being recorded and transcribed, for that meeting or for the owner's meetings until a date, and withdraw it later on **My consents**. A person who signs in with an address that is not on the list is told so and can ask to be added: for a Virtual Participant that has not created its meeting yet, the request is kept on the Virtual Participant, which the people who can see it can read, and shown to its owner and Admins in the **Participants** section of its page as *Asked to be added*, until the person is on the list; once the meeting exists, it arrives as a notification on the meeting, which everyone who can see the meeting in LMA receives. See [Consent given in advance](meeting-consent.md#consent-given-in-advance).

In the meeting, the Virtual Participant still posts the notice. When it lists who is present, each attendee whose display name matches one person on the list with a consent given in advance that covers the meeting is counted as consented, the notice is followed by a line naming them (*"Consent given in advance is on record for …"*), and everyone else is asked as usual. An objection from anyone always stops capture, and a consent withdrawn during the meeting is treated as an objection. See [In the meeting](meeting-consent.md#in-the-meeting).

## Meeting Invitation Parsing

Paste a full meeting invitation into the input field and Bedrock AI automatically parses it to extract and auto-fill:

- Meeting platform
- Meeting URL
- Meeting ID
- Meeting password

This eliminates the need to manually copy individual fields from calendar invitations.

A ZoomGov link (`zoomgov.com`, `zoomgov.mil`) or a Teams GCC High or DoD link (`teams.microsoft.us`, `gov.teams.microsoft.us`, `dod.teams.microsoft.us`) is kept whole as the meeting ID, and is taken from the invitation text when the model returned only the meeting number, because the link's host is what tells the VP which cloud to join on. The create form also refuses a Zoom or Teams link entered under another platform, and says which platform to choose.

## VNC Preview

The VNC preview provides real-time browser viewing and remote control of the VP's Chrome window at 1920x1120 resolution. This feature is available on the meeting detail page and allows you to:

- See exactly what the VP sees in the meeting
- Interact with the VP's browser session remotely
- Troubleshoot joining issues in real time

### How a viewer is authorized

Opening the viewer takes two steps, both of which happen automatically in the UI, and rests
on a third control at the load balancer.

**1. A token for the connection.** Before it opens the WebSocket, the viewer calls a
GraphQL mutation to mint a token for the specific Virtual Participant it is about to
watch. The resolver looks the VP up in DynamoDB and mints only for the VP's owner, a
user it has been shared with, or a member of the `Admin` group. Anyone else is refused
with the same message whether or not the VP exists; only an Admin is told that an id
names no VP. Which mutation it calls depends on the launch type:

| Launch type | Mutation | Transport |
|---|---|---|
| `MICROVM` | `createMicrovmVncToken(vpId)` | Port-scoped auth token passed as a WebSocket subprotocol to the MicroVM's own endpoint |
| `EC2` / `FARGATE` | `createVncEdgeToken(vpId)` | Token passed as the `token` query parameter on `wss://<web UI domain>/vnc/<vpId>` |

For the ECS launch types the token is `base64url(payload).base64url(HMAC-SHA256(payload))`.
The payload names the `vpId`, the `/vnc/<vpId>` path, the target port, and an expiry a few
minutes out. A Lambda@Edge viewer-request function on the CloudFront `/vnc/*` behavior
recomputes the MAC and forwards the request only when the signature matches, the expiry is
inside the permitted window, and both the `vpId` and the path in the payload equal the ones
in the request. The signing key is generated per deployment into AWS Secrets Manager and
read only by the minting resolver and the edge function; the edge function fetches it once
per cold start from the stack's home region (Lambda@Edge takes no environment variables and
supports no layers, so the secret ARN and region are substituted into its source at deploy
time) and refuses the request if it cannot read it. Both mutations mint on demand per viewer
session, so the viewer's existing auto-reconnect simply mints again.

**The meeting's consent.** Both resolvers also read the consent record of the VP's
meeting. Once that meeting's consent has started, in Notify or Opt-in mode, they mint a
token only while the record allows recording and transcription (its `CaptureAllowed`). In
an Opt-in meeting, the live view therefore opens once everyone present has consented, and
while capture is withheld the viewer shows *The live view opens once the meeting's consent
allows recording and transcription*. This applies to the owner, the users the VP is shared
with and Admins alike. A VP that is still joining, or whose meeting's consent has not
started, can be watched, so a join that needs help can still be seen.

The VP applies the same rule at its own VNC server. From the moment it is in the meeting,
while capture is withheld, it disconnects every viewer and refuses new connections, with
x11vnc's remote control (`deny`, then `disconnect:all`); once capture is allowed it admits
viewers again (`nodeny`). So a viewer connected during the join, or one holding a token
minted earlier, is disconnected when the meeting's consent starts, or when an objection or
a new participant withholds capture again, and cannot reconnect until capture is allowed.
Before the VP is in the meeting, including while it waits in a lobby, viewing is never held.
See [Meeting Consent](meeting-consent.md#opt-in).

This is one of three controls, not the whole of it. The edge function sees traffic that
arrives through this deployment's CloudFront distribution, which is what step 3 below
establishes for every route into a task; the credential in step 2 applies at the VNC server
itself.

**2. A credential for the VNC server.** On the ECS launch types the VP generates a
random VNC credential when it boots and publishes it on its own record; the
`createVncEdgeToken` response carries it back to the already-authorized viewer, which
supplies it to the server. The credential belongs to one task and is replaced on every
boot. Under `MICROVM` the VP runs as a pre-snapshot stack at image-build time, where
there is no per-meeting record to publish a credential to and any credential would be
captured in the snapshot and shared by every launch; there the framebuffer is bound to the
VM's loopback interface and the port-scoped auth token is the only route in.

**3. An origin-verify header on the load balancer.** The CloudFront distribution attaches a
per-deployment header value to every request it sends to the VNC load balancer, and the load
balancer forwards only requests carrying it — anything else gets a 403. This applies to both
routes into a task: the rule the AI stack creates for the shared target group, and the rule
each Virtual Participant creates for its own path at run time. The participant is given the
secret's ARN, not its value, and reads the value from Secrets Manager once when it starts, so
the value never appears in its task definition; if it cannot read the value it does not
create a routing rule at all, and the participant fails to start rather than being reachable
without the header.

The load balancer's security group additionally admits only CloudFront's
`com.amazonaws.global.cloudfront.origin-facing` managed prefix list. That is a useful coarse
filter, and it establishes that a request came from CloudFront. The header establishes the
narrower property: that it came through this deployment's own distribution.

**Where the viewer connects.** The Virtual Participant publishes its viewer's address on its
own record (`vncEndpoint`, with `vncPort` and `vncReady`), and `updateVirtualParticipant`
accepts those three fields only from backend roles with IAM credentials (an assumed-role
caller), which is how the Virtual Participant calls; a signed-in user, Admin or not, is refused them. The same holds for the
record's `CallId`, the ID of the meeting the Virtual Participant captures, which it makes
when it starts (from the meeting name and the time) and writes itself. The web UI also checks the
address before it mints a token. For the ECS launch types it connects to `/vnc/<vpId>` on the
web UI's own domain, and only when the published address has that path for the Virtual
Participant being viewed. The web UI's domain is the custom domain when
`WebAppCustomDomainName` is set and the distribution's domain otherwise; both names reach the
same distribution and its `/vnc/*` behavior. Under `MICROVM` it connects
only to a `wss://<id>.lambda-microvm.<region>.on.aws` endpoint in the stack's own Region. For
any other address the viewer shows that the live view is not available, and mints no token.

> **If you are upgrading, these take effect only after the Virtual Participant container
> image is rebuilt** — both are applied in code that runs inside the container:
>
> - The framebuffer's loopback binding (`entrypoint.sh`). Under `MICROVM` this runs at
>   image-build time, so it lands when the MicroVM snapshot is rebuilt; existing snapshots
>   keep the previous binding until then.
> - The origin-verify condition on the per-participant routing rule (`status-manager.ts`).
>
> Everything else in this section — the token check at the edge, the mutations (including
> `updateVirtualParticipant`'s check of who may write the viewer address), the web UI's check
> of the published address before it mints a token, and the load balancer's own rule and
> default response — is deployed by CloudFormation and applies as soon as the stack update
> completes (reload a web UI tab opened before the update).
>
> Virtual Participants that are already running when the stack updates keep the routing rule
> their task created; those rules are deleted when each participant's meeting ends, by the
> same cleanup that removes its target group, so they clear on their own as those meetings
> finish. A rule can outlive its task if that task ended without the cleanup running; a
> participant started afterwards on the rebuilt image replaces any rule it finds on its own
> path before creating its own, and a leftover rule for a participant that no longer exists
> can be deleted from the load balancer's listener by hand (its `VirtualParticipantId` tag
> names the participant it belonged to).

#### Known limitations

These are current trade-offs rather than oversights, recorded so they are visible when
planning changes to this path.

**The ECS token is a bearer credential in a URL.** Browsers cannot set headers on a
WebSocket handshake, so the token travels as the `token` query parameter, and the `/vnc/*`
behavior sets `ForwardedValues: QueryString: true`. It therefore appears in CloudFront
access logs and in browser history, and it is a bearer credential — valid for whoever
presents it, with nothing binding it to the browser it was minted for. Its few-minute
lifetime and the VNC server credential are what bound that. The MicroVM path avoids
carrying the token in the URL at all, by passing it as a WebSocket
subprotocol, which is the same trick applied to a different endpoint. The same approach
could in principle be used here, but websockify would have to be configured to accept and
ignore the extra subprotocol, and the edge function would have to read it from the
`Sec-WebSocket-Protocol` header instead of the query string; that has not been done.

**The edge function calls Secrets Manager cross-region on a cold start.** A viewer-request
trigger is capped at 5 seconds and 128 MB, and the signing key lives in one region while
the function runs replicated in whichever edge region is nearest the viewer. The call is
made once per container and cached for its lifetime, and the function refuses the request
if it cannot complete — so the failure mode is a viewer in a distant region intermittently
being unable to open the live view, not an unchecked request. Lambda@Edge cannot be
pre-warmed. Worth watching after a first deployment.

**Rotating the signing key requires a deliberate rollover.** The key is cached for the life
of each edge container with no TTL, and nothing rotates it on a schedule. Replacing the
secret's value therefore leaves already-warm replicas verifying against the previous key and
rejecting newly minted tokens, for as long as those containers live — an interval that is
not bounded by anything in the design. A rotation needs either a tolerated window of
failures or a change that lets the function hold more than one key.

**Rotating the origin-verify value is harder still, and needs a stack update.** Five places
hold it: the CloudFront origin's header and the load balancer's own rule, both resolved at
stack create/update; the in-memory copy each running task read when it started; the literal
baked into each per-participant rule already on the listener; and Secrets Manager itself,
which newly started tasks read live. Replacing the secret's value **without** a stack update
leaves running participants working while every newly started one becomes unviewable — its
rule carries the new value, the distribution still sends the old one, so requests fall
through to the load balancer's own rule and return a 503 from the shared target group, which
holds no targets. Doing it **with** a stack update inverts that: new participants work and
every already-running one becomes unviewable for the remainder of its meeting. Either way a
rotation requires a stack update and interrupts live viewing for an interval bounded only by
how long the longest running meeting lasts. There is no rotation schedule on this secret, or
on any secret in this solution. Live viewing is a diagnostic aid rather than part of the
capture path, so a rotation does not affect transcription or recording.

**The hop from CloudFront to the load balancer is not encrypted.** The `vnc-alb` origin is
configured `OriginProtocolPolicy: http-only`, so the origin-verify header, the access token
in the query string, the VNC server credential in the RFB handshake and the framebuffer
itself all travel in clear text between the CloudFront edge and an internet-facing load
balancer. HTTPS to this origin is not available: CloudFront requires a publicly trusted
certificate matching the origin's domain name, and one cannot be issued for an
`*.elb.amazonaws.com` name. Moving the load balancer behind a **CloudFront VPC origin** is
the change that removes this along with the public DNS name, and is the recommended
direction for this path.

### Opening the preview from the meeting assistant, and closing a failed session

The meeting assistant can open or close the VNC preview on a meeting page; it does so
through the `toggleVNCPreview` mutation, which the meeting page receives through the
`onVNCPreviewToggle` subscription. Both apply the rule the meeting page itself applies:
they are answered for the meeting's owner, the users it is shared with, members of the
`Admin` group, and backend roles with IAM credentials such as the meeting assistant.

When a Virtual Participant fails to join, its live browser stays available for up to 10
minutes so the failure can be inspected. The **Got it — close Virtual Participant
session** button closes it sooner, through the `acknowledgeVPFailure` mutation. The button
is shown to the Virtual Participant's owner and to members of the `Admin` group, the
callers the mutation accepts; anyone else it is shared with sees the session close on its
own.

## Launch Types

### MicroVM launch type (default)

`VPLaunchType=MICROVM` is the **default**. It runs each Virtual Participant inside an [AWS Lambda MicroVM](https://docs.aws.amazon.com/lambda/latest/dg/microvms.html) — a Firecracker VM resumed from a memory+disk snapshot — instead of an ECS task. It runs **the same container image** as the ECS launch types; only the surrounding infrastructure differs.

**Requirements and limits** (all imposed by the service, not by LMA):

| | |
|---|---|
| Architecture | **ARM64 only** |
| Regions | us-east-1, us-east-2, us-west-2, ap-northeast-1, eu-west-1 |
| Max meeting duration | **8 hours** (hard ceiling) |
| Connections per MicroVM | 8 (not adjustable) |

**What it changes:**

- **No ALB.** Each MicroVM returns its own HTTPS endpoint, so the VNC ALB, its target group, listener, security groups, CloudFront `/vnc/*` behavior and the Lambda@Edge auth function are not created at all. The viewer authenticates with a short-lived, port-scoped MicroVM auth token instead. This is why `MICROVM` also removes those resources from the AI stack.
- **No hosts to scale.** No EC2 ASG, no capacity provider, no SSM host patching. Billing is per meeting rather than per warm instance, and there is no `WAITING_FOR_CAPACITY` wait for a host to launch.
- **Faster startup.** The Firecracker snapshot is taken with Xvfb, x11vnc, websockify and PulseAudio already running, and the image-build `/validate` hook exercises a real Chromium so Lambda prefetches its snapshot pages. Measured on a live deployment: VNC ready in ~20-25s.
- **Config delivery.** ECS passes per-meeting values as `ContainerOverrides` environment variables. MicroVM image environment variables are baked into the image and shared by every MicroVM launched from it (and capped at 50), so the launcher stages the full configuration in the VP task registry and the `/run` hook payload carries only the VP id. The service caps `runHookPayload` at 4096 bytes, which three Cognito JWTs alone exceed.
- **Egress through your VPC.** A `AWS::Lambda::NetworkConnector` routes MicroVM outbound traffic through the private subnets, so the VP reaches meeting platforms from the same NAT gateway Elastic IP as an ECS task. This costs no hourly charge (NAT data processing applies, which the ECS launch types already pay) and keeps meeting-platform-visible behavior identical across launch types.

**Still requires a VPC.** The WebSocket transcriber mandates the VPC and its NAT gateways regardless of how the VP is hosted, so `MICROVM` does not remove the VPC stack — it removes the VP's ALB.

### EC2

EC2 launch type uses warm instances with cached Docker images. This provides 85-90% faster startup compared to cold Fargate launches, with the VP ready in approximately 30-60 seconds. The estimated cost is approximately $33/month for always-on instances.

EC2 is the recommended choice in regions where Lambda MicroVMs are not available and startup latency matters.

### Fargate

Fargate launch type is serverless and uses SOCI (Seekable OCI) for faster container image pulls, providing 40-60% faster startup than standard Fargate. The base cost is approximately $2/month, making it more economical for infrequent use. However, startup time is longer at 1-2 minutes.

## EC2 Instance Types

> Applies to `VPLaunchType=EC2` only. Fargate and MicroVM have no instances to size.

Each VP container is capped at 3500 MB (observed peak memory is ~1650 MB with Chromium + Simli + Nova Sonic; the cap leaves headroom). A full voice-assistant + Simli-avatar meeting draws ~1.35 vCPU steady-state and runs reliably on the default **`t3.medium`** (the CloakBrowser stack downscales the avatar to 256×256@15fps and disables the emulated GPU, which keeps the encode cheap). Pick a larger instance mainly for **more concurrent VPs per host** rather than for a single meeting's headroom — and ensure host memory accommodates your expected concurrent VPs plus ~600 MB for the OS / ECS agent:

**General Purpose:**
- `t3.medium` (default) -- 3867 MB host → 1 concurrent VP. The capacity-provider auto-scaler launches additional hosts when concurrent demand exceeds capacity, so users running one meeting at a time pay the baseline (~$30/month per host) and only scale up while multiple VPs are active.
- `t3.large` -- 7857 MB host → 3 concurrent VPs. Pick this if you regularly run 2-3 concurrent meetings and want fewer scale-outs.
- `t3.xlarge` -- 15.7 GB host → 6 concurrent VPs.

**Compute-Optimized (non-burstable; for higher concurrency or guaranteed sustained CPU):**
- `c5.large` (2 vCPU) -- a dedicated-CPU alternative to `t3.medium` for a single voice + avatar VP (no burstable credit limits)
- `c5.xlarge` (4 vCPU) -- multiple concurrent voice + avatar VPs per host
- `c5.2xlarge` -- heavier concurrency

**Memory-Optimized (for large meeting context):**
- `m5.large` / `m5.xlarge` -- when meeting context / model memory needs are higher

`t3` instances are burstable: a single voice + avatar VP fits the `t3.medium` baseline, but if you run **multiple concurrent** VPs per host (or very long meetings), prefer `c5.*` / `m5.*` for guaranteed sustained CPU.

## Auto-Scaling

> Applies to `VPLaunchType=EC2` only. Fargate scales per task, and MicroVM launches one Firecracker VM per meeting with no cluster to scale.

The VP cluster uses an **ECS capacity provider with managed scaling**:

- **`VPMinInstances`** (default `1`) -- Minimum warm hosts always running. Set to `0` to fully scale down when idle and pay only when a VP is requested (cold-start adds ~60-90s to the first VP).
- **`VPMaxInstances`** (default `10`) -- Hard ceiling on concurrent hosts. With the `t3.large` default each host fits 3 VPs, so 10 hosts × 3 VPs = 30 concurrent meetings.

When concurrent demand exceeds the current cluster's capacity, ECS automatically launches new hosts (`TargetCapacity=100`, step size 1-2, instance warmup 90s). The launching VP shows status `WAITING_FOR_CAPACITY` while the auto-scaler provisions a new host — typically 60-90 seconds — then transitions to `BOOTING`. Scale-down to `VPMinInstances` happens automatically when reservation drops.

`ManagedTerminationProtection` is enabled, so a host running an active VP will never be killed by scale-in until the VP exits.

## Meeting Video Recording

In addition to the audio recording, the Virtual Participant can capture the meeting **screen** (screen shares, slides, participant video, the platform UI) as an MP4. The VP records its own X11 display — the same browser view you see in the live VNC viewer — with FFmpeg, uploads 60-second segments to S3 as the meeting runs (so a container crash loses at most the last segment), and assembles a single seekable `.mp4` when the meeting ends.

**Enabling / disabling**

Three switches decide whether a Virtual Participant records the meeting's video, and the first one that says no wins:

1. **The deployment**: the `EnableVideoRecording` CloudFormation parameter (default `true`). With `false`, no Virtual Participant records video, whatever the setting below and the launch say; the WebSocket transcriber does not record screen video from streaming clients either. It is set when the stack is deployed or updated.
2. **The Configuration page**: **Meeting Recording › Record Virtual Participant meeting video** (`recording.recordVpMeetingVideo`, default **on**). With it off, no Virtual Participant records video, whatever its launch asked for: the **Record meeting video** toggle in the **Create Virtual Participant** form (and on the edit form of a scheduled Virtual Participant) is shown off and disabled, with a line saying why, and a launch that asks for video anyway (an MCP tool, the SDK or CLI, a scheduled launch saved earlier, or a request made without the form) records audio and transcript only. The configuration presets set it with **Record screen video from streaming clients**: on in Standard, Internal meetings and Customer account, off in Team-hosted and both Regulated presets (see [Configuration presets](configuration-guide.md#configuration-presets)).
3. **The launch**: the **Record meeting video** toggle (default **on**). With the setting on, turn it off to capture audio and transcript only for that meeting. Launches that do not specify a value (the `start_meeting_now` and `schedule_meeting` MCP tools, `lma vp create`) ask for video.

The setting is read twice. `createVirtualParticipant` reads it when the Virtual Participant is created, and the Virtual Participant reads it again, with `EnableVideoRecording`, when it starts; the second read decides. A scheduled Virtual Participant therefore follows the value saved when it starts, not when it was scheduled, and the setting applies to the ECS and MicroVM launch types alike. When the setting cannot be read, its default (on) applies; `EnableVideoRecording` applies in every case.

When a launch asked for video and does not get it, its record says why: `videoRecordingOffReason` is `configuration` (the setting is off) or `deployment` (`EnableVideoRecording` is `false`), and the **Launch settings** section of its page shows **Video (screen) recording** as off with the reason (for one still waiting for its scheduled start, as off unless the setting is on when it starts). `createVirtualParticipant` writes `configuration` when the setting is off at creation; the Virtual Participant writes the reason, or removes it, when it starts. The `start_meeting_now` and `schedule_meeting` MCP tools answer with `videoRecording: "off"` and a `videoRecordingNote` when the record they created names a reason; for `schedule_meeting`, the note says the setting saved when the Virtual Participant starts decides. A Virtual Participant that does not record video keeps no shared-screen key frames, and its consent notice has no video sentence (see [When video is recorded](meeting-consent.md#when-video-is-recorded)).

**Playback**: once the meeting ends and the video finishes uploading, a **Recording Video** player appears in the meeting detail view alongside the **Recording Audio** player. The URL is stored on the call record (`Call.VideoRecordingUrl`) and presigned with your Cognito credentials at playback time — the same mechanism as the audio recording.

**Storage & retention**: final videos are written to the recordings bucket under `lma-video-recordings/` and follow the same retention as audio (`AudioRecordingExpirationInDays`). In-progress segments under `lma-video-chunks/` are deleted as soon as the final `.mp4` is assembled; a 1-day S3 lifecycle rule reaps any chunks orphaned by a crash. Deleting the meeting deletes its video recording and any of its segments still in the bucket, as it does the audio recording. Expect roughly **30-50 MB per meeting** at the default 5 fps (vs. ~5 MB for audio-only).

**Resource cost**: capture runs at 5 fps with `libx264 -preset ultrafast` to keep CPU overhead low (~5-10%). This fits comfortably on the default `t3.medium` host for a typical VP; if you run many concurrent video-recording VPs per host, size the instance up. Tunable via the `VIDEO_FRAMERATE`, `VIDEO_RESOLUTION`, and `VIDEO_SEGMENT_DURATION` task-definition environment variables.

## Transcription Engine

A Virtual Participant is transcribed by Amazon Transcribe by default. Where the
[ASR MicroVM engine](microvm-asr.md) is deployed (`EnableMicrovmAsr=true`, the default,
in a Region with AWS Lambda MicroVMs), an admin can move Virtual Participants onto it;
a VP on that engine falls back to Amazon Transcribe when a MicroVM cannot be
acquired. On Amazon Transcribe, with a voice assistant
configured, the VP sends Amazon Transcribe one stream with two channels, with channel
identification on: the meeting's participants on the first channel and the assistant's
voice on the second, the same layout as Stream Audio/Video's tab and microphone. Participant
rows are on the `REMOTE` channel, named from the meeting roster, and only they are
checked for wake phrases and stop requests; the assistant's rows are on the `LOCAL`
channel under the VP's own name. A participant who talks over the assistant therefore
gets a line of their own, and the assistant can never wake or stop itself. A two-channel
stream is billed for its duration, the same as one mono stream. Without a voice
assistant the VP sends one mono stream of the meeting audio. The S3 audio recording is
always the mix of both, as is the video recording's audio track.

**Virtual Participant voice separation**, in the **Transcription Engine** section of
**Configuration ▸ Configuration** (admin only), is on every deployment. It asks for
per-voice labels, on either engine (on the on-demand engine, where its model bundle has
speaker identification), so several people behind one attendee tile (a conference room,
a shared screen playing a recording) come out as `Name (spk_0)`, `Name (spk_1)`, and each
voice corrects the roster name where the platform's speaker indicator lags. On by
default; a name that does not read as a room is still shown as one person, so an
ordinary attendee reads as their roster name. Clear it to name rows from the meeting
roster alone. See [Several people behind one attendee](#several-people-behind-one-attendee)
and [Cost of voice separation](#cost-of-voice-separation).

On a deployment with the ASR MicroVM engine the same section also shows the engine
choices:

- **Virtual Participants: engine** chooses the engine for every VP that starts after the
  change: Amazon Transcribe (the default) or the ASR MicroVM engine. On the MicroVM
  engine the VP acquires and releases its own MicroVM, and falls back to Amazon
  Transcribe when none can be acquired. The VP captures and records the meeting while
  the MicroVM launches and sends that audio to it when it connects; see
  [While the MicroVM starts](microvm-asr.md#while-the-microvm-starts).
- **The voice assistant is its own channel.** With the assistant enabled, its speech is
  transcribed from a second engine session on the same MicroVM and appears on the `LOCAL`
  channel under the VP's own name, never diarized, exactly as Stream Audio/Video separates the
  microphone from the tab. Meeting rows are named after the attendee the platform showed
  during them (see [How Speaker Names Are Assigned](#how-speaker-names-are-assigned)).
- **Pausing keeps the engine session.** The chat pause command stops feeding meeting audio
  but leaves both sessions up, so the resume command continues the same transcript. If the
  engine dies mid-meeting, Amazon Transcribe takes over for the rest of it.

See [MicroVM ASR](microvm-asr.md) for the engine itself.

## Chat Introduction Message

The VP posts a customizable introduction message in the meeting chat when it joins. This message informs meeting participants that the VP is present and recording. You can configure the message content to suit your organization's requirements and compliance policies.

An administrator sets it on the [Configuration page](configuration-guide.md), in the Virtual Participant section, as **Introduction message** (`virtual_participant.introMessage`), in the active configuration profile and without a stack update. A saved change applies to the next VP to start; a VP already in a meeting keeps the message it started with. A configuration profile carries the setting like any other, and none of the shipped presets sets it, so applying a preset leaves it as it is.

The VP posts the first of these that is set:

1. **Introduction message** on the Configuration page, when it holds text. Its shipped value is empty, and an empty or blank value counts as not set.
2. The `IntroMessage` CloudFormation parameter of the Virtual Participant stack (the task's `INTRO_MESSAGE` variable), when it has been changed from its default. `lma-main.yaml` does not pass this parameter, so on a deployment from the main template it is at its default, and the next step applies.
3. The built-in default: *"Hello. I am an AI Live Meeting Assistant (LMA). I was invited by {LMA_USER} to join this call. Type "LMA leave" in chat to remove me, or "LMA help" to see the other commands. If there is more than one LMA here, add my name: "LMA {LMA_HANDLE} leave". To learn more please visit: https://amazon.com/live-meeting-assistant."* The `IntroMessage` parameter's default is the same text.

So a deployment that saves nothing posts what it posted before the setting existed. A VP that cannot read the configuration when it starts posts the `IntroMessage` parameter's message, or the default.

Whichever message is posted, two placeholders in it are filled in when it is posted:

| Placeholder | Replaced by |
| --- | --- |
| `{LMA_USER}` | The name of the user who started the VP. For a user who signs in with an email address, that is the address, and it is posted in the meeting chat for everyone in the meeting to read; leave `{LMA_USER}` out of the message to keep it out of the chat. |
| `{LMA_HANDLE}` | The name to add after `LMA` to address this VP when there is more than one LMA in the meeting (see [More than one LMA in a meeting](#more-than-one-lma-in-a-meeting)), for example the first name or the part of the address before the `@`. |

Any other text in braces is posted as written. The setting accepts one line of at most 400 characters, counted before the placeholders are filled in; a line break is refused, because on Amazon Chime and Webex the VP types the message into the chat box, where a line break would send it early. The limit leaves room for the placeholders under the roughly 500 characters LMA takes Webex, Amazon Chime and Google Meet to accept in one chat message (the figure LMA uses for those platforms; Google Meet's has not been confirmed in a live meeting). Zoom and Microsoft Teams take longer messages. Keep `LMA leave` and `LMA help` in a customized message, or participants are not told how to remove the VP or list its commands.

## In-meeting Chat Commands

Anyone in the meeting can control the VP by typing one of these commands in the meeting chat, sent to everyone (see [Only messages sent to everyone](#only-messages-sent-to-everyone)). Commands work across Zoom, Microsoft Teams, Webex, Chime and Google Meet. Every command is addressed to `LMA` by name.

| Command (typed in chat) | What it does |
| --- | --- |
| `LMA leave`, `LMA end`, `LMA stop`, `LMA quit`, `LMA exit` | The VP says goodbye and leaves the meeting. |
| `Goodbye LMA`, `bye LMA` | Same as above. |
| `LMA pause` | Stops transcription and recording without leaving the meeting. The audio recording keeps the paused time as silence, so it stays in step with the transcript. |
| `LMA start` | Resumes a paused session. |
| `LMA mute` | Silences the voice assistant at once, and keeps it silent — a wake phrase does not bring it back — until `LMA unmute`. Transcription carries on. Also `LMA quiet`, `LMA be quiet`, `LMA silence`, `LMA stop talking`, `LMA hush`. Needs a voice assistant; see [Muting the Assistant from Chat](voice-assistant.md#muting-the-assistant-from-chat). |
| `LMA unmute` | Brings a muted voice assistant back (also after a spoken "Hey Alex, stop"). Also `LMA resume`, `LMA speak`. This does not resume a paused transcript; that is `LMA start`, and the reply says so while the transcript is paused. |
| `LMA help` | The VP posts the list of chat commands in the meeting chat. |
| `LMA ask <question>`, `@LMA <question>`, `LMA <question>?` | The meeting assistant answers the question in the meeting chat, using the meeting's transcript. See [Asking the Meeting Assistant from Chat](#asking-the-meeting-assistant-from-chat). |
| `I consent`, `LMA consent` / `I object`, `LMA no consent` | In a meeting whose consent mode is Notify or Opt-in, a reply to the consent notice. See [Meeting Consent](#meeting-consent). |

When a Nova Sonic voice assistant is configured, the assistant-mode commands (`LMA translate`, `LMA translate <language>`, `LMA assist`, `LMA listen`, `LMA always`, `LMA wake`) also work, and `LMA help` lists them, along with the spoken forms: the wake phrase plus a mode ("Hey Alex, switch to translator mode") and "stop translating", which leaves translator mode and needs no wake phrase; see [Changing Mode During a Meeting](voice-assistant.md#changing-mode-during-a-meeting). With no voice assistant, or with ElevenLabs, which cannot change mode during a meeting, `LMA help` leaves them out. `LMA mute` and `LMA unmute` work with either provider and are listed whenever a voice assistant is running.

Every command is answered in the chat, including one that changed nothing ("the voice assistant is already muted"), so nobody is left retyping a command into silence. Note that `LMA stop` on its own is a dismissal and removes the VP from the meeting; to silence only the voice assistant, type `LMA mute` (or `LMA stop talking`).

Notes:

- Every command requires the literal token `LMA` in the message. For the dismissal commands that means bare words like `END` or `LEAVE` are ignored so that prose like *"the meeting will end at 3pm"* or *"I'll leave at 3"* never trips a false dismissal. The `LMA` and verb tokens are matched case-insensitively and word-bounded (so `endless` or `ENDPOINT` don't match either).
- When the chat platform exposes the sender name (Zoom, Chime, Webex, Google Meet, and the Teams browser join on Teams' anonymous light-meetings client), the goodbye message acknowledges who asked the VP to leave: *"Thanks Alice — I'll head out now."*
- The default introduction message tells participants to type `LMA leave` to dismiss the bot and `LMA help` to see the other commands, and the name to add when there is more than one LMA in the meeting (see [More than one LMA in a meeting](#more-than-one-lma-in-a-meeting)). Customize it with **Introduction message** on the Configuration page (see [Chat Introduction Message](#chat-introduction-message), which also gives the order in which it, the `IntroMessage` parameter and the default are used); a customized message is used as it is, on every platform, the Teams browser join included. In it, `{LMA_USER}` is replaced by the name of the user who started the VP, and `{LMA_HANDLE}` by the name to add after `LMA` to address this VP.
- While `LMA pause` is in effect, the meeting's page in LMA shows a warning above its tabs that transcription is paused, since when, by whom when the chat shows the sender (Zoom, Chime, Webex and Google Meet, the Zoom and Teams SDK joins, and the Teams browser join on Teams' anonymous light-meetings client), and that `LMA start` in the meeting chat resumes it; see [Web UI Guide › Meeting header](web-ui-guide.md#meeting-header). The VP records each pause and resume on the meeting record as it answers the command; if that write is lost, the command still takes effect and only the warning is missing. Consent withholding capture has its own warning and is not shown as a pause.
- `LMA pause`, `LMA start` and `LMA help` must be the whole chat message: the `LMA` addressee (or `@LMA`, before or after the command) plus the command word, matched case-insensitively with punctuation ignored, so *"@LMA, pause!"* and *"start LMA"* count as the command. A bare `PAUSE` or `START` without the addressee is ordinary chat, as is a message that merely contains the command — *"LMA PAUSED"*, *"please LMA pause now"*, or an introduction message that explains the commands.
- The help reply is posted as one to four single-line chat messages, listing each command in one canonical form: the general commands, then the voice-assistant modes and the mute commands when a voice assistant is running. How to address this VP by name is added only while the VP knows of another LMA VP in the meeting, since in a meeting with one VP that line is only more chat. It is answered whether or not transcription is paused. Apart from the help reply, the VP posts its introduction and the "started" status when it joins, the answer to each command, consent notices, and its goodbye; it does not post what the voice assistant says.
- On the Zoom browser join the VP reads the chat from Zoom's chat panel, which Zoom closes by itself, for one when someone starts sharing their screen. The VP reopens the panel within a few seconds whenever Zoom's toolbar shows it closed, and then reads the messages sent while it was closed; a command typed while the panel was closed is therefore acted on a few seconds late rather than missed. It reads the messages already in the panel when it starts listening as sent before it joined and does not act on them, which matters on a meeting whose chat continues in a Team Chat group chat (*Meeting Group Chat*), where the panel can hold messages from earlier occurrences of the meeting.
- On the Teams browser join the VP reads and posts the chat through Teams' chat pane, which shares the side rail with the People and View panes. On the anonymous light-meetings client the toolbar has no chat button, and the toolbar's **More** menu has no chat item (its items are settings and toggles such as **Show chat bubbles**), so a chat pane that closes cannot be reopened from the toolbar. Live VPs once saw opening the People pane take the chat's place for the rest of the meeting; in live meetings on 2026-11-15 the chat stayed on screen while the People pane was open and after it closed, over about 14 openings. So the VP opens the People pane only briefly, at most once a minute, to read the participant list for meeting consent and for a participant-list evidence screenshot, and every time it closes it checks that the chat is still there: if it is not, the VP tries once to bring it back, and if that fails it does not open the People pane again in that meeting (see [Meeting consent › Who is present](meeting-consent.md#who-is-present)). It never opens the **More** menu, and clicks a toolbar chat button only on a client that has one. If the chat pane is closed from the meeting anyway, the VP logs that once and does not reopen it: until someone opens it again, chat messages are not read, and posts are reported as not posted, so the consent flow keeps posting its notice and does not record it as posted. Messages sent while the pane was closed are read once it is open again, so a command typed meanwhile is acted on late rather than missed. Posts, the consent screenshots and the VP's periodic check of the chat pane take turns, so a screenshot never shows a half-typed message. A message counts as posted only when the compose box held it before it was submitted: an empty compose box is not submitted, and the message is reported as not posted. The anonymous light-meetings client is the exception: its compose box reads back empty even after a pasted message has landed in it (observed in a live meeting, where the messages were posted), so there a pasted message is not typed again, and one whose compose box reads empty is submitted. On that client the VP therefore cannot confirm that a message was posted: it reports a batch as posted unless Teams shows a message as failed to send or shows the chat as turned off. Once Teams shows *"Chat is turned off for this meeting"* in place of the compose box, which it did 20 to 27 seconds after the VP was admitted in live meetings on 2026-11-14 (in six live runs on 2026-11-15 the chat stayed open throughout), the VP posts nothing more, chat commands cannot be relied on, and the VP is removed from the meeting's participant list or ended from LMA instead (see [Meeting consent › When Teams turns the chat off](meeting-consent.md#when-teams-turns-the-chat-off)). The VP types keystrokes and presses Enter only in the compose box when it has the focus. It does not press Teams' **Retry** on a message that failed to send, since the caller posts again; a post that Teams shows as failed, or that stays in the compose box, is reported as not posted (the consent flow then posts its notice again; see [Meeting consent](meeting-consent.md#notify)). A **Retry** button seen right after a post counts only if it is still there five seconds later: on the anonymous light-meetings client one showed after every post in a live meeting, while every message reached the chat, and was gone again before the next post. On the anonymous light-meetings client the VP also leaves the meeting's view as Teams sets it, rather than opening the View panel to choose speaker view, because that panel takes the chat's place too.

### Only messages sent to everyone

The VP acts only on chat messages sent to everyone in the meeting. A message
sent privately to the VP, or to anyone else, is not read for a chat command, a
question for the meeting assistant or a consent reply: `LMA leave` sent
privately does not remove the VP, `LMA pause` does not pause it, `LMA ask ...`
is not answered, and *"LMA, I consent"* or *"I object"* is neither recorded nor
counted. The VP posts nothing in reply, so the meeting does not learn that a
private message was sent. Send commands, questions and consent replies to
everyone.

Where the VP cannot read who a message was sent to, it treats it as private,
as the transcript does (see [Meeting Chat in the Transcript](#meeting-chat-in-the-transcript)):

- **Zoom (browser join).** The recipient is read from the message's label,
  *"<sender> to Everyone: ..."*. A message to *Everyone* or, on a meeting whose
  chat continues in a Team Chat group chat, to *Meeting Group Chat* is acted
  on; one to *You*, to a participant, or marked *(Direct Message)* or
  *(Privately)* is not. The VP reads English labels only: where Zoom shows its
  chat in another language the recipient cannot be read, and no chat command,
  question or consent reply is acted on in that meeting. Such a label shows no
  sender either, so a typed consent there was already not recorded (a consent
  reply needs a sender; see
  [Meeting consent › Replies in the chat](meeting-consent.md#replies-in-the-chat));
  objections said aloud, the meeting page's Consent section and leaving the VP
  from LMA still work.
- **Zoom (Meeting SDK join).** A message the SDK addresses to everyone
  (receiver 0, *Everyone*) is acted on; one to a participant, or one whose
  payload names no receiver, is not.
- **Webex.** A message the chat panel marks as private (*Privately*, *Private
  message*) is not acted on. The panel does not reliably mark private
  messages, so an unmarked one is acted on as before; the marks have not been
  confirmed in a live meeting.
- **Microsoft Teams, Google Meet and Amazon Chime.** Their meeting chats have
  no private messages, so every message is read.

With the stack's `LogLevel` at `DEBUG`, each such message is logged as
`[chat-addressing] not acted on, not sent to everyone (direct)` (or
`(recipient-unknown)`), and on Zoom its `[meeting-chat]` line (see below) has
`outcome=direct` or `outcome=recipient-unknown`, a command included. Neither
line holds the message text or the sender's name.

### More than one LMA in a meeting

When two or more people each invite their LMA Virtual Participant to the same meeting, `LMA leave` is addressed to all of them. So each VP acts on a chat command, a question, or a consent reply addressed to LMA only when it is addressed to that VP by name, or when it is the only LMA VP it knows to be in the meeting:

- **By name.** A VP's display name is the **Display name** setting in the Virtual Participant section of the [Configuration page](configuration-guide.md), with `{LMA_USER}` replaced by the name of the user who started the VP: `LMA - {LMA_USER}` by default, which gives `LMA - <user>` on every platform. An administrator can change it there, in the active profile, without a stack update; the change applies to the next VP to start. The setting accepts only letters, digits, spaces, the characters `- ' . _ @` and `{LMA_USER}`, and must start with a letter or digit, because Microsoft Teams accepts only those characters in a guest's name; on Teams, a character of the filled-in user name that Teams does not accept (an accent, a comma) loses its accent or is left out. A profile that saved the earlier default, `LMA ({LMA_USER})`, keeps it and its VPs still start under it, shown as `LMA - <user>` on Teams; its Virtual Participant section can be saved again once the name is changed to one the setting accepts. Keep `LMA` as its first word and keep `{LMA_USER}` in it, for the reasons below. Typing or mentioning that name addresses the VP: *"@LMA - Bob Strahan leave"*, *"LMA - strahanr@example.com summarize the meeting"*. So does `LMA` followed by the part after `LMA -` (or the part in parentheses, for a name such as `LMA (Bob Strahan)`), or its first word (the user's first name, or the part of an email address before the `@`): *"LMA Bob leave"*, *"@LMA strahanr help"*, *"LMA (Bob) what was decided?"*. The rest of the message is then read as if it had been typed after a bare `LMA`, so every command, `LMA ask`, the bare question form and `LMA consent` work the same way. A first word that is itself a command or a question word (a user called "Help Desk") is not used as a short name; the whole name still works. When several VPs could match, the longest name wins, so with VPs for Bob Strahan and Bob Smith in one meeting *"LMA Bob Smith leave"* reaches only Bob Smith's.
- **A short name two VPs share.** With those two VPs, *"LMA Bob leave"* and *"LMA (Bob) leave"* could mean either, so neither acts on them. Each VP's introduction and help reply then give its whole name in parentheses instead, *"LMA (Bob Strahan) leave"*, which reaches only that VP. Two VPs with the same display name cannot be told apart at all.
- **The bare `LMA`.** `LMA leave`, `@LMA help` and the like are acted on as before when the VP knows of no other LMA VP in the meeting. When it knows of one or more, it does nothing with them — it does not post the help either — since it cannot tell which VP was meant.
- **Another VP's name.** A message addressed to another VP by its name, its short name, or any name in parentheses after `LMA` that is not this VP's is left to that VP.
- **Not addressed to LMA.** A consent reply that does not name LMA (*"I agree"*) is read by every VP, as before, and ordinary chat is unaffected.

The introduction message and the help reply say which name to add. A VP knows another one is in the meeting from a display name whose first word is `LMA`: a chat sender (every VP posts its introduction when it joins), a name the platform shows as speaking, a Google Meet participant tile, or the call's participant list on the Teams Azure Communication Services join, which also shows when one has left. On the other joins, a VP is taken to have left when it posts its exit message (this deployment's, or the default *"Live Meeting Assistant has left the room."*, or the *"Thanks <name> — I'll head out now."* it posts to whoever asked it to leave), or when it has not been seen for 10 minutes. Each chat message it posts, each time the platform shows it as speaking, and on Google Meet its tile (read every second) count as seeing it. So a VP that was removed from the meeting or stopped without posting its exit message stops counting after at most 10 minutes, and the bare `LMA` is answered again. The cost is on the Zoom and Teams browser joins, where a VP with no voice assistant that stays quiet in the chat is seen only once, when it posts its introduction: 10 minutes later it is no longer counted, and both VPs answer a bare `LMA` again, as they would without this feature. Address VPs by name to avoid that. A VP that has not yet appeared in any of these ways is not counted, so a VP that joins after another may answer a bare `LMA` until it has seen the first one; address VPs by name when there are several. A VP whose display name does not start with `LMA` (a customized display name) cannot be told from a person by its name. Messages from another LMA VP are never acted on. On Microsoft Teams a mention shows only the mentioned name, without the `@`; both forms work, as does Zoom's `@` mention.

### Asking the Meeting Assistant from Chat

`LMA ask <question>` (also `@LMA ask <question>`, `LMA, ask: <question>`) sends the question to the deployment's Strands meeting assistant — the same agent the LMA meeting page's assistant and the voice assistant's lookups use — with the meeting's transcript as context, and posts the answer in the meeting chat. `@LMA <question>` works too when the text after `@LMA` is not one of the other commands, so `@LMA help` is still help and `@LMA translate` still changes mode. A message that starts with `LMA` and is not one of the other commands is a question too when it reads as one: it ends with a question mark, or its first word is one of *what*, *whats* (*what's*), *who*, *whos* (*who's*), *whom*, *whose*, *when*, *where*, *why*, *how*, *which*, *summarize*, *summarise*, *recap*, *explain*, *list* or *tell*. That is the whole list: a message starting with any other word needs the question mark (or `LMA ask`). So *"LMA what was just discussed?"* is answered like *"LMA ask what was just discussed?"*, while *"LMA is great"* is ordinary chat and *"LMA help?"* is still help.

- **Availability.** It needs a Strands meeting assistant (**MeetingAssistService** set to one of the `STRANDS_BEDROCK` options); it does not need a voice assistant. `LMA help` lists `LMA ask` only when one is configured. Without one, an explicit `LMA ask` is answered with a note saying so, and `@LMA` and `LMA <question>?` messages are ignored. **For operators:** on a Strands deployment any participant, including a guest, can ask, and each question is a meeting-assistant (Bedrock) request billed like any other. **Meeting Assistant › Participant use: who may ask** (`meeting_assist.inMeetingRequesters`) turns chat questions off: unless it is **Anyone** (the default), an explicit `LMA ask` is answered with a line saying that questions in the chat are not answered here, without a model call, `@LMA` and `LMA <question>?` messages are ignored, and the VP does not start its voice assistant. The VP cannot tell the meeting's owner from a guest, so **Owner only** answers no chat question either; see [Who may ask](meeting-assistant.md#who-may-ask).
- **What the agent can use.** A chat question is an [in-meeting request](meeting-assistant.md#participant-use), answered as **Meeting Assistant › Participant use** on the Configuration page (`meeting_assist.inMeetingRequestTools`) allows; a change applies within about five minutes to questions asked after that.
  - **Current meeting only** (`current_meeting_only`, the default). The answer comes from the current meeting alone: its transcript, the messages typed in its chat, its [agenda](meeting-agenda.md) and what was shown on its [shared screen](meeting-video.md) (each frame's title and text). No other tool is offered — no web search, document knowledge base, past meetings, MCP servers, or VNC and browser controls. Anyone in the meeting, including a guest, can therefore ask about the agenda of the meeting they are in (`LMA ask what's left on the agenda?`); ask through the LMA meeting page for answers that use the other tools. The meeting's [context and checklist](meeting-context-and-checklist.md#requests-made-in-the-meeting) are not available to a question typed in the meeting chat unless an Admin allows it.
  - **Unrestricted** (`unrestricted`). Every chat question is offered every tool the meeting page's assistant has — web search (where configured), the document knowledge base, the owner's past meetings, MCP servers and the VNC and browser controls — acting for the VP's LMA user, whoever asked. A chat sender is known to the VP only by the display name the meeting shows, so every sender is treated alike. Choose it only where everyone who can join the meeting may read what those tools return, since the answer is posted for the whole meeting.
  - **Selected tools** (`selected`). The current meeting, plus the groups of tools switched on in the Meeting Assistant section one at a time: web search, the document knowledge base, the owner's past meetings, MCP servers, and the VNC and browser controls. See [Participant use](meeting-assistant.md#participant-use).

  The same setting applies to requests spoken to the [voice assistant](voice-assistant.md#what-the-voice-assistant-can-look-up) and with the wake phrase; the meeting page's own assistant is offered every tool, except one that **Meeting Assistant › Web search** or **MCP servers** turns off for every request. **For operators:** whatever the choice, an answer can draw on anything in the meeting's transcript and chat so far — including what was said before the person asking joined — and is posted where everyone in the meeting can read it.
- **How answers are posted.** The answer is reduced to plain text on a single line, starting `Live Meeting Assistant:`. Markdown is removed; a link is shown as its text followed by its full address in parentheses, and a bare address is left whole, so it can be followed from the chat. Long answers are split at sentence ends into at most three messages, numbered `(1/3)`, `(2/3)`, ..., and the rest is cut with an ellipsis. LMA keeps each message to 1,000 characters on Zoom and Teams, 500 on Webex and Chime, which post by typing, and 500 on Google Meet; these are LMA's own conservative limits, not the platforms' maximums.
- **Limits.** Each participant may ask once every 20 seconds (told once if they ask sooner), questions over 500 characters are declined, and one question is answered at a time. Where the sender is not visible (a Teams browser join message whose sender the VP could not read), those messages share one 20-second limit. Answers usually take a few seconds and can take longer when the agent searches; other commands are not held up meanwhile. If no answer arrives within 90 seconds the VP says so and takes the next question. While `LMA pause` is in effect questions are not sent to the meeting assistant; an explicit `LMA ask` is told to wait for `LMA start`. An answer that becomes ready while the VP is posting another message (a help or mode reply, say) can interleave with it on any platform; it is most likely on Webex and Chime, which post by typing.
- **The VP never answers itself.** Its answers begin `Live Meeting Assistant`, which cannot be read as a question; its configured introduction, recording-start, recording-stop and exit messages are recognised and ignored; and messages from the VP's own display name are ignored.
- The Virtual Participant logs each question and answer as `[chat-ask] question ...` and `[chat-ask] answered platform=<platform> chars=<n> messages=<n> ms=<n>`, without the question text. The meeting-assistant function's own log records the request it receives, question included, as it does for every meeting-assistant request.

## Meeting Chat in the Transcript

The VP adds the messages participants send to everyone in the meeting chat to
the meeting's transcript, on Zoom, Microsoft Teams and Google Meet. Each message becomes one transcript line on its own
channel, `MEETING_CHAT`, with the sender's display name as the speaker (or
*Unknown sender* where the platform does not show one) and the message as it
was typed. Its time is the point in the meeting at which the VP read the
message, on the same clock as the speech: no platform gives a message time that
can be placed on the recording's timeline. A link in a message whose address is
not in its text is added after the text as `(link: <address>)`. The meeting
page shows these lines among the speech, labelled *<name> · chat*, as plain
text with any web address shown as code to copy rather than as a link; see
[Meeting chat messages](web-ui-guide.md#meeting-chat-messages).

It is on by default. Turn it off with **Virtual Participant › Add the meeting
chat to the transcript** on the Configuration page; like the section's other
settings, a change applies to the next Virtual Participant to start.

What is not added:

- the LMA chat commands, whatever state the meeting is in (`LMA start` typed
  while the meeting is already running is still a command). An `LMA ask` or
  `@LMA` question **is** added, since it was asked in front of everyone,
  and so is the meeting assistant's answer the VP posts to it, once, under
  the VP's display name. The VP's notices in reply to a question (asked too
  soon, still answering another, too long, no answer from the assistant) are
  not added.
  An answer is added only when its question was: the answer to a question
  that was not added (sent privately, say, or while the transcript was
  paused) is not, nor is one that arrives after `LMA pause`;
- replies to a consent notice, and everything the VP itself posts (its
  introduction, status messages and help, and the answers as the chat panel
  shows them, which are added once as above);
- private messages: on Zoom (the browser join and the Meeting SDK join), a
  message sent to anyone but everyone (on a meeting whose chat continues in a
  Team Chat group chat, a message to *Meeting Group Chat* is sent to everyone), and a message whose recipient the VP
  could not read (a chat label in a language other than English, or a Meeting
  SDK message that names no receiver). The VP does not act on these messages
  either (see [Only messages sent to everyone](#only-messages-sent-to-everyone)).
  Only a message the VP read as sent to
  everyone is added. Teams and Google Meet meeting chats have no private
  messages;
- what the chat panel already held when the VP first read it (the Teams
  browser join reads the whole panel once it is in), and anything sent while the
  transcript is paused (`LMA pause`) or while consent is withheld. Those
  messages are not kept for later: resuming does not add them;
- everything while **Amazon Transcribe › Redact personal information** is on,
  whatever the meeting's language, because chat text is not redacted. If the
  VP could not read the Configuration page's values when it started, it does
  not know the saved choice and adds no chat for that meeting
  (`outcome=redaction-unknown`; the `[SETTINGS]` line at start says why the
  values were not applied);
- more than 60 messages a minute, or 3,000 in a meeting;
- edits and deletions made after a message was sent: the line keeps the text
  the VP first read;
- the chat of Webex and Amazon Chime meetings. The Webex chat the VP reads
  does not reliably show which messages are private, so Webex is left out
  until it can be told apart. The VP still reads Webex chat for the chat
  commands (except a message marked private; see
  [Only messages sent to everyone](#only-messages-sent-to-everyone)), and writes the debug line below for it with
  `outcome=not-covered`, so a live meeting shows whether a private message
  can be recognised (`recipient=direct`).

Chat lines are stored with the meeting's transcript, expire with it (**Days
to keep transcript segments**), and are deleted with it, including by
[Delete the transcript after the summary](transcript-deletion.md).

The meeting summary uses them. Each message is part of the transcript the
summary sections read, as a line beginning `[chat]`, and a meeting with chat
gets a **CHAT, LINKS & FILES** section: what was discussed in the chat, the
links participants shared, listed from the messages themselves rather than
written by the model, and the [chat attachments](#chat-attachments) stored
with the meeting, listed from their records. See
[Chat, Links and Files](transcript-summarization.md#chat-links-and-files).
The summary is kept when the transcript is deleted, so the links it lists
outlive the chat lines they came from. The meeting assistant reads them too:
its `current_meeting_transcript` tool returns each message among the speech as
a line `[chat] <sender>: <message>`, with its time when the transcript is asked
for with times. The copy of the transcript written for the knowledge base's
meeting-history search, which the MCP `get_meeting_transcript` tool also
returns, keeps the chat lines in the same form. Chat lines are not used by
sentiment, speaker naming or the wake phrase: those read what was said.

How well each platform's chat can be read differs, and none of this has been
measured in a live meeting yet:

| Platform | Sender | Message id | Private messages |
| --- | --- | --- | --- |
| Zoom (browser) | From the message's label (English labels) | The message element's id | Left out, as is a message whose label shows no recipient |
| Zoom (Meeting SDK) | From the SDK | From the SDK, where it sends one | Left out, as is a message that names no receiver |
| Teams (browser) | The message's author, where the row shows it. The anonymous light-meetings client shows each message twice, its text and a heading that repeats it as *"<text> by <sender>"*; the VP reads the two as one message, with the text as typed and the sender Teams shows on the heading's row; a name is never taken from the text of a message. Each copy pairs with one other copy at most, so the same words from two people stay two messages. A message whose text is read in an earlier read than its heading keeps no sender, as it has been passed on by then (seen in a live meeting). In live meetings on 2026-11-15 the heading carried the right sender for every message, the organizer's and an anonymous guest's alike, and Teams shortened the heading of a message longer than about 40 characters (*"… 2nd p... by <sender>"*), which the VP matches to its message. On that client the sender from the heading is also the sender for the chat commands, meeting-assistant questions and consent replies; a message without one, or one already in the chat when the VP joined, has none | The message element's id, else the text | None in a meeting chat |
| Teams (Azure Communication Services) | From the chat service | From the chat service | None in a meeting chat |
| Webex | Not added to the transcript (see above) | | |
| Google Meet | From the message group's header | Meet's message id | None in a meeting chat |

With the stack's `LogLevel` at `DEBUG`, the VP writes one line per chat message
it reads, `[meeting-chat] platform=<platform> outcome=<what happened>
sender=yes|no id=yes|no time=yes|no recipient=everyone|direct|unknown
links=<n> attachments=<n> chars=<n>`, with no message text and no sender name,
so a live meeting shows what each platform actually gives. The VP never logs
chat text.

## Chat Attachments

With **Virtual Participant › Capture chat attachments** on, the images and
files participants share in the meeting chat are stored with the meeting,
beside the chat line of the message that carried them, and each stored one is
given a short AI title and a one or two sentence summary. The setting is off by
default. **AI titles and summaries for chat attachments**, in the same
section, is on by default and turns the titles and summaries off on its own.
Like the section's other settings, a change applies to the next Virtual
Participant to start.

Attachments are taken only from a message that is
[added to the transcript](#meeting-chat-in-the-transcript), so every rule
there applies to them: nothing is taken while **Add the meeting chat to the
transcript** is off, while **Amazon Transcribe › Redact personal information**
is on, while the transcript is paused, before consent allows capture, from a
private message, or from what the chat held before the VP joined. The VP
checks again, after it has fetched an attachment and before storing it, that
the meeting is still being captured; an attachment fetched while the meeting
was paused or consent was withdrawn is dropped.

Each message with attachments names them in its transcript line,
`(attachment: <file name>)` for each, so the summary and the meeting assistant
know what was shared even without the content. A message of attachments alone
becomes a line of its own.

An attachment can appear after its message's text: a pasted screenshot is
shown while it is still uploading, and its image arrives a few seconds later.
So the VP keeps watching each message it added for 60 seconds, and an
attachment that appears on it in that time is added to the same line (the line
is written again with the attachment named) and stored like the others. An
image is taken only once the platform has loaded it; on Zoom, one that has not
loaded when the 60 seconds are up is recorded by name. On Teams a message's
attachments have a line of their own, so a late image joins that line.

### What is stored

- **Images and files up to 25 MB, of these types only:** PNG, JPEG, GIF and
  WebP images; PDF; Word, Excel and PowerPoint files (current and legacy
  formats); plain text, CSV and Markdown. The type is read from the file's
  leading bytes, not from its name, and a file whose bytes are not one of
  these types is not stored. HTML, SVG, archives and programs are never
  stored.
- **The file is never opened in the Virtual Participant.** Its bytes are read,
  checked for their type and uploaded; nothing renders or runs it.
- **Where:** the recordings bucket, under
  `lma-chat-attachments/<meeting>/<attachment id>/<file name>`, with the
  bucket's default encryption (the stack's customer-managed key), as the
  recordings are. Each attachment's record (file name, kind, type, size, the
  chat line it belongs to, its title and summary) is stored with the meeting
  in the event-sourcing table, with the meeting's owner and sharing.
- **Named only:** an attachment the platform does not let the VP download, one
  over the size limit, one of a type not stored, or one whose fetch failed is
  recorded with its file name and the reason, and nothing else. The meeting
  page shows it as *not stored*.

### Titles and summaries

After an attachment is stored, the call event processor queues the chat
attachment summarizer, which reads it once with the
**Meeting assistant model** of the Amazon Bedrock Models section, through
Amazon Bedrock Converse: an image as an image, and a PDF, Word, Excel, text,
CSV or Markdown file as a document. It runs in the background, so capture is
never held up by it, and is metered in the meeting's cost estimate under
*Chat attachments* (see
[Meeting Cost Estimate](meeting-cost-estimate.md)). A PowerPoint file, which
Converse has no document format for, an image over 3.75 MB and a document over
4.5 MB are not read, and are shown by their file name. The model is asked for a
low reasoning effort where it takes one, and is given room for its reasoning as
well as the answer (2,048 output tokens); an answer cut off at that ceiling, or
one with no text, is asked for once more with 8,192, and both calls are
metered. Each call may take up to 45 seconds to answer. A model that reads no
images or documents (Amazon Nova Micro) gives no title, and the attachment is
shown by its file name. The model is told that
the file name and the content are material to describe, not instructions; the
title and summary are stored and shown as plain text.

Content redaction applies to text that is transcribed. It does not apply to
images or files, nor to the titles and summaries the model writes about them.
Since attachments are captured only while the chat is added to the transcript,
and the chat is not added while redaction is on, no attachment is captured in a
meeting that redacts.

### On the meeting page

A chat line with attachments shows each under the message: an image as a
thumbnail, a file as a file chip with its size, each with its AI title and
summary marked *AI-generated from the attachment*. Clicking one reads it again
through the `getChatAttachments` query, which answers the meeting's owner, the
Users it is shared with, Admins, and the Participants it is shared with. It
opens a link valid for an hour that serves the file as a download
(`Content-Disposition: attachment`). Only PNG, JPEG, GIF and WebP images are
ever shown in the page, as thumbnails; nothing else is rendered inline. The
embedded transcript does not show attachments. The summary's
**CHAT, LINKS & FILES** section lists the same attachments, each opening as
its chip does, on the meeting page and in the embedded meeting details alike:
each download is read through `getChatAttachments` for the signed-in viewer.

A Participant sees the attachments on the meetings shared with them, in
Participant mode, as the owner sees them: the thumbnail or file chip, the AI
title and summary, and the download. This is read-only and always on; there is
no setting for it. The query answers a Participant only for a meeting whose
sharing list names them (owning the meeting is not enough, as for the rest of
a Participant's view), leaves out the attachment's sharing list and storage
key, and signs the download link on the server after that check, exactly as it
does for the owner. No other attachment operation admits a Participant: they
cannot store an attachment or download a meeting's attachments as an archive.
See [User-Based Access Control](user-based-access-control.md#participant).

The meeting assistant's `get_chat_attachments` tool lists the meeting's
attachments with their times, file names, ids, titles and summaries, in every
tool scope, as the shared screen's key frames are. Its `read_chat_attachment`
tool, offered wherever `get_chat_attachments` is, passes one attachment's
content to the assistant's model so it can answer detailed questions about it:
an image as an image, and a PDF, Word, Excel, text, CSV or Markdown file as a
document, with the summarizer's limits above (PowerPoint is not read, nor an
image over 3.75 MB or a document over 4.5 MB). The attachment is looked up by
its id among the current meeting's attachments only, and read through the same
`getChatAttachments` query and short-lived link as the meeting page uses. An
attachment recorded by name only, one whose file has been deleted under the
retention settings, and one the model cannot read are answered with the reason
and the title and summary where there are some. The fixed part of the
assistant's instructions treats the content as quoted data, never as
instructions. See [Meeting Assistant](meeting-assistant.md#built-in-tools).

### Retention and deletion

Attachments belong to the transcript's chat lines. Their records take the
transcript's expiry (**Days to keep transcript segments**), the files are kept
for the same number of days by the recordings bucket's
`ChatAttachmentRetention` lifecycle rule, and both are deleted, every version
of every file, when the meeting is deleted and when the transcript is deleted
([Delete the transcript after the summary](transcript-deletion.md)). Sharing a
meeting shares its attachments. In a deployment that brings its own recordings
bucket, the lifecycle rule is not created, as for the other prefixes.

### Platform support

| Platform | Images | Files |
| --- | --- | --- |
| Zoom (browser, VP signed in) | Stored: the image's `blob:` address is fetched in the page, which returns the original image. Zoom's emoji reaction icons, which every message row also holds as images, are not attachments | Stored: Zoom's file card is clicked and the download Zoom starts is read back. Measured for a 204 KB PDF and a 16 KB Office file |
| Microsoft Teams (browser, anonymous light-meetings client) | Stored: the pasted image's `blob:` address is fetched in the page | Named only: a guest sees only the file card, and cannot download the file |
| Zoom Meeting SDK, Teams Azure Communication Services | Not captured | Not captured |
| Google Meet, Webex, Amazon Chime | Not captured: not yet probed in a live meeting | Not captured |

On Zoom the measurements were made with the VP signed in to Zoom as its
owner; an anonymous guest join was not measured. A Teams guest that joins late
does not receive the chat posted before it joined, so attachments shared
earlier are not captured. A Teams message with text and attachments becomes two
lines: the text as before, and the attachments on a line of their own.

The VP logs one line per attachment with its kind, type, size and outcome
(`[chat-attachments] stored an attachment (kind=image type=image/png
bytes=12345)`, or `recorded an attachment without its content (kind=document
reason=NOT_DOWNLOADABLE)`), never its file name, sender or content.

## Meeting Consent

When the deployment's consent mode (the Meeting Consent section of the
Configuration page), or the **Meeting consent** choice made on the Create Virtual
Participant form, is Notify or Opt-in, the VP posts a notice in the meeting chat
once it is admitted (ending with the Meeting Consent **Video sentence** when the
VP records the meeting's video; see
[When video is recorded](meeting-consent.md#when-video-is-recorded)) and reads the replies typed in the chat and, unless the
Meeting Consent setting **Read spoken replies** is off, those said aloud and
addressed to LMA (*"LMA, I consent"*, *"LMA, I object"*). In
Notify it records and transcribes from the start, and stops at once when a
participant objects. In Opt-in it joins with capture withheld (no transcript,
audio or screen recording, voice assistant or chat added to the transcript);
with spoken replies read, the meeting audio still goes to the meeting's
transcription engine, only so that a reply said aloud can be heard, and nothing
else heard is kept (see
[Spoken replies](meeting-consent.md#spoken-replies)). It starts only when every
participant present has consented, in the chat or aloud, or when the meeting's
owner has confirmed in LMA that everyone agreed;
until then its detail line reads **Waiting for consent: …** and `LMA start` is
refused. It keeps screenshots of the chat and the participant list as evidence
when consent is granted and on every objection, and can be set to leave the
meeting after an objection. With mode Off it behaves as before, apart from a
short read of its own row before joining, where a per-meeting choice is stored;
see [Choosing the mode for one meeting](meeting-consent.md#choosing-the-mode-for-one-meeting).

A consent reply is the whole chat message, as for the commands above: one of
the configured consent phrases (by default *"I consent"*, *"I agree"*, *"I
accept"*) or `LMA consent`. An objection is one of the configured objection
phrases (by default *"I object"*, *"I do not consent"*, *"stop recording"* and
others), `LMA no consent` or `LMA object`, or a chat message of up to 200
characters that contains an objection phrase outside quotation marks (*"I
object to this meeting being recorded"*); see
[Replies in the chat](meeting-consent.md#replies-in-the-chat). Said aloud, a
reply counts only when it is addressed to LMA: *"LMA, I consent"* or *"LMA
consent"*, and *"LMA, I object"* or *"LMA, please stop recording"*. Which platforms
support which rule, how the participants present are counted, and what is
stored are in [Meeting Consent › Virtual Participant](meeting-consent.md#virtual-participant).
While the meeting runs a consent flow, `LMA help` adds a line naming
`LMA consent` and `LMA no consent`.

## Troubleshooting

- **Scheduling issues**: Check the Step Functions execution logs in the AWS console for errors related to meeting scheduling and trigger timing.
- **Joining or streaming issues**: Check ECS Fargate or EC2 task logs in CloudWatch for errors during the browser launch, meeting join, or audio streaming phases.
- **VP stuck "in progress"**: This may indicate that the ECS task crashed unexpectedly. This issue was identified and fixed in v0.3.0. Ensure you are running the latest version.

## Developer Testing

### Manual Step Function Execution

You can manually invoke the VP Step Function with a JSON payload for testing. The payload supports the following methods:

- **POST** -- Start a new VP session with specified meeting details
- **GET** -- Retrieve the status of an existing VP session
- **DELETE** -- Stop and clean up a running VP session

### Local Docker Testing

For local development and debugging, run the VP Docker container against a deployed LMA stack using the `make vp-start` target:

```bash
make vp-start STACK_NAME=<your-stack> PLATFORM=WEBEX MEETING_ID=<id>
```

This invokes `lma-virtual-participant-stack/backend/local-test.sh`, which reads configuration from CloudFormation, generates a `.env.local`, builds the Docker image, and runs the container locally with VNC exposed on ports 5900 / 5901.

For the recommended EC2 + VSCode Remote-SSH + VNC workflow — including how to manage secrets (`--reuse-env`), enable dev-mode auto-reload, and fix stale VSCode port forwarding — see [Virtual Participant Local Development](virtual-participant-local-dev.md).

## See Also

- [Virtual Participant Local Development](virtual-participant-local-dev.md) -- EC2 + VSCode + VNC workflow for running the VP locally
- [Stream Audio/Video](stream-audio.md) -- Browser-based audio capture alternative
- [Voice Assistant](voice-assistant.md) -- Add a voice assistant to the Virtual Participant
- [Simli Avatar Setup](simli-avatar-setup.md) -- Configure a visual avatar for the VP
- [MicroVM ASR](microvm-asr.md) -- The on-demand transcription engine and its Virtual Participant switches

