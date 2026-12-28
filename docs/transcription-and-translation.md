---
title: "Transcription & Translation"
deployment: [cloud, local]
---

# Transcription & Translation

:::local
In a local deployment, meetings are transcribed on your computer by LMA's own speech
recognition server (the one [ASR MicroVMs](microvm-asr.md) run), whose default model
bundle transcribes English only; set `LMA_LOCAL_SPEECH=transcribe` to use Amazon
Transcribe with your own AWS credentials instead. Live translation, sentiment analysis
and audio recording are not available. See
[Local Deployment › Speech engines](local-deployment.md#speech-engines).
:::

## Table of Contents

- [How Transcription Works](#how-transcription-works)
- [Speaker Attribution](#speaker-attribution)
  - [Speaker Identification within a Channel](#speaker-identification-within-a-channel)
  - [Naming the Voices](#naming-the-voices)
    - [Finding the names automatically](#finding-the-names-automatically)
- [Language Configuration](#language-configuration)
  - [Single Language](#single-language)
  - [Automatic Single Language Identification](#automatic-single-language-identification)
  - [Automatic Multi-Language Identification](#automatic-multi-language-identification)
  - [Setting the Language](#setting-the-language)
  - [Detected languages](#detected-languages)
    - [On the ASR MicroVM engine](#on-the-asr-microvm-engine)
- [Live Translation](#live-translation)
- [Content Redaction (PII)](#content-redaction-pii)
- [Custom Vocabulary](#custom-vocabulary)
  - [Custom vocabulary suggestions](#custom-vocabulary-suggestions)
- [Custom Language Models](#custom-language-models)
- [Audio Recording](#audio-recording)
- [Partial vs Non-Partial Transcripts](#partial-vs-non-partial-transcripts)
- [Configuration Parameters](#configuration-parameters)
- [Related Documentation](#related-documentation)

## How Transcription Works

LMA captures audio from the browser and processes it through a multi-stage pipeline to produce real-time transcriptions:

1. **Browser audio capture** -- The LMA browser extension or client captures audio as two-channel stereo (microphone + incoming audio).
2. **WebSocket server (Fargate)** -- Audio is streamed over a WebSocket connection to a server running on AWS Fargate.
3. **Amazon Transcribe** -- The Fargate server forwards the audio stream to Amazon Transcribe for real-time speech-to-text conversion.
4. **Amazon Kinesis** -- Transcription results are published to a Kinesis Data Stream.
5. **Call Event Processor Lambda** -- A Lambda function consumes events from the Kinesis stream, processes them, and writes results to DynamoDB and publishes updates through the realtime WebSocket API.
6. **UI** -- The LMA web application receives real-time updates through realtime WebSocket subscriptions and renders the transcript for the user.

## Speaker Attribution

LMA uses two-channel stereo audio to separate speakers:

- **Channel 1 (microphone)** -- Captures the LMA user's voice from their microphone input.
- **Channel 2 (incoming audio)** -- Captures the audio from other meeting participants (the incoming audio source).

This two-channel approach allows Amazon Transcribe to attribute speech to the correct speaker without relying solely on speaker diarization, providing more accurate and reliable speaker labels in the transcript.

### Speaker Identification within a Channel

Channel separation gives one speaker name per channel, which is not enough when
several people share a channel -- a multi-participant call captured from a browser
tab or desktop app, or a conference-room microphone shared by several people.

For WebSocket streaming sessions (the [Stream Audio/Video](stream-audio.md) tab and the
[Desktop Capture App](desktop-capture-app.md)), Amazon Transcribe **speaker
partitioning (diarization)** can be enabled **per channel** to tell those voices
apart. Each distinct voice is appended to the channel's speaker name as `(spk_0)`,
`(spk_1)`, and so on -- for example `Other Participant (spk_0)`. The labels flow
through the transcript, the meeting summary, and the Meeting Assistant.

Enable it in the client's own settings, independently for each channel:

| Channel | Setting | Typical use |
|---|---|---|
| Incoming / system audio | Identify separate speakers in meeting audio | The call has several remote participants |
| Microphone | Identify separate speakers on my microphone | Several people share one microphone |

Both are off by default. For clients that do not send their own choice, the
deployment-wide default is **Identify speakers within a channel by default** in
the Amazon Transcribe section of the [Configuration page](configuration-guide.md)
(off unless an Admin changes it).

**Limitations:**

- Accuracy is best with **five or fewer voices per channel**. Amazon Transcribe
  can emit up to `spk_29`, but the streaming API offers no way to cap the count
  (unlike batch transcription's `MaxSpeakerLabels` -- see
  [Upload Audio](upload-audio.md)).
- Speakers are numbered **per channel**, each starting at `spk_0`, and the
  numbering restarts if the Transcribe session reconnects mid-meeting.
- Labels appear when a segment finalizes, not while it is still partial. An
  in-progress segment is bounded at 20 seconds, so the live transcript settles and
  splits within that window rather than waiting for Amazon Transcribe's own
  ~30-second result boundary.
- Transcript segments are split where the speaker changes, since one Amazon
  Transcribe result often spans several turns. Very short bursts of a different
  label (a word or two) are treated as noise and merged into the surrounding
  turn, so a brief interjection is attributed to the speaker around it. See
  [WebSocket Streaming API](websocket-streaming-api.md#speaker-identification-diarization)
  for the thresholds and the `[DIARIZATION]` log lines used to tune them.
- Diarization support varies by language; on an unsupported language the speaker
  names are simply left unlabelled.
- Labels are numbers, not names. Name them yourself on the meeting page -- see
  [Naming the Voices](#naming-the-voices) below -- or use the
  [Chrome Extension](browser-extension.md) or a
  [Virtual Participant](virtual-participant.md), which read real names from the
  meeting itself.
- There is no additional Amazon Transcribe charge for speaker partitioning.

### Naming the Voices

Speaker separation can tell voices apart but cannot know who they are, so a
conference-room transcript reads `Other Participant (spk_0)`. The **Speakers**
panel, on the meeting page's **Details** tab, turns those voice ids into names
(**Name speakers** in the page header opens it). It works the same way
whichever engine produced the labels -- Amazon Transcribe speaker partitioning or
the [on-demand MicroVM engine](microvm-asr.md) -- and on a meeting with no
separation at all, where it names the channel.

Each row in the panel is one voice, with the number of turns it has taken and how
long it has spoken. Type a name and the whole transcript updates: **naming is per
voice, not per segment**, so one name relabels every segment that voice has
already produced as well as every segment it produces afterwards. The turn count
on the row is how many segments a rename will move.

The voices of a name that can be shown as
[one person or several people](#one-person-or-several-people) are listed
together under that name, as **Voice 1**, **Voice 2** in the order they were
first heard, with the name's one-person / several-people icon toggle beside it.
Each unnamed voice's field shows what its lines read as (`ConfRm_1 · Voice 2`).
Under a name shown as one person, naming any of its voices names all of them
(except a locked one), because the transcript shows one name for every line
under it. In that mode, the name's lines that carry no voice label are counted in the turns of
the name's first voice rather than listed as a voice of their own, and naming or
merging that voice takes them with it. On a Virtual Participant meeting these are
the lines the meeting page named before a voice label was attributed to the name;
see
[Naming rows from the voice as well](virtual-participant.md#naming-rows-from-the-voice-as-well).
Selecting a speaker in the meeting page header opens the panel at that speaker's
voice.

Names are stored as a map on the meeting and applied wherever the transcript is
read, so a rename is immediate and reversible, and it reaches the meeting
summary, the Meeting Assistant and the transcript download as well as the screen.
The underlying voice id is never overwritten.

One path is a snapshot rather than a live read. When a meeting's summary is
generated, the transcript of that moment is also written to S3 for the Bedrock
Knowledge Base to ingest, and the Meeting Assistant's meeting-history search
reads that copy. It carries whatever names were set when it was written, so if
you name speakers *after* the summary has run, press **Regenerate** on the
Meeting Summary panel to refresh it -- see
[Regenerating and Editing a Summary](transcript-summarization.md#regenerating-and-editing-a-summary).
The transcript on the meeting page, the download, and the assistant's
questions about the current meeting are all live and need no such step.

### One person or several people

On a [Virtual Participant](virtual-participant.md) meeting, and on any meeting
whose channel carries a real name, a voice label is added to the name the
meeting platform showed: `Bob Strahan (spk_0)`. For an individual the label is
noise — speaker separation routinely splits one person's voice into two or three
labels — while for a conference room (`ConfRm_1`) the labels are the only thing
telling the people in it apart. So each name that carries voice labels is shown
in one of two ways:

- **One person** — every line under the name shows the name alone: `Bob Strahan`.
  If its voices have been given a name (by you, or by **Identify speakers**) and
  they agree on it, that name is shown instead.
- **Several people** — each voice is shown on its own, as `ConfRm_1 · Voice 1`,
  `ConfRm_1 · Voice 2` and so on, numbered in the order the voices were first
  heard, until it is named. Naming one renames every line that voice spoke.

With no choice made, LMA decides from the transcript. A name is shown as
several people when either of these holds, and as one person otherwise:

| Rule | Example |
|---|---|
| The name reads as a room or a room device | `ConfRm_1`, `Conference Room B`, `Zoom Room 4`, `Huddle 3`, `SEA54-12.401`, `BLDG-3-ROOM`, `Polycom Studio` |
| Its voices were given different names | voice 1 named *Priya*, voice 2 named *Sam* |

How many voices a name has, and how long each of them spoke, are deliberately not
a rule. Speaker separation splitting one person's voice into two or three labels
that each speak at length looks the same as two people sharing a seat, and the
first is far more common now that
[Virtual Participant voice separation](virtual-participant.md#several-people-behind-one-attendee)
is on by default. So a shared seat whose name does not read as a room is shown as
one person until somebody switches it, or its voices are given different names.

The room-name patterns and the names that stand for nobody are kept in one file,
`speaker_mode_rules.json` in the configuration layer's `lma_speakers` module (with
a byte-identical copy for the web UI), so they are easy to extend. A live meeting's
lines change from one person to several only when two of a name's voices are given
different names (by a person, or by **Identify speakers**), or when somebody
switches the name.

Names that stand for nobody in particular — `Unknown`, `none`, the default
`Other Participant`, `Other participants`, `Others` and `Me` labels — are never
grouped: their voice labels are kept, because they are the only way to tell the
people behind them apart, and those voices are named as described above.

Correcting the default takes one click once the names are shown: on the
**Transcript** tab, **Names** beside the speaker filter opens a row where the names
are grouped by name, and each name that speaker separation gave a voice label to
(or that is shown as several people) has a small icon toggle beside it — a person icon while the name is shown
as **one person**, a group icon while it is shown as **several people**. Clicking
it switches to the other mode. Its tooltip, shown on hover and on keyboard focus,
says which mode the name is in, why, and what a click does (for example *Click if
several people share this name*); a screen reader hears the same text, and reads
the button as pressed while the name is shown as several people. In **Several
people** each voice's chip has a pencil to name it in place.
One voice label is enough for the toggle: a name with one label so far can gain a
second at any moment of a live meeting, and several people behind one name may be
heard as one voice until separation tells them apart. Lines of the name that carry
no voice label are not counted as a voice. A name no voice label was ever given
to (a meeting without speaker separation) has no toggle.
The same toggle is beside the name in the Speakers panel, and the speakers named in
the page header follow the choice. See
[Transcript tab](web-ui-guide.md#transcript-tab). The choice is stored with the
meeting's speaker names, so like them it reaches the transcript download, the
summary (after **Regenerate**), the agenda, and the Meeting Assistant. Changing it
never rewrites the stored transcript, and it can be changed back at any time.
Only the meeting's owner, an Admin, and anyone the meeting is shared with can
change it.

### Finding the names automatically

Most meetings start with people saying who they are, to each other rather than to
any assistant. **Identify speakers** in the Speakers panel reads the transcript
and looks for exactly that, so a meeting where everyone introduced themselves can
often be named without typing anything.

It also runs by itself: every 45 seconds while a meeting is live and voices remain
unnamed, and once more when the meeting ends — the end-of-meeting pass is the most
accurate, because it sees the whole transcript, and it runs before the summary so
the summary reads names rather than voice ids. The in-meeting passes only happen
while somebody has the meeting page open, which is also the only time watching a
name appear is worth anything; a meeting nobody watched is covered by the
end-of-meeting pass.

The automatic passes stop as soon as there is nothing for them to do. When every
voice already has a name — on a Virtual Participant meeting every voice carries
the name the meeting platform showed — the panel says *Every voice already has a
name from the meeting platform* and stops; what is left to tidy there is how a
name's voices are grouped, which is the one-person / several-people toggle
above. They also stop once the meeting has ended (the end-of-meeting pass covers
it), and after a pass that found nothing they wait until somebody speaks again.
**Identify speakers** always answers when pressed. *Nothing in the transcript
names them yet* means there are voices to name but nothing said so far names
them.

Two kinds of evidence are used, and they are **not** treated the same way:

| Evidence | Example | What happens |
|---|---|---|
| Someone clearly says who they are | "Hi everyone, I'm Sarah Lee, I run the platform team" | Applied as a name |
| Someone gives their name less explicitly | "Sarah Lee, platform engineering", "Me llamo Sarah Lee" | Offered as a **suggestion** |
| Someone is addressed by name | "That's a good point, Sarah" | Offered as a **suggestion** to confirm |

The difference matters. A self-introduction is the speaker naming themselves, which
is about as unambiguous as evidence gets. Being addressed by name identifies
whoever spoke the *previous* turn, which depends on the turn boundaries being
right — and speaker separation does sometimes absorb the first seconds of one
person's turn into the previous speaker's. So that inference is only ever
suggested, never applied: a suggested name is shown with a dotted underline in the
transcript and a **suggested** marker in the panel, with **Confirm** and **Not
\<name\>** beside it. Rejecting a name also stops it being suggested again.

Names you typed yourself, and names you have locked, are never changed by an
automatic pass.

Nothing a model returns is taken at face value. It is asked only for a name,
which kind of evidence supports it, and which numbered turn that evidence is in.
Three things are then checked against the transcript before anything is applied:
the cited turn must exist, it must belong to the voice the model named, and the
name must actually appear in the words of that turn. A proposal failing any of
them is discarded, as are non-names like "Speaker 1" and invented evidence
categories. A third-party mention — "Bob said yesterday that…" — names nobody.

A name is applied outright only when the turn also *reads* like an introduction.
That test recognises English phrasing, so an introduction in another language, or
an English one phrased unusually, produces a suggestion rather than a settled
name. The name is still found either way; it just waits for somebody to agree
with it.

What that does and does not guarantee is worth being precise about. It means an
applied name always goes to the voice that spoke the words containing it. It does
not mean a wrong name is impossible: the model still chooses which turn to cite,
so a genuinely ambiguous passage can still be read wrongly. That is why only
self-introductions are applied, and why everything weaker is a suggestion.

Which voices count as unnamed depends on the label they carry. A voice under the
default label (`Other Participant`, the desktop app's `Other participants`, or
`Me`) is always a candidate. A label you typed yourself — the participant name on
the Stream Audio/Video form, or your address on the microphone channel — is treated as
a person's name while one voice is heard on that channel, and as a channel label
once speaker separation has split it into two or more voices, at which point those
voices are named like any other. On a meeting the Virtual Participant captured,
as its record's capture source says, roster names are never treated as a channel
label: one attendee whose voice separation split into two voices is still that
attendee, even when nobody else spoke, so it starts no automatic passes and does
not open the Speakers panel on its own. Voices under a default label on such a
meeting are still candidates. A meeting recorded before LMA stored the capture
source has none, and a single name split into several voices on it is treated as
a channel label, as described above.

The default labels count as unnamed on an unseparated channel too, so a meeting
whose remote side is a single `Other Participant` or `Other participants` voice,
or whose microphone is `Me`, keeps its automatic passes running until that voice
is named.

On a long meeting the opening turns and the most recent ones are used rather than
the whole transcript — introductions cluster at the start, and keeping the recent
end means a late "by the way, I'm Priya" is still found.

The pass is skipped entirely when no new speech could name anybody, so an
ordinary meeting does not spend model calls reading the same transcript over and
over. Pressing the button overrides that, as does the end-of-meeting pass.

That skip recognises introductions in a list of languages, so a meeting in a
language outside it may get no names during the meeting and all of them at the
end, when the pass runs regardless. Pressing **Identify speakers** at any point
has the same effect. If your meetings are routinely in a language this misses,
that is worth knowing about rather than discovering.

The panel also offers:

- **Merge** -- fold one voice into another when the engine split a single person
  across two ids. Naming both rows without merging would leave two rows with the
  same name, which then reads as two people in any summary.
- **Lock** -- pin a name you are confident about.
- **Only this segment** -- available from the popover that opens when you click a
  speaker name in the transcript. Use it where separation attributed a single
  turn to the wrong voice, which no voice-level rename can correct.
- **Known attendees (optional)** -- paste the attendee list from a meeting
  invite, an email recipient line, or any list of names, and each row's name
  field offers them as suggestions. This is entirely optional: with nothing
  pasted the fields are plain text inputs and everything else behaves the same
  way. There is no automatic attendee list for a browser or desktop-app meeting,
  which is why it is a paste-in.

Anyone who can view a meeting sees the names; only its owner, a user it has been
shared with, or an admin can change them.

## Language Configuration

LMA supports several language configuration modes for transcription, controlled by the **Language for Transcription** CloudFormation parameter.

### Single Language

When you know the language that will be spoken in your meetings, select a specific language code. LMA supports 16+ languages, including:

- `en-US` (English, US)
- `en-GB` (English, UK)
- `en-AU` (English, Australia)
- `fr-FR` (French)
- `de-DE` (German)
- `it-IT` (Italian)
- `pt-BR` (Portuguese, Brazil)
- `ja-JP` (Japanese)
- `ko-KR` (Korean)
- `zh-CN` (Chinese, Simplified)
- And more

Setting a specific language provides the best transcription accuracy for that language.

### Automatic Single Language Identification

Select this option when meetings may be in different languages, but each meeting uses only one language. Amazon Transcribe will automatically detect the spoken language at the start of the session and use that language for the entire transcription.

### Automatic Multi-Language Identification

Select this option when participants may switch between languages during a single meeting. Amazon Transcribe will continuously identify and adapt to language changes throughout the session.

### Setting the Language

Configure the language mode using the **Language for Transcription** CloudFormation parameter when deploying or updating the LMA stack.

### Detected languages

With either identification mode, Amazon Transcribe names the language of each
result it returns. The ASR MicroVM engine, with a multilingual model bundle,
names the language of each final row it writes (see
[On the ASR MicroVM engine](#on-the-asr-microvm-engine) below). LMA keeps the
language with the transcript:

- Each transcript segment stores the language it was identified in as
  `LanguageCode` (for example `es-US`). The WebSocket transcriber (Stream Audio/Video,
  the browser extension and the desktop apps) and the Virtual Participant both
  pass it on, on the meeting channel and on the voice assistant's channel; it is
  part of the `ADD_TRANSCRIPT_SEGMENT` event, the `TranscriptSegment` type of
  the GraphQL API and the `onAddTranscriptSegment` subscription.
- The meeting record lists the languages heard as `DetectedLanguages`, in the
  order each was first heard. The call event processor adds a language the first
  time a segment arrives in it, with one conditional write per language rather
  than per segment.
- The meeting page names the detected languages on the **Details** tab, beside
  the language setting, and, when there is more than one, marks each line of the
  transcript with a short language code whose tooltip names the language (see
  [Transcript tab](web-ui-guide.md#transcript-tab)). The transcript downloads
  carry the same codes.

A meeting Amazon Transcribe transcribes in one fixed language has no detected
languages: Amazon Transcribe names a language only when it identifies one, and
the configured language is already shown as **Transcription language**. Upload
Audio follows the same language setting with its Amazon Transcribe batch jobs,
and an uploaded recording keeps the identify mode as its **Transcription
language** like a streaming meeting does. With `identify-language`, every
segment of the recording takes the one language the job identified. With
`identify-multiple-languages`, the batch transcript names a language per word,
and each segment takes the language most of its words were identified in. An
upload in a fixed language has no detected languages. Segments stored before
this was recorded carry no language.

#### On the ASR MicroVM engine

A multilingual bundle transcribes whatever language is spoken, whatever the
meeting's language setting (see [Languages](microvm-asr.md#languages)), but none
of its speech models reports which language that was. So the engine identifies
the language of each **final** row from the row's text, and the row's
`LanguageCode` is set from that:

- **Only the deployed bundle's languages can be named.** With the default bundle
  that is the 20 languages listed in [Languages](microvm-asr.md#languages). A
  bundle with one language, such as an English-only bundle, names none, so its
  meetings have no detected languages, as with a fixed language on Amazon
  Transcribe.
- **Some rows carry no language.** Live (partial) rows never do; the row's final
  sets it. Neither does a row of one or two words, such as *Okay.* or *Sí,
  claro.*, nor one the classifier is not confident about. In a meeting with more
  than one language, such a line shows no language mark.
- **The region comes from the meeting, not from the speech.** The engine names a
  base language (`es`), because text does not say which region's Spanish it is.
  A row in the meeting's own language takes the meeting's code (a meeting set to
  `en-GB` gets `en-GB`); any other language gets a fixed region: `en-US`,
  `es-US`, `fr-FR`, `pt-BR`, `de-DE`, `it-IT`, `nl-NL` and so on, the form
  Amazon Transcribe's codes take. A Spanish speaker in an `en-US` meeting is
  therefore listed as `es-US` whether they spoke Castilian or Mexican Spanish.
- **A meeting in one language lists that language.** Because rows in the
  meeting's language are named too, a MicroVM meeting's **Details** tab shows its
  own language under detected languages, where an Amazon Transcribe meeting in a
  fixed language shows none. Lines are marked only when there is more than one.

How the engine identifies the language, and how accurately, is described in
[Row languages](microvm-asr.md#row-languages).

## Live Translation

LMA supports live translation of transcripts into 75+ languages via Amazon Translate. Users select their preferred target language directly in the LMA web UI. Translation is performed client-side, translating the transcribed text as it appears in the interface. This allows each user to independently choose their own target language without affecting other participants.

Amazon Translate takes one line per request, so a long meeting is translated a line at a time, a few lines at once. During a live meeting the newest lines are translated first; after it, the lines on screen are translated first and the rest follow. Each line shows its translation as soon as it arrives, and the transcript shows **Translating N of M lines** while it works through a long meeting. A request the service refuses because too many were sent is retried after a short wait. If some lines still cannot be translated -- for example because the language pair is not supported, or the signed-in user has no permission to use Amazon Translate -- the transcript says how many and why, with **Try again**. Translations are kept while the page is open, so turning **Translate** off and on, or going back to a language already used, does not translate the same lines again.

## Content Redaction (PII)

LMA can automatically redact personally identifiable information (PII) from transcripts using Amazon Transcribe's built-in content redaction.

**Enabling redaction:** Since v0.4.0 redaction is a setting, not a stack parameter. An Admin turns on **Amazon Transcribe › Redact personal information** on the [Configuration page](configuration-guide.md) and chooses the types in **Entity types to redact**; the change applies to meetings that start after it is saved, with no stack update (see [Configuration Parameters](#configuration-parameters) below). The two regulated [configuration presets](configuration-guide.md#configuration-presets) turn it on.

Redaction applies to meetings transcribed by Amazon Transcribe. It does not apply to meetings that use language identification, or to meetings on the on-demand MicroVM engine, which has no redaction. It redacts the transcript text only: the audio recording, the meeting video, key frames and their text, and the meeting chat are not redacted.

**Supported languages:** Content redaction is supported for the following languages only:

- `en-US` (English, US)
- `en-AU` (English, Australia)
- `en-GB` (English, UK)
- `es-US` (Spanish, US)

**Redactable entity types:**

| Entity Type | Description |
|---|---|
| `BANK_ACCOUNT_NUMBER` | Bank account numbers |
| `BANK_ROUTING` | Bank routing numbers |
| `CREDIT_DEBIT_NUMBER` | Credit or debit card numbers |
| `CREDIT_DEBIT_CVV` | Credit or debit card CVV codes |
| `CREDIT_DEBIT_EXPIRY` | Credit or debit card expiration dates |
| `PIN` | Personal identification numbers |
| `EMAIL` | Email addresses |
| `ADDRESS` | Physical addresses |
| `NAME` | Personal names |
| `PHONE` | Phone numbers |
| `SSN` | Social Security numbers |

## Custom Vocabulary

Custom vocabularies improve transcription accuracy for domain-specific terms, proprietary names, or technical jargon that Amazon Transcribe may not recognize by default.

To use a custom vocabulary:

1. Create the custom vocabulary in Amazon Transcribe, in the stack's account and Region, for the meeting language. Follow the [Amazon Transcribe documentation](https://docs.aws.amazon.com/transcribe/latest/dg/custom-vocabulary.html) for instructions. A vocabulary needs at least one phrase to be created; with the AWS CLI, for example:

   ```bash
   aws transcribe create-vocabulary --vocabulary-name lma-terms \
     --language-code en-US --phrases Los-Angeles
   ```

2. Name it in **Amazon Transcribe › Custom vocabulary** on the [Configuration page](configuration-guide.md), in a Custom configuration profile, and save. It was the `CustomVocabularyName` stack parameter before 0.4.0.

A custom vocabulary is used only with a fixed language: LMA does not combine one with language identification, and a meeting transcribed by an [ASR MicroVM](microvm-asr.md) does not use it. Amazon Transcribe checks the vocabulary when each meeting starts, and a meeting whose vocabulary it cannot use is not transcribed, so a vocabulary must exist and be in the `READY` state before it is named.

### Custom vocabulary suggestions

LMA can propose terms for the custom vocabulary from the meetings it transcribes. After a meeting ends, one model call reads its transcript for domain terms Amazon Transcribe probably misheard: product, company, service, technology and project names, acronyms and jargon written as ordinary words that sound like them, such as "cube and eighties" for Kubernetes. Each proposal is shown to Admins as a pair, *heard as* → *term*, with the phrase that would be added to the vocabulary. An Admin accepts it into the vocabulary or rejects it; a rejected pair is not suggested again.

**Turning it on.** Suggestions are off by default. To turn them on, an Admin sets **Amazon Transcribe › Suggest custom vocabulary terms after each meeting** in a Custom configuration profile and saves. The setting applies to meetings that end after the save. It is independent of **Custom vocabulary**: suggestions are collected with or without a vocabulary, and one is needed only to accept them.

**Where it runs, and what it costs.** The call event processor queues the pass when a meeting's END is processed, and a Lambda function in the AI stack (`VocabularySuggestionsFunction`) makes it, so a meeting's end is never delayed by it. The pass uses the **Meeting assistant** model of the Amazon Bedrock Models section, Claude Haiku 5.5 by default, because the task is short extraction over a transcript and does not need the summary model. It reads at most the first 60,000 characters of the meeting's final speech, about 15,000 tokens, without speaker names or times, and asks for at most 2,048 output tokens. The call is billed to the meeting under **Custom vocabulary suggestions** on its [cost estimate](meeting-cost-estimate.md). At the shipped Claude Haiku 5.5 prices ($0.10 per million input tokens and $0.50 per million output tokens), an hour-long meeting of about 12,000 input tokens and a few hundred output tokens comes to less than $0.002, and the bounds above cap one pass at about $0.0026. These figures are worked from the shipped price table, not measured; the estimate on each meeting shows the actual token counts. A meeting with fewer than 150 words of final speech makes no call.

**What is suggested.** The model is asked for at most eight terms, the clearest first, and not for ordinary words, spelling, filler words or people's names. A proposal is kept only if:

- the words it says were heard are in the meeting's transcript (compared without case, punctuation or hyphens), so a term with nothing to point at is dropped;
- the term differs from what was heard and is not already in the configured vocabulary, as a phrase or a display form;
- the same pair has not been rejected before, in the same language;
- it has a phrase Amazon Transcribe accepts (see the rules below): the model's own, when it passes the rules and spells the term, or else one LMA derives from the term.

A term suggested again by a later meeting is added to the same pending suggestion, which counts how many meetings suggested it (a meeting read twice counts once) and keeps up to five ways it was heard. At most 200 suggestions are kept pending per language; past that, later meetings only add to the ones already pending. Meetings that end at the same time and suggest the same term each add to it: a pass writes a pending suggestion only if it is still as the pass read it, and otherwise reads it again and adds to that.

**Reviewing suggestions.** Open **Configuration**, expand the **Amazon Transcribe** section, and open **Custom vocabulary suggestions** at the end of it. The panel reads nothing until it is opened. It shows whether suggestions are on, the vocabulary accepted terms are added to with its state, and a table of the pending suggestions: the term, how it was heard, the **Phrase** and **Display as** that would be added (both editable), the language, how many times it was suggested, the model's reason and when it was last suggested. Select suggestions and choose:

- **Accept into _vocabulary_**: accepted terms always go into the vocabulary named by **Custom vocabulary** in the profile in force, and into no other; no request can name another vocabulary, so the feature changes only the vocabulary LMA is configured to use. To add to a different vocabulary, name it in **Custom vocabulary** first. LMA reads the vocabulary's current file, adds a row for each selected suggestion, checks the result against the rules below, writes it to the AI stack's configuration bucket (`vocabulary-files/<vocabulary>.txt`) and asks Amazon Transcribe to update the vocabulary from it, in one update for all of them. Every existing row, with its SoundsLike, IPA and DisplayAs, is kept. A suggestion for another language than the vocabulary's, or whose phrase breaks a rule, is not added and the panel says why; one already in the vocabulary is settled without an update.
- **Reject**: the suggestions are removed, and each of their heard → term pairs is remembered, as a digest, so it is not suggested again. A way of hearing a meeting adds while the reject runs is remembered too.

The vocabulary is `PENDING` for a few minutes while Amazon Transcribe processes an update, then `READY`, or `FAILED` with Amazon Transcribe's reason, which the panel shows. A vocabulary that is being updated cannot be updated again until it is `READY`, and two accepts at once are taken one at a time: the second is refused until the first has finished. An update replaces the whole vocabulary, so when Amazon Transcribe gives no file to read the current rows from (a vocabulary that `FAILED` may have none), the accept is refused and the vocabulary is left as it is; fix or recreate it in Amazon Transcribe first. Accept between meetings where you can (the panel says so beside the Accept button): Amazon Transcribe uses a vocabulary only when it is `READY`, so a meeting that starts while it is being updated may not be able to use it, and LMA does not fall back to transcribing such a meeting without it. How a meeting that starts during an update behaves has not been measured.

Only Admins see the panel and may list, accept or reject suggestions (`listVocabularySuggestions`, `acceptVocabularySuggestions` and `rejectVocabularySuggestions` on the LMA API, checked at the field and again in the function); see [User-Based Access Control](user-based-access-control.md). Each accept and reject is recorded as an [administrative change](user-management.md#who-made-each-change), without the terms.

**The rules a phrase is checked against.** These are Amazon Transcribe's rules for the table format of a custom vocabulary, as LMA applies them before an update:

- **Phrase** (required) is the term as it is spoken. Words are joined by hyphens, never spaces (`Amazon-Bedrock`); letters spoken one at a time are each followed by a period (`A.W.S.`); numbers are spelled out (`E.C.-two`). Only letters, apostrophes, hyphens and those periods may appear, and a phrase may have at most 256 characters.
- **DisplayAs** (optional) is how the term is written in the transcript, with any characters, including spaces and digits (`EC2`). LMA sets it only when the phrase does not already write the term, and an empty one in the panel clears it.
- **SoundsLike** and **IPA** are never written by LMA, and are kept as they are on existing rows.
- The whole vocabulary may hold at most 50 KB.

Amazon Transcribe also checks each phrase against the character set of the vocabulary's language, which for some languages is narrower than the letter check LMA makes; a vocabulary it refuses goes to `FAILED` with the reason.

**Languages.** Each suggestion belongs to one language, and is accepted only while the configured vocabulary is of that language; a suggestion for another language stays pending until it is. With a fixed **Language**, that is the meeting's language. With language identification, it is the first language identified in the meeting, and a meeting with none identified is not read. LMA does not combine a custom vocabulary with language identification (a meeting with both is transcribed with the shipped defaults for those options; see the [Configuration Guide](configuration-guide.md)), so on such a deployment suggestions are collected, and are useful once the language is fixed and a vocabulary of that language is named.

**What is kept, and for how long.** Pending suggestions and rejected pairs are kept in the meetings table; see [Privacy and Data Handling Controls](privacy-and-data-handling.md#data-inventory). A pending suggestion holds the term, its phrase and display form, the model's reason, up to five short phrases of transcript it was heard as and the ids of up to ten meetings, and expires 30 days after it was last suggested, or with the meeting it was last suggested from if that is sooner. A rejected pair is kept as a digest with when it was rejected, and holds no meeting text and no person; who rejected it is in the audit entry of the reject, which expires with the meeting records. Deleting a meeting does not remove a suggestion it contributed to, and neither does **Retention › Delete the transcript after the summary**: the phrases a pending suggestion was heard as outlive the transcript they came from by up to 30 days. With that setting deleting immediately and summaries off, the transcript may be gone before the pass reads it, and the meeting then gets no suggestions. The function's log lines give counts only, never a term or what was heard.

**Running the pass by hand.** An operator whose AWS credentials may invoke the function can run the pass on any meeting, whatever the setting says, for example to try it on a past meeting, or to run again a pass that failed or timed out, which Lambda does not retry. A meeting read again adds what is new and is not counted twice:

```bash
aws lambda invoke --function-name <VocabularySuggestionsFunction> \
  --payload '{"CallId": "<meeting id>", "Trigger": "on-demand"}' \
  --cli-binary-format raw-in-base64-out result.json
```

`integ-tests/test_vocabulary_suggestions.py` does this on a synthetic meeting and accepts the suggestion into a throwaway vocabulary; it runs only with `LMA_TEST_VOCABULARY_SUGGESTIONS=1`.

## Custom Language Models

For more advanced customization, you can train a custom language model in Amazon Transcribe to improve recognition of domain-specific speech patterns.

Set the **Transcription Custom Language Model Name** CloudFormation parameter to the name of your trained custom language model.

## Audio Recording

LMA can optionally record meeting audio as stereo WAV files stored in Amazon S3.

- **Format:** Stereo WAV files preserving the two-channel audio (microphone and incoming).
- **Storage:** Recordings are stored in the S3 bucket created by the LMA stack.
- **Retention:** Set by the `AudioRecordingExpirationInDays` stack parameter (console label *Audio Recording Expiration In Days*). The default is 90 days, after which an S3 lifecycle rule expires the recording; the earlier version that S3 keeps in the versioned bucket is removed about a day later. See [Privacy and Data Handling Controls](privacy-and-data-handling.md#what-lma-stores-and-for-how-long).
- **Playback:** Recordings are accessible via the audio player in the meeting details view of the LMA UI.

## Partial vs Non-Partial Transcripts

Amazon Transcribe produces two types of transcript results:

- **Partial transcripts** provide low-latency, evolving text that updates as more audio is processed. Words may change as Transcribe refines its predictions. These give users an immediate sense of what is being said.
- **Non-partial transcripts** are the final, stable results for a segment of speech. Once a non-partial result is emitted, it will not change.

Both types flow through the LMA pipeline. You can configure Lambda hook functions to process only non-partial transcripts if your use case requires stable text (for example, for summarization or integration with external systems).

## Configuration Parameters

For meetings streamed from the Stream Audio/Video page, the browser extension and the
desktop app, the language, redaction, custom vocabulary, custom language model and
speaker-identification default are set in the **Amazon Transcribe** section of the
[Configuration page](configuration-guide.md), and whether audio is recorded in its
**Meeting Recording** section, while the stack runs, with no stack update. A
Virtual Participant reads the same sections when it starts. These are not stack
parameters; to change one, an Admin makes and activates a Custom configuration
profile (see [Configuration profiles](configuration-guide.md#configuration-profiles))
and saves the setting there.

| Setting on the Configuration page | Description | Default Value |
|---|---|---|
| **Amazon Transcribe › Language** | Language or language identification mode for Amazon Transcribe | `en-US` |
| **Amazon Transcribe › Redact personal information** | Enable PII redaction in transcripts (supported languages only) | `false` |
| **Amazon Transcribe › Identify speakers within a channel by default** | Deployment-wide default for per-channel speaker partitioning on WebSocket streaming sessions. Clients that send their own per-channel choice take precedence. | `false` |
| **Amazon Transcribe › Custom vocabulary** | Name of a custom vocabulary created in Amazon Transcribe | (empty) |
| **Amazon Transcribe › Custom language model** | Name of a custom language model created in Amazon Transcribe | (empty) |
| **Amazon Transcribe › Suggest custom vocabulary terms after each meeting** | One model call per finished meeting proposes terms for an Admin to accept into the custom vocabulary; see [Custom vocabulary suggestions](#custom-vocabulary-suggestions) | `false` |

How long audio recordings are kept in S3 (90 days by default) is still a stack
parameter, `AudioRecordingExpirationInDays`; see
[CloudFormation Parameters](cloudformation-parameters.md#audiorecordingexpirationindays).

## Related Documentation

- [Lambda Hook Functions](lambda-hook-functions.md)
- [CloudFormation Parameters Reference](cloudformation-parameters.md)
