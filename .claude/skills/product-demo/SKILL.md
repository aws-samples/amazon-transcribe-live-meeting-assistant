---
name: product-demo
description: "Use to record a narrated product demo video of the LMA web UI against a deployed stack (scripts/ux_recorder.py, make ux-record-deps)."
---

# Skill: Record a product demo video — Live Meeting Assistant (LMA)

Use this when the user wants a **video that shows a feature to other people** —
"make a demo of the unreleased changes", "record a product demo of PR #912",
"demo meeting consent for the team", "turn the 0.4.0 changelog into a
walkthrough".

The demo is driven by you, through the chrome-devtools MCP server, in a debug
Chrome signed in to a deployed stack. A sidecar recorder (`scripts/ux_recorder.py`)
attaches to the same tab, captures what it shows, and afterwards renders a
narrated, captioned mp4 with a title card, one chapter per step and a **Key
takeaways** end card. Narration is Amazon Polly reading lines you write; mistakes
are re-taken, never kept.

**The run is collaborative by design.** You propose three demos, the user picks
one, you write the storyboard, the user confirms it, and only then does a browser
get driven. Do not skip the proposal step because the request looked specific:
"demo PR #912" still has three defensible cuts (the headline change, the whole PR,
the user story it serves), and the user is the one who knows who will watch it.

**Drive the browser and record what it shows.** Never narrate a screen you did not
load, and never describe a capability the stack does not have deployed.

---

## The shape of a run

1. **Gather the material** — changelog entries, a PR, or a named feature.
2. **Check the stack has it** — the version and build date in the **Deployment
   Info** section of the side navigation; a change on an unmerged branch is not
   demoable on a stack that does not run it.
3. **Propose three storyboards** and let the user pick one (`AskUserQuestion`).
4. **Write the chosen storyboard in full** into `scripts/demo_storyboards.yaml`
   and confirm it once ("record as written" / "change something").
5. **Prepare fixtures and rehearse unrecorded.** A meeting takes minutes to
   transcribe and summarize; the demo should open on a finished state, and every
   click should already have landed once before the recorder is running.
6. **Record**, one `mark --say` per chapter.
7. **Render, watch the pacing and click tables, re-take if needed.**
8. **Hand over**: the mp4, the docs entry draft, and the saved storyboard, and,
   for a `kind: full` demo, its executive cut.

Only steps 3 and 4 block on the user. Everything else runs to completion.

---

## Setup — one time, then never again

Assumes a **disposable dev stack, never one someone works in or one in
production use**. A demo uploads audio, creates meetings, can change settings on
the Configuration page and deletes its fixtures afterwards.

### 1. Install the browser MCP server (once)

```bash
claude mcp add chrome-devtools -- npx -y chrome-devtools-mcp@1.12.0 \
    --browserUrl http://127.0.0.1:9222 --redactNetworkHeaders
```

`--redactNetworkHeaders` matters: the session carries Cognito bearer tokens and
they would otherwise land in the transcript.

**Then restart Claude Code** — MCP servers load at session start, so the tools
are absent until it restarts.

### 2. Launch a debug Chrome with its own profile (once)

macOS:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
    --remote-debugging-port=9222 \
    --user-data-dir="$HOME/.cache/chrome-lma-demo" \
    --no-first-run --no-default-browser-check >/dev/null 2>&1 &
```

Linux with a desktop session: the same flags on `google-chrome` (or `chromium`).

Verify before going further — this must return JSON, not 404 and not nothing:

```bash
curl -s http://127.0.0.1:9222/json/version
```

**The dedicated `--user-data-dir` is mandatory, not a preference.** Chrome 136 and
later **silently ignore `--remote-debugging-port` on the default profile**: Chrome
starts normally, but the port never answers and nothing explains why. This is a
deliberate Chrome hardening, so do not offer "reuse your normal profile" as an
option; it does not work on any current Chrome. The consequence, worth telling the
user up front: **they sign in to the stack once in this profile.** The profile
persists, so it is a one-time cost, not per-run.

### 3. Get the stack URL and sign in

```bash
AWS_PROFILE=default ./scripts/ux_test_session.py url <STACK> --region <region>
```

`AWS_PROFILE=default` per CLAUDE.md; other profiles point at unrelated accounts.
The URL is the root stack's `ApplicationCloudfrontEndpoint` output. A stack is
invisible from the wrong region; if the name is not found the script lists the
stacks with LMA in their name that it can see.

Have the user open that URL in the debug Chrome and sign in as themselves. After
the first time the profile remembers it.

### A stack of its own for recordings

Record on a stack created for the purpose, not one people work in. An Admin's
lists (Meetings, Virtual Participants, User Management) show every account's
meetings and email addresses, and a clean stack has nothing in them but your
throwaway accounts and fixtures. Deploy one from the published template of the
build you want to show (`lma deploy --stack-name <STACK> --template-url <url>
--admin-email <address>`), or with `--from-code` for an unreleased change.
`AdminEmail` must match `^[\w.+-]+@([\w-]+\.)+[\w-]{2,6}$`, so
`example.invalid` is refused; `<name>@example.com` (also reserved, never
delivered) works and keeps a real address out of User Management. On such a
stack, step 3's sign-in as the user is not needed: record as `ux_test_session.py`
users, so only throwaway addresses are in frame, and delete the stack when the
videos are done.

### 4. Recording tools

`make ux-record-deps` — ffmpeg and ffprobe (from the system: `brew install ffmpeg`
or the distribution's package) and boto3 and Pillow
(`pip install -r scripts/requirements-ux-recorder.txt`) must all be present.

### Personas

Demos are recorded as the Admin persona unless the story is about what a regular
user sees. LMA has two roles (`docs/user-management.md`): **Admin**, the `Admin`
Cognito group, and **User**, a user in no group, who sees only their own meetings
and those shared with them, and no Configuration section. To record as a User:

```bash
AWS_PROFILE=default ./scripts/ux_test_session.py setup <STACK> --group User \
    --region <region>
# ... sign in as the printed user, prepare fixtures AS that user, record,
# then run the teardown command it prints
```

(`make ux-test-session STACK_NAME=<STACK> [REGION=…] [GROUP=User] [EMAIL_DOMAIN=…]`
is the same command.) This creates a real Cognito user with a known password in a live pool,
so **always run the teardown it prints** — nothing else expires that account;
`teardown <STACK> --stale` sweeps any whose teardown was never run. The stack's
app client is *not* modified: `admin-set-user-password --permanent` is a user-pool
admin API, and the browser signs in over SRP, which the UI client already allows.
A stack deployed with `AllowedSignUpEmailDomain` refuses addresses outside that
domain, including admin-created ones; pass `--email-domain <that domain>`. The
sweep matches only users on the domain it is given, so a user made that way is
swept by `teardown <STACK> --stale --email-domain <that domain>`.

A fresh User owns no meetings, so its fixtures have to be made while signed in as
it (or shared to it from the Admin account).

### Gotchas, all of them measured rather than assumed

- **Chrome 136+ ignores `--remote-debugging-port` on the default profile** —
  silently, so it looks like the flag worked. See step 2.
- **`--remote-debugging-port` has no effect on an already-running Chrome** either;
  a second launch hands off to the existing process and CDP stays off.
- **`chrome://inspect/#remote-debugging` does not work with this tool.** It opens
  the port but serves no HTTP discovery endpoints (`/json/version` → 404). Do not
  recommend it.
- **Never launch a second Chrome on a port another Chrome already holds.** They
  split across IPv4 and IPv6 on the same port number and the browser can hang.
  Check with `lsof -nP -iTCP:9222 -sTCP:LISTEN`.
- **The recorded tab must stay visible, unminimized and not covered**, with the
  tab in front. macOS stops compositing an occluded window and the screencast
  stops with it; `./scripts/ux_recorder.py status` says `tab visible False` when
  that happens. Do not resize the window mid-recording, and keep DevTools closed
  in that tab.
- **A locked screen records nothing.** Check
  `ioreg -l | grep CGSSessionScreenIsLocked` before every take; `Yes` means no
  frames. `caffeinate -dimsu` keeps an unlocked display awake but cannot unlock
  one, so ask the user to unlock it, or record from a headless Chrome.
- If `list_pages` reports it cannot connect, re-check step 2 rather than trying
  other flags.

### LMA-specific things to know before driving the UI

- **The UI is hash-routed**: pages are `<url>#/calls`, `#/stream`, `#/upload`,
  `#/virtual-participant`, `#/configuration/settings`,
  `#/configuration/user-management` and so on (`lma-ai-stack/source/ui/src/routes/constants.js`).
- **Some side-navigation links open a new tab.** Virtual Participant, Stream Audio,
  Upload Audio and Enroll My Voice are external links in the navigation
  (`components/common/navigation-items.js`), and the recorder follows only the tab
  it attached to. Reach those pages in the recorded tab with the MCP
  `navigate_page` to the hash URL, or attach the recorder (`--target`) to the tab
  the page opens in. Rehearsal is where you find out which.
- **The side navigation shows the stack name.** The Deployment Info section lists
  Stack Name, Build and Version. Read the version from it in step 2, then collapse
  the section before `start` so the stack name is not in frame.
- **Browser permission prompts are not in the video.** The screencast is the page,
  not the browser's own UI, so the microphone and tab-share prompts of Stream
  Audio happen off camera. That is an inference from how the screencast works, not
  something measured on this page; check it in rehearsal.
- **Live capture needs a live source.** Stream Audio needs a microphone or a tab
  playing audio, and a Virtual Participant needs a real meeting it can join. Both
  are better recorded as a finished meeting plus a short live chapter than as a
  long live session.

---

## Where the material comes from

Look in `scripts/demo_storyboards.yaml` first. If a storyboard already covers the
request, offer to re-record it (updated for the current version) as one of the
three proposals — a demo that exists for the previous release is the one most worth
refreshing. Each entry's `last_recorded` says
when it was last recorded and on which version; rehearse it again before recording,
since the product may have changed since. Never offer a `kind: exec-cut` entry as
a re-record: it has no footage of its own. Re-recording the demo its `cut_of`
names means making the cut again from the new footage and updating the cut's
`last_recorded` too.

### A changelog section

Read `CHANGELOG.md` — `## [Unreleased]` by default, or the `## [X.Y.Z]` section the
user names. Most entries link the doc that explains them; read those links, that is
where the user-visible behaviour is described. Then sort the entries:

- **Shows in the browser** — a new page, panel, control, column, state or message
  in the web UI. Demoable as-is.
- **Shows only in artifacts** — a field in a transcript download, a line in the
  summary, a CloudWatch dashboard widget, a CLI flag, a stack parameter. Demoable
  through the page that displays it (the meeting page, the Configuration page),
  or not at all.
- **Invisible** — IAM scoping, a Lambda's memory, a retry window. Not demoable.
  Say so in the proposal rather than silently dropping it; the user may want a
  slide instead of a video.

### A PR

Fetch it the way `.claude/skills/pr-review/SKILL.md` Step 1 does — `gh pr view`,
`gh pr diff` — but stop there. You are learning *what changed and why*, not
producing the six-question review. Read the PR description, the CHANGELOG hunk if
there is one, and the changed files under `lma-ai-stack/source/ui/` and `docs/`. A
PR with no change under either is usually in the "artifacts" or "invisible" bucket
above.

A PR's change is on the stack only if the stack was deployed from that branch or a
release that includes it. Compare the version and build time in Deployment Info
with the PR's head; if they do not match, report **blocked — not deployed** and
stop. Deploying is a separate task the user has to ask for.

### A named feature

"Demo meeting consent", "show how configuration profiles work". Read the feature's
page under `docs/` (`docs/INDEX.md` lists them) and, if one exists, the entry in
`docs/demo-videos.md` — an existing public video means the new one should show
what changed since, not repeat it.

---

## The shape of the story

The audience has to care about what LMA does before it hears about the controls.
A **full product demo** is a storyboard entry with `kind: full`: a meeting from
start to finish, about 6–10 minutes, built in this order. Set `kind: full` when
you plan one. An entry without `kind` is a feature demo, even when it follows a
whole meeting, as `lma-overview` does; it gets neither this full shape nor an
executive cut until its entry says `kind: full`. A feature demo (no `kind`,
2–4 minutes) keeps the same order but uses only the parts it needs. It still shows its feature live
and still names the safeguards it touches, but it skips the parts it has no use
for, such as a downstream consumer for a demo of sharing.

1. **The opening, about a minute.** Keep it to a minute; never let it run past 90 seconds.
   Record it as the storyboard's `hook` and its first one or two chapters, over
   the pages it names (the meeting list, the Configuration page's consent and
   retention settings, a meeting page). Each topic below gets one or two
   sentences of `say`, so the opening is paced to the voice like every chapter.
   - Say in a sentence or two what each part of the demo covers: joining and
     capturing the meeting, what the people running it see while it runs, what
     is kept afterwards, and how another app uses the record.
   - Give the value in one or two sentences: what LMA does for the people in the
     meeting and for the team that runs the project afterwards.
   - Name the safeguards, one sentence each: consent before anything is captured,
     the evidence kept of each reply, retention and deletion, who can see what,
     and the live view held until consent.
   - Say that features and safeguards are settings. Present the configuration
     shown as the recommended default, with its safeguards on. Say that it can
     be adjusted, for feedback and for different jurisdictions. Never let
     "configurable" sound like "compliance is optional".
   - Name the meeting platforms where it works the same way, and any where a
     control is not complete yet. For example, the Webex join cannot tell who
     is present, so an each-participant opt-in meeting there is never granted.
2. **The features, live.** Show LMA while the meeting is running, not only its
   results. Record the meeting page during the meeting: the transcript and the
   chat arriving, the consent record filling in, live guidance cards appearing,
   checklist items turning covered and the whiteboards filling. Plan the take so
   these happen on camera (see [Live meetings, unattended](#live-meetings-unattended)).
3. **What is kept afterwards.** Show what remains once the meeting has ended: the
   summary, the whiteboards, the links and attachments, the recordings and the
   consent record. Where the configuration deletes something, such as the
   transcript after the summary, show that it is gone and that the page says so.
4. **How another app uses it.** Show a downstream consumer reading the meeting,
   for example through the MCP server's `get_meeting_export`, and what it does
   with the result. Show it in a browser, like every other step: the consumer's
   own web page if it has one, or else the meeting's **Download › Meeting export
   (.json)** opened in a tab. The consumer is a fixture: set it up before
   recording, with an MCP API key of the recording persona, and import the
   meeting off camera if the import takes longer than about a minute.
5. **How it was done safely.** Only now, walk through the controls: the consent
   request and each reply's evidence, retention and deletion, roles and sharing,
   and the downstream app's own controls.

In a scripted meeting, the gaps that trigger a feature must sound natural: a
question someone defers, a vague answer ("about two hundred, and we'll need it
fast"), an action nobody takes on, a topic the agenda planned that never comes up.
A gap that sounds staged undermines the whole demo. Give the meeting what those
features measure against: a timed agenda, with minutes on every line, or a
`planned-minutes` label, and a checklist (see [Live
guidance](../../../docs/live-guidance.md)). Close every other gap in the script,
so that the cards that appear are the ones you planned.

Every full product demo also gets a **2–3 minute cut for executives**, made from
the same footage. It opens with the problem in one line and shows the main
features working. It covers safety and compliance in one or two sentences. It
has narration lines of its own, not trims of the long ones. `render` makes one video
per session and has no option to pick chapters, so make the cut from a copy of
the session directory after the full render. In the copy's `timeline.json`, for
each chapter the cut leaves out, delete that chapter's `mark` event, and put a
`pause` event at the time the mark had and a `resume` at the next mark the cut
keeps. When the cut leaves out the last chapter, add no `resume`: an unmatched
pause ends at `stop`. An event needs `seq`, `t` and `type`: give each new one
the next unused `seq`, the `t` (seconds, as the other events give it) of the
time it stands at, and `type` `pause` or `resume`, as `ux_recorder.py pause`
and `resume` record them. `render` drops the paused frames. A `mark` left inside a pause still
becomes a frozen segment of its own, so the mark has to go too. In the copy's
`narration.md`, delete the headings and lines of the chapters left out, so
`render` does not synthesise them. Set the copy's `timeline.json` `session.title`
and `subtitle` to the cut's own, and fill in the copy's `demo.md` Key takeaways
with the `-exec` entry's `takeaways`, so the title card and the end card are the
cut's. Write the cut's own
lines in the copy's `narration.md`, check the copy with `render --dry-run` (its
pacing table should list only the kept chapters), and then render it. Add it to
`scripts/demo_storyboards.yaml` as a complete storyboard entry of its own,
`<id>-exec`: copy the full demo's entry, set `kind: exec-cut` and `cut_of: <id>`
so a later run reads it as a cut of that demo's footage and does not plan to
record it, keep only the chapters the cut keeps (at least three), and give each
its own `say` line. Give the cut its own
`duration_target` (2–3 minutes), `hook`, `closing`, `takeaways` and
`last_recorded`. `make
test-ux-recorder` checks every entry for all its fields. It gets its own `demo.md` and `docs-entry.md`,
and its own line in the report.

## Proposing three storyboards

Three *different* demos, not three lengths of the same one. Good axes to vary:

- **One feature, deep** — the single most visible change, start to finish.
- **What's new in this version** — a 3–4 minute tour touching several entries,
  one chapter each.
- **A person's job** — someone getting something done (a meeting owner sharing a
  summary, an administrator changing a setting for everyone) where the new
  features appear as they are needed, not as a list.

For each proposal give: a working title, who it is for, the one-sentence hook, 4–7
chapters as one line each, the fixtures it needs and how they will be made (see
Fixtures below), an estimated running time (2–4 minutes is the target, 6–10 for a full product
demo), and what it
deliberately leaves out.

Rules for a proposal to be honest:

- Everything in it is **deployed on the stack** (step 2) and **reachable in the
  browser** by a persona you can sign in as. A downstream consumer is shown in the
  browser too (see [The shape of the story](#the-shape-of-the-story)).
- Its fixtures are made from shipped or synthetic audio, unless the user has
  already agreed otherwise (see Privacy).
- A wait longer than about a minute is either done before recording or covered by
  `pause`. A proposal built around watching a meeting being summarized is a weak
  one.

Present them with one `AskUserQuestion`, three options, the outline as each
option's preview. Put your recommendation first and say why in a sentence. The
user may pick, combine, or bring their own; take whatever they say and move on.

---

## Writing the storyboard

Expand the pick into an entry in `scripts/demo_storyboards.yaml` — the header of
that file documents the fields. The parts that matter most:

- **`chapters[].say`** is the narration, one or two sentences each. It is spoken
  before the action lands, so it says what the person is about to do and why it
  matters, in first person plural and present tense: "We share the meeting with a
  colleague, who can read it but not change it." Name the feature the way the docs
  name it. Never say click, uid, stack, id, or an email.
- **`chapters[].do`** is what you will actually do in the browser, precise enough
  to rehearse from.
- **`takeaways`** are the 3–5 lines that become the end card. Write them as
  claims a viewer takes away, not as a table of contents.
- **`fixtures`** lists what must exist before recording and how you will make it.
- **`not_shown`** is the honest boundary — the entries you left out and why.

Show the storyboard to the user and ask once whether to record it as written. If
they have already said "just go", do not ask again.

A storyboard is the only file under version control a demo run touches. It holds no
meeting content, account ids or names, so it is safe to commit; commit it with the
change it demonstrates, or on its own if the demo is of a past release.

---

## Fixtures and rehearsal

### Making a finished meeting

Most demos open on a meeting that has already ended, with its transcript and
summary. Ways to make one, from simplest:

- **Upload Audio with the shipped call recording.** On the Upload Audio page
  (`#/upload`), upload `utilities/load-simulator/lma_load/fixtures/stereo-demo-call.wav`
  — a real two-speaker call, about five minutes, one speaker per channel — with a
  neutral meeting topic. Wait until the meeting is *Ended* and the summary has
  appeared. This is the default fixture.
- **Several voices on one channel**, to show speaker separation: synthesize each
  turn with a different Amazon Polly neural voice (16 kHz PCM, each turn above
  about 2.5 seconds), concatenate the turns into a WAV, and upload it with
  **Diarize speakers** checked. `integ-tests/voice_enrollment_probe.py`
  (`_synthesise`) shows the Polly call.
- **A meeting captured over the Stream Audio WebSocket**, as a browser would
  stream it: `integ-tests/ws_stream_probe.py` streams the same shipped WAV in real
  time. Call its `run_probe()` (the script's own `__main__` deletes the meeting
  afterwards, which a fixture does not want). It needs a Cognito user's
  credentials and `integ-tests/requirements.txt`; see `.claude/skills/integ-tests/SKILL.md`.
- **A named business meeting, synthesized.** The shipped call is a car
  dealership phone call, which does not fit a meeting titled "Mobile app
  planning". For a meeting with a topic, write the conversation, synthesize each
  turn with a Polly neural voice (`meeting_guest.synthesize_conversation` does
  this for mono), and upload it with **Diarize speakers** checked. Speakers are
  named from their introductions only for live meetings; name an upload's voices
  in the Speakers panel. Read the summary before narrating it.
- **A live meeting without Google Meet**, for anything that only happens while a
  meeting is in progress (live guidance, whiteboard updates, the live
  transcript): stream a stereo WAV (channel 0 the LMA user, channel 1 everyone
  else) over the Stream Audio WebSocket at real-time pace, as the throwaway
  user, under a readable CallId. `integ-tests/ws_stream_probe.py` has the token
  minting and the START/END frames, but its `_stream_wav` paces at twice real
  time and names the meeting `ws-probe-…`; reuse the pieces with your own loop.
  A scripted stream has no consent step, so either the deployment's consent mode
  is Off for the take, or the meeting shows the no-consent-step warning.
- **A meeting with shared-screen key frames**: `integ-tests/desktop_video_probe.py`
  streams Polly-narrated synthetic slides with video and leaves the meeting in
  place, so the Shared Screen panel has frames to show.

- **A live meeting with a Virtual Participant**, for demos of the VP, the
  meeting chat or the live meeting page: `scripts/meeting_guest/meeting_guest.py`
  starts a scripted guest in a Google Meet meeting from the stack's own VP image
  (no local browser can join Meet as a guest):
  `meeting_guest.py start --stack <stack> --meet-url <link> --name "Conference Room 4"`,
  `wait`, and drive it with `chat "<text>"`, `present ["Title: item, item"]` (one
  slide, or the demo deck), `unpresent` and `shot <file>`; `leave` stops it and
  deletes its files. A VP leaves a meeting it is alone in after about a minute, so
  keep the meeting occupied (see
  [Live meetings, unattended](#live-meetings-unattended)). Its audio plays
  once, from the moment it is in the call and unmuted, after `--lead-in` seconds
  of silence (default 60), or after whatever silence your own `--audio` WAV
  starts with: set it to cover the time until the VP is in. With
  `--start-audio on-command` it waits for `playat <epoch_ms>` instead. The
  meeting needs open access; Meet turns guests and VPs away often (see below). If
  the host is presenting, the VP keeps key frames of their screen, so ask them to
  stop before recording.
- **A meeting of several scripted people**: build one track per speaker with
  `scripts/synthetic_meetings/speaker_tracks.py` and run the meeting from a
  storyboard with `scripts/meeting_guest/run_takes.py`, which handles the guests'
  joins, the consent replies, timed chat and slides, the summary and a report.
  See [scripts/meeting_guest/README.md](../../../scripts/meeting_guest/README.md),
  including what an each-participant Opt-in meeting needs from its attendees.

Check two settings on the Configuration page first: **Retention › Delete the
transcript after the summary** must be Off (the default) or the transcript is gone
before you record, and a meeting made as the Admin is not visible to a User
persona unless shared.

### Rehearsal

Do this before `start`, every time:

1. **Create the fixtures** as above. The demo opens on the finished result; it
   does not watch the summary being written.
2. **Walk every chapter once, unrecorded.** Take a `take_snapshot` at each step so
   you know the element you will click and what the page does next. This is where
   you find the flash message that shifts the table, the link that opens a new
   tab, the modal that needs a scroll, the button that is disabled until something
   loads.
3. **Clear the state you disturbed.** Do a real page reload, not a hash
   navigation: flash messages survive route changes and will otherwise sit in your
   first chapter. Collapse Deployment Info. Then take a screenshot, not a DOM
   query, to confirm what is on screen before `start` — the side navigation's
   open state, in particular, is easy to misread from the DOM.
4. **Keep the context small.** `take_snapshot` of a long transcript costs
   thousands of tokens each time. Save it to a file and grep for the uid you need:
   `take_snapshot --filePath scratch/…/snap.txt` then
   `grep 'button "Share"' snap.txt`.

If a step **does not work** during rehearsal, the demo stops here. Report it as
functional breakage — *steps → observed → expected*, with the stack's version and
the persona — and do not record around it. A demo that hides a broken step is
worse than no demo.

### Live meetings, unattended

Learned the hard way over a night of recording ten videos against one Google
Meet with nobody watching. Each of these cost at least one wasted take.

**Keeping the meeting open**

- **Hold the Meet open with a silent guest for the whole session.** Start one with
  a WAV of silence, a neutral name and a long `--max-minutes`:
  `meeting_guest.py --state guest-keep.json start --stack <stack> --meet-url <link> --name "Meeting host" --audio silence.wav --max-minutes 720`.
  Run it from a small loop that checks the ECS task every minute and starts a new
  guest when it stops. An empty meeting refuses joins, and a VP alone leaves.
  The guest is a visible tile in every video; name it as a plausible attendee.
- **Give every guest its own `--state` file** (`guest.json`, `guest-r.json`,
  `guest-keep.json`), or a second `start` overwrites the first one's state and
  you can no longer send it chat or stop it.

- **A guest's commands stop after four hours.** Its presigned URLs expire, and a
  guest still in the call silently ignores `chat`. Start guests with
  `--max-minutes 230`, and restart any guest a take needs to type before its
  four hours are up; a keepalive loop that only restarts stopped tasks will not
  notice.
- **A speaking guest's audio plays once, from the moment it is in the call** (or
  from its `playat` time, with `--start-audio on-command`).
  Give it 20 minutes or more of speech (repeat the conversation), so whatever
  window capture is allowed in always has speech. A meeting whose transcript is
  empty gets no summary, and everything after the summary (retention, shared
  views, downloads) has nothing to show.

**Getting into the meeting**

- **Meet refuses joins often.** Both the scripted guest and the VP get "You can't
  join this video call" or "not admitted" on roughly half their attempts, in
  bursts. Retry with 20–45 seconds between attempts, up to five or six times,
  and close a failed VP's session ("Got it — close Virtual Participant session")
  before the next one.
- **Order: VP first, then the speaking guest.** With the meeting held open, launch
  the VP, wait until it is ACTIVE, then start the guest whose WAV carries the
  conversation. Its lead-in counts from when it is in the call (`--start-audio
  on-join`), so a few seconds is enough; or start its audio on command with
  `playat` once consent is granted. The reverse
  order wastes the conversation whenever the VP is refused.
- **Join off camera.** Do the VP launch, its retries, and the guest's join inside
  `pause`/`resume`, or launch before `start` and show the participant's
  **Launch settings** instead of the join. A refusal mid-take then costs minutes,
  not the take.
- **A wait for ACTIVE must fail loudly.** One take polled for ACTIVE, ran out of
  attempts, carried on, and picked up the *previous* meeting by name: the video
  showed a finished meeting as live and a failed VP's page. Throw when the VP
  never reaches ACTIVE (or reaches FAILED or COMPLETED), and read the meeting ID
  from the VP you launched, not "the newest meeting with this name".
- **Two VPs in one meeting:** `lma vp create --stack-name <stack> --name "<meeting name>" --as-user <email> --platform google_meet --id <code> --no-wait`
  for each user, then poll `lma vp get --id <id> --json` for `ACTIVE`. Chat
  commands address one by its user's name (`LMA jordan leave`).

- **A refused Virtual Participant is replaced, not retried.** On the Lambda
  MicroVM launch type Meet often shows the VP its sign-in wall
  (`MANUAL_ACTION_REQUIRED` with `LOGIN_REQUIRED`, then `FAILED`). Launch a new
  Virtual Participant for the same meeting, 30 seconds apart, up to five or six
  times. A consent given in advance for the organizer's meetings covers every
  replacement; one for a single Virtual Participant (`?vp=`) does not.
- **Under Opt-in a joined VP is `JOINED`, not `ACTIVE`,** until consent is
  granted. A wait that accepts only `ACTIVE` launches a second VP into the same
  meeting.

**Driving the meeting from the script**

- **Trigger on transcript text, not on the clock.** Wait until the visible
  transcript contains a phrase from the line you need ("trade-offs", "check my
  notes"), then act. Read the *visible* tab panel
  (`[...document.querySelectorAll('[role=tabpanel]')].find(e => e.offsetParent)`):
  the first `[role=tabpanel]` in the DOM is the hidden Summary tab, and one take
  waited ten minutes for text that was already on screen.
- **Write pauses into the conversation.** When the narration has LMA answer
  between two lines ("let me check my notes"), put 30–50 seconds of silence there
  in the WAV. Assistant answers take 15–40 seconds; without the gap the meeting
  races past the moment.
- **Wait for an answer by counting it.** Before asking, count the chat panel's
  "Complete" markers; the answer has arrived when the count goes up. Quick actions and
  chat buttons are in the chat frame's row (`#suggestionsContainer`); one that
  does not fit is hidden there and listed in the **More** menu (`#moreMenu`),
  so click **More** and then its menu item rather than the hidden button.
- **Write the narration after you have seen the answer.** Mark a live answer's
  chapter with a placeholder `--say`, read the answer from the session's frames
  afterwards (`timeline.json` maps each mark to a frame), and replace the
  placeholder in `narration.md` before rendering. Narrating a predicted answer
  is narrating something that did not happen.
- **Typed consent must be the whole message; an objection need not be.** Have the
  guest type exactly `I consent`; a sentence containing an objection phrase
  ("I object to this being recorded") is an objection. Stacks built before
  #1109 needed the exact phrase for an unaddressed objection too; check
  `classifyChatReply` in `consent-matcher.ts` for the deployed rule.
- **Each-participant opt-in waits for everyone present**, including a muted human
  host and the silent keepalive guest, who never reply. To show consent being
  granted live, use the owner-attests rule (the owner's **Attest that everyone
  agreed** in the Consent section) or have every guest type its consent.

- **On Google Meet, an attendee counts once seen.** The VP knows how many people
  are present, and their names only from who speaks or chats. Have every guest
  that has a consent given in advance type a greeting, or it stays an
  unidentified participant. When the count goes up, everyone must be seen again
  (a second greeting) before an each-participant Opt-in grants. The "Consent
  given in advance is on record for …" line names only the attendees matched
  when it is posted; one matched later is recorded but not named, so say so in
  the narration.
- **Your API helpers' token expires after about an hour.** A helper that reads
  the signed-in page's token gets `Token has expired`; reload the page and
  retry.

**Keeping the frame clean**

- **The side navigation's Deployment Info section re-opens** on every reload and
  after some saves, with the stack name in it, and a mouse click to collapse it
  draws a click ring. Hide it instead: an init script
  (`page.addInitScript`) that adds a style rule and, on an interval, marks the
  section's `<li>` hidden. Navigate between pages by changing `location.hash`
  rather than reloading, so the page never repaints with it showing. Check every
  video with a contact sheet of the navigation area (`ffmpeg … fps=1/2,crop=…,tile=…`).
- **Escape closes a dialog**, not just the popup inside it: do not press Escape to
  dismiss a date picker in the Create Virtual Participant form.
- **Create profile copies the selected profile, or else the open one.** Reload the
  page before selecting, or a stale selection makes the copy from the wrong
  profile; check the "Created … as a copy of …" message.
- **Translate remembers its last language**: the control is "Translation language
  French" after the first use, not "Choose a language".
- **The Troubleshooting page's description contains "root cause"**; wait for the
  answer's **Root Cause** heading with an exact match.

- **Whiteboard diagrams need room.** A panel is half the page wide and a
  left-to-right flowchart shrinks to a sliver; ask for `flowchart TD` in the
  whiteboard's instructions, and close the meeting assistant panel before
  recording. For several live updates in a short meeting, set **Meeting
  Assistant › Whiteboards › Seconds between runs** to 60 for the take and say so
  in the docs entry.

**Before each re-take**

Reset what the last take changed, or the second take shows a different story:
**Speakers › Actions › Clear all names** for a naming chapter, a regenerate for a
summary that was hand-edited, a deleted profile for a "save as new profile"
chapter, a cancelled schedule for a scheduling chapter. Remove an aborted
session directory by its literal path; `rm -rf $(ls -td … | head -1)` is refused
by the harness, and rightly.

**The stack**

- **A stack cannot read another stack's integration secret.** Pointing
  `TavilyApiKeySecretArn` at a secret another LMA stack created left web search
  answering "the search API key couldn't be read". Pass each stack its own key
  (the `TavilyApiKey` parameter), then check one web search answer names its
  sources before relying on it on camera.
- **`lma deploy --from-code` on a Mac with Finch** needs
  `DOCKER_HOST=unix:///Applications/Finch/lima/data/finch/sock/finch.sock` and
  `SAM_SKIP_PULL_IMAGE=true`; without the second, `sam build --use-container`
  hangs on the image pull.
- **A defect found while rehearsing is fixed, deployed and re-rehearsed** before
  anything is recorded around it; ask for the fix as its own PR.

---

## Privacy — say it once, before recording

A demo is made to be shared, and a recording of a live stack shows real meetings,
real meeting titles and transcripts, the signed-in user's email in the top
navigation, the stack name in Deployment Info, and whatever else is on screen. The
video does not show the page URL (the screencast is the page, not the browser
chrome), but nothing on the page is redacted: a password revealed by a
show-password toggle is in the video. Polly receives only the narration text you
wrote; frames never leave the machine.

The session directory holds more than the video. Every click is logged, with a
label, in `events.jsonl` and `timeline.json`, and `render` prints the same labels in
its click table and warnings. A click on a form field, an editable region
(`contenteditable`, or a `textbox`, `searchbox` or `spinbutton` role) or a
`combobox` is labelled by what names the field — its `aria-label` or
`aria-labelledby` text, its `<label>`, its placeholder, or its name, type or role,
never by text inside it — so a click on a filled password field is logged as the
field's label, not the password. Any other click is labelled by the page's own
text, which can repeat what was typed or chosen: the current choice on a dropdown's
trigger button (Cloudscape's Select trigger is a plain button), a date picker's
calendar button, a token for a chosen option or filter, or an autosuggest option
reading `Use: "…"` with the typed value in it. A click made while paused is logged
with no label and no position, and left out of the video and the click table, so a
`pause` around a sign-in keeps what was clicked out of the click log as well as the
video. The session also records the tab's address, in `session.json`,
`timeline.json` and `recorder.log`, and its title, in `session.json`.

Default to shipped and synthetic audio (see Fixtures). If the storyboard needs
anything else — a meeting already on the stack, a real recording — tell the user
exactly what will be in frame and ask once. If they confirm, record it and repeat
the caveat when you hand over the path. Everything lands under
`scratch/ux-recordings/` (gitignored); **never commit the session directory, the
video included, or attach any of it to a PR**, and do not paste `render`'s click
table or warnings into anything you share. The one exception is the finished
`demo.mp4` the user chooses to publish: the user, not you, drags it into a GitHub
comment box to get its asset URL for `docs/demo-videos.md` (step 5 under After
stop), and nothing else from the session goes with it.

---

## Recording

```bash
./scripts/ux_recorder.py targets                     # find the tab; MCP page ids are not these ids
./scripts/ux_recorder.py start --kind demo --stack <STACK> \
    --title "Sharing a meeting summary" --subtitle "Version 0.4.0" \
    --url-contains cloudfront \
    --say "<the hook — one or two sentences>"

# before EACH chapter:
./scripts/ux_recorder.py mark "<chapter label>" --say "<chapters[].say>"
#   ... then the MCP clicks / fills for that chapter

./scripts/ux_recorder.py pause      # around any wait you could not pre-empt
./scripts/ux_recorder.py resume

./scripts/ux_recorder.py stop --say "<the closing line: the takeaway and where to read more>"
```

`--kind demo` is what makes this a demo: no persona on the title card, the
`--title` and `--subtitle` lines instead of the stack name, a **Key takeaways** end
card read from `demo.md`, and `demo.mp4` / `demo.srt` as the outputs. The session
directory is `scratch/ux-recordings/demo-<title>-<timestamp>/`. Without `--kind
demo` the recorder makes a UX review instead (stack and persona on the title card,
the Findings of a `review.md` on the end card); this skill does not use that mode.

`targets` lists the debuggable tabs; the MCP's `list_pages` ids are **not** these
ids. Pick the tab by a URL fragment (`--url-contains cloudfront`) or by the id
`targets` prints (`--target`).

`mark` goes **before** the action: the renderer holds the frame until the narrator
has started, then the click lands. A mark without `--say` still starts a chapter.
Use the MCP `click` for anything the viewer should see happen — a programmatic
`element.click()` from `evaluate_script` fires no mousedown, so the cursor overlay
draws nothing and Cloudscape popovers ignore it. Scrolling a long transcript with
`scrollTo({behavior: 'smooth'})` from a script is fine and reads well on camera.
Keep the pace of a person watching, not of the model driving — one idea per
chapter, five to eight chapters, and `take_snapshot` (not screenshots) between
actions so nothing flashes on screen that the viewer should not see. The recorder
captures what the tab shows continuously, and every mark also takes a frame.

**Clicks are drawn where they landed.** The cursor overlay reports each mousedown
with its coordinates, the element under the pointer and whether that element was
interactive. In the video each click is shown as a ring and pointer composited onto
the **last frame before the click**, held for `--click-hold` seconds (0.7) before
the page changes — a single-page app reacts within tens of milliseconds, so a
marker drawn live would land on the destination page. A marker away from the
element you meant is therefore the automation missing, not a drawing error, and the
timeline names what it hit. `status` counts clicks that hit nothing interactive;
`render` prints the click table. In a demo, a click on the wrong element is a
re-take, not a footnote — re-record the whole demo (it is a few minutes) rather
than ship a ring drawn on the page header.

### How the video is paced

The recorder receives a frame only when the screen changes, so your thinking time
between steps costs nothing. `render` clamps idle gaps, drops paused stretches,
holds each mark's frame while the voice starts, never fast-forwards past 3×, and
settles on the final state before the next chapter. Narration is Amazon Polly's
generative engine (Ruth by default; Matthew, Stephen, Danielle, Joanna, Salli,
Tiffany also work). Captions are embedded as an English subtitle track — toggled
in the player (QuickTime: View → Subtitles; VLC: Subtitle menu) — and written to
`demo.srt`; `--no-captions` leaves the track out.

### Narration style

The opening line is the hook: what the viewer will be able to do after watching.
Each chapter says the *why* before the *what*. The closing line states the
takeaway and names the doc to read. No stack names, ids, emails, selectors or the
word "click". No findings and no hedging — a demo shows what the product does; if
something needs a caveat, it goes in `not_shown` and the docs entry, not the voice
track. The one exception is the opening of a full product demo. It names, as a
plain fact in one sentence, any meeting platform where a control is not complete
yet (see [The shape of the story](#the-shape-of-the-story)).

**One idea per sentence; join clauses only when they are about the same thing.** A
narrator who pairs two unrelated facts with "and" sounds machine-written, because
people do not talk that way. "It's a prototype, and the customer is made up" is
two separate statements: say one of them, or give each its own sentence. "And" is
right only when the second clause continues the first, for example "Priya objects,
and LMA stops recording at once", where the second clause is the result of the
first.

The same goes for a second fact tucked in after a comma as a bare noun phrase. "We
start in FDE Discovery, the app a pod uses before the contract is signed" makes
the listener work out how the second half relates to the first. Spoken aloud, that
reads as compressed writing, not speech. Give the second fact its own sentence:
"We'll start the demo in the FDE Discovery app. FDE teams use it in the discovery
stages, before the customer contract is signed." Alternatively, connect it with an
explicit bridge such as "which is", "where" or "because": "We'll start the demo in
the FDE Discovery app, which is what's used before the customer contract is
signed." Spell out shorthand like "pod" when you do.

Before recording, read every `say:` line in the storyboard aloud, along with every
line of `narration.md` you edit. Check each "and", ";" or ", but" that joins two
clauses, and each comma followed by a noun phrase that describes what came before
it. If two clauses would still make sense in the other order, or with "also"
between them, they are separate facts: split the sentence, or cut the one the
viewer does not need. If a noun phrase after a comma adds a fact, make it its own
sentence or open it with "which is".

---

## After stop

1. Fill in `<session>/demo.md` — the skeleton is there: **Storyboard** (chapter
   labels), **Key takeaways** (3–5 indented lines; `render` puts the first five on
   the end card), **Fixtures**, **Not shown**.
2. Optionally edit `<session>/narration.md`; only changed lines are re-synthesised.
3. `AWS_PROFILE=default ./scripts/ux_recorder.py render --voice Ruth --dry-run`
   first. It prints the pacing table: a chapter silent for more than a few
   seconds, or sitting at the 3× speed ceiling, wants a longer narration line or a
   `pause` next time. The narration can still be lengthened now: edit that
   chapter's line in `narration.md` to describe what the footage shows (the video
   is paced to the voice, so a longer line means less speed-up), then re-run the
   dry run.
4. `AWS_PROFILE=default ./scripts/ux_recorder.py render --voice Ruth`, then watch
   the mp4 length against the target and check the click table. Beside the mp4:
   `demo.srt`, `segments.json` (the chapter table, also written into `demo.md`)
   and `timeline.json`.
5. Write `<session>/docs-entry.md` — a ready-to-paste section for
   `docs/demo-videos.md` in the shape that page documents:

   ```markdown
   ### <Title>
   <One paragraph: what it shows and why it matters, in the voice of the existing entries.>

   **Duration**: ~<m> minutes

   <ASSET_URL — upload demo.mp4 by dragging it into a comment on a GitHub PR or issue in this repo, then paste the https://github.com/user-attachments/assets/... URL here>

   **Related Documentation**: [<Doc title>](./<doc>.md#<anchor>)
   ```

   Say which heading of `docs/demo-videos.md` it belongs under, or that it needs a
   new one (added to that page's table of contents). The upload itself is manual:
   GitHub only mints asset URLs from a comment box, so the skill drafts the entry
   and the user attaches the file. The README embeds one headline video at its
   top; whether a new demo replaces it is the user's decision, not yours.
6. Update the storyboard's `last_recorded` with the date and the version shown in
   Deployment Info.
7. For a full product demo (`kind: full`), make the executive cut from a copy of the session
   (see [The shape of the story](#the-shape-of-the-story)), with its own `demo.md`
   and `docs-entry.md`.
8. Delete the fixtures you made (meetings, and any setting you changed), and run
   the `ux_test_session.py teardown` command if you created a user.

---

## Reporting

```
Demo — <title>, <date>
Source     CHANGELOG [Unreleased]: <entries> | PR #<NN> | <feature>
Stack      version <X.Y.Z> (build <date>), <persona>
Video      scratch/ux-recordings/demo-<...>/demo.mp4   <m:ss>, <N> chapters — not for commit
Captions   demo.srt   Chapters in demo.md
Docs entry scratch/ux-recordings/demo-<...>/docs-entry.md → docs/demo-videos.md, under "<heading>"
Storyboard scripts/demo_storyboards.yaml → <id>
Exec cut   scratch/ux-recordings/demo-<...>-exec/demo.mp4   <m:ss> (a full product demo only) → <id>-exec

Fixtures   <what was created, and that it was cleaned up>
Not shown  <entries left out, and why>
Seen on the way  <anything broken or odd during rehearsal, in steps → observed → expected form>
```

Repeat the privacy caveat if the recording shows anything beyond shipped or
synthetic fixtures.

## Don't

- **Don't record before rehearsing.** The first time a click lands must not be on
  camera.
- **Don't demo around a broken step.** Stop and report it.
- **Don't narrate findings.** The video shows; the docs entry and `not_shown`
  qualify.
- **Don't show what is not deployed.** Blocked is a valid result; invented is not.
- **Don't commit anything under `scratch/`**, and leave uploading the mp4 to the
  user (step 5 under After stop).
- **Don't hide, minimize or resize the recorded tab** while recording, and don't
  record with DevTools, a bearer token or the Deployment Info stack name in frame.
