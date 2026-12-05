# Scripted Google Meet guests and simulated meetings

Tools for putting scripted people into a real Google Meet meeting that an LMA
Virtual Participant (VP) has joined, for demo recordings, rehearsals and the
end-to-end integration tests:

| File | What it does |
|------|--------------|
| `meeting_guest.py` + `guest.mjs` | One scripted guest: joins a Meet under a name, plays a WAV as its microphone, and follows commands (chat, share a slide, start its audio at a given time, screenshot, leave). |
| `../synthetic_meetings/speaker_tracks.py` | Turns a conversation script into one mono WAV per speaker, all on one timeline. |
| `run_takes.py` + `mcp_client.py` | Runs one or more simulated meetings ("takes") from a storyboard: several guests, the consent step, timed chat and screen-share steps, the summary and a report. |
| `fixtures/` | A made-up two-take storyboard and conversation script (fictional people and company, `example.com` links). |

Everything here is for a development or demo stack. Use made-up names and content.

## Prerequisites

- **A deployed LMA stack** with the Virtual Participant, and AWS credentials for
  its account (`AWS_PROFILE`, `AWS_REGION`) that can run ECS tasks, register a
  task definition, read and write the stack's recordings bucket, read CloudWatch
  Logs and call Amazon Polly.
- **Python** with `boto3` and `PyYAML` (the repo's `.venv` from `make setup` has both).
- **A Google Meet link with Open access** (Host controls › Meeting access ›
  Open), so guests and the VP join without being admitted. A recurring Calendar
  event's link does not expire.
- **For `run_takes.py`, an MCP API key** for the stack: create one on the MCP
  Servers Configuration page (see [MCP API Key Authentication](../../docs/mcp-api-key-auth.md))
  and save it, outside the repository and readable only by you, as JSON:
  `{"endpoint": "<the MCPServerApiKeyEndpoint output>", "keyValue": "<key>"}`.
  The runner reads it with `--key-file` and never prints the key.
- **Keepalive guests.** A VP alone in a meeting leaves after about a minute, and
  an empty meeting turns joins away. Hold the meeting open with one or two
  silent guests for the whole session, each with its own state file:

  ```bash
  python3 scripts/meeting_guest/meeting_guest.py --state scratch/meeting-takes/guest-keep.json \
      start --stack <stack> --meet-url <link> --name "Meeting host" --audio silence.wav --max-minutes 230
  ```

  A guest's presigned URLs last four hours; restart a keepalive *between*
  takes, before then, never during one (see the consent rules below).

## One guest: `meeting_guest.py`

The guest is a one-off ECS task started from the stack's own VP image, so it
joins from AWS with the same browser the VP uses. Its task definition has **no
task role**: the browser holds no AWS credentials, and its audio, commands and
screenshot move through presigned URLs under `meeting-guest/` in the recordings
bucket, which `leave` deletes. State is kept in `--state` (default
`.meeting-guest.json`); give every guest its own.

```bash
meeting_guest.py start --stack <stack> --meet-url <link> [--name "Conference Room 4"] \
    [--audio talk.wav] [--lead-in 60] [--start-audio on-join|on-command] [--max-minutes 90]
meeting_guest.py wait                   # in_call, gave_up, stopped or timeout
meeting_guest.py chat "<text>"
meeting_guest.py present ["Title: item, item"]
meeting_guest.py unpresent
meeting_guest.py playat <epoch_ms>
meeting_guest.py shot screenshot.png
meeting_guest.py probe | tiles          # diagnostics, written to the task log
meeting_guest.py leave                  # leave, stop the task, delete its S3 objects
```

| Command | Effect |
|---------|--------|
| `chat <text>` | Sends the text in the meeting chat. |
| `present [<Title: item, item>]` | Shares one slide made from the text (a heading, then one bullet per comma-separated item); with no text, a three-slide demo deck, a slide every 45 seconds. |
| `unpresent` | Stops sharing. |
| `playat <epoch_ms>` | Plays the WAV from that absolute time, so several guests speak on one timeline whenever each joined. |
| `shot` | Saves a screenshot of the guest's window. |
| `probe` | Logs the controls that could carry the participant count. |
| `tiles` | Logs every participant tile (`[data-participant-id]`) with its labels, the People count, and anything labelled present, screen or share. This is how to see how Meet marks a presentation: a tile whose controls name "*name*'s presentation". |
| `leave` | Leaves, stops the task and deletes its files. |

**When the audio starts.** With `--start-audio on-join` (the default) the guest
plays its WAV as soon as it is in the call and its microphone is on; it logs
`IN CALL` once playback has started. The synthesized default conversation (two
Amazon Polly voices) starts after `--lead-in` seconds of silence, which should
cover the time until the VP is in. With `--start-audio on-command` the guest
waits, silent, for `playat`; `run_takes.py` uses this.

### How the guest behaves in Meet

- **Media come from the page, not from Chrome's fake capture device.** Chrome's
  `--use-fake-device-for-media-stream` also replaces every screen or tab capture
  with its green test pattern, so a guest using it could never share a readable
  screen. Instead an init script on the browser context supplies everything:
  the microphone is a Web Audio stream (`window.__lmaPlayAt(epochMs)` fetches
  the WAV, served by a route on `**/__lma_guest_audio.wav`, and starts it at
  that time); the camera is a blank canvas (it is turned off in Meet anyway);
  `enumerateDevices` is stubbed; and `getDisplayMedia` returns a canvas of the
  slide, drawn large and dark on white so LMA's key-frame text recognition
  reads it. The script and the route are on the context, not the page: a
  page-level route did not answer the WAV's fetch and the guest played silence.
- **Meet presents only a track that describes itself as a shared tab.** The
  share's video track reports `displaySurface: 'browser'` (with its size, frame
  rate, `logicalSurface` and `cursor`) from `getSettings()` and
  `getCapabilities()`, has a label and `contentHint = 'detail'`. Without these,
  Meet accepted the stream but never presented it; with them it shows
  "*name* is presenting" and a presentation tile.
- **Meet mutes a guest who joins a call that already has several people.** The
  guest turns its microphone on after joining and again before every `playat`.
- **Meet refuses many anonymous joins** ("You can't join this video call"). The
  guest retries with backoff, up to six attempts, then logs `GAVE UP`;
  `run_takes.py` starts a new task for a guest that gave up, up to four tasks.

## Building speaker tracks: `speaker_tracks.py`

```bash
AWS_PROFILE=default python3 scripts/synthetic_meetings/speaker_tracks.py \
    scripts/meeting_guest/fixtures/conversation.txt --out-dir scratch/tracks/kickoff \
    [--lead-in 5] [--repeat 2 --gap 20] [--min-pause 1.5] [--shift "Sam Okafor=-0.5"]
```

The script has a `voice NAME = PollyVoice` line per speaker and one
`speaker | line | pause` line per turn (the pause, the seconds of silence before
the turn, defaults to 0.7). Each speaker gets `<slug>.wav` (16 kHz mono) holding
only their turns, with silence where others speak, and `timeline.txt` lists when
each turn starts. `--repeat` and `--gap` make the audio outlast the capture
window, `--min-pause` keeps voices from overlapping if one guest's audio starts
a little late, and `--shift` moves one speaker's turns. Speech is cached under
`~/.cache/lma-synthetic-meetings/`. Write pauses of 30 to 50 seconds where the
meeting should give the assistant time to answer.

## Simulated meetings: `run_takes.py`

```bash
python3 scripts/meeting_guest/run_takes.py storyboard.yaml --check     # no AWS
AWS_PROFILE=default python3 scripts/meeting_guest/run_takes.py storyboard.yaml \
    --key-file ~/.lma/mcp-api-key.json [--take kickoff] [--work-dir scratch/meeting-takes]
```

The runner does not start the VP. Each take arms, then waits for a person (or a
scheduled meeting) to start a VP for the Meet link whose meeting carries the
take's labels, for example with **Start now** on the meeting page or the MCP
`start_meeting_now` tool with `labels`. Everything it writes (status file,
guest state files, reports) goes under `--work-dir`, by default the repo's
gitignored `scratch/meeting-takes/`.

### The storyboard

YAML or JSON; `defaults` apply to every take that does not set the field, and
relative paths are from the storyboard's folder. See
[`fixtures/storyboard.yaml`](fixtures/storyboard.yaml).

| Field | Meaning |
|-------|---------|
| `name` | The take's name, used in every status line (letters, digits, `.`, `_`, `-`). |
| `meet_url`, `stack`, `region` | The meeting link, and the stack and Region the guests run in. |
| `labels` | Mapping of label keys to values. The VP's meeting is the `IN_PROGRESS` one from `list_meetings` carrying all of them. |
| `speakers` | List of `{name, slug, track}`: the name typed into Meet, a lower-case slug, and the WAV the guest plays. |
| `keepalives` | Guest state files of keepalive guests; they type the consent too. |
| `extra_consenters` | How many people present reply by themselves (counted in the report, never typed for). |
| `advance_consent` | Mapping of speaker slug to a greeting: a speaker who consented in advance writes this instead of the consent. |
| `steps` | List of `{at, guest, command, text}`: seconds from the start of the tracks, a speaker slug, and `chat`, `present` or `unpresent`. Run in time order. |
| `delete_meeting` | Delete the meeting after its report (for rehearsals). Default `false`. |
| `playback_check` | After `playat`, check every guest's log for its scheduled playback, and fail the take if one did not. Default `false`. |
| `consent_text`, `max_minutes`, `tail_s`, `arm_timeout_min` | The consent reply (`LMA, I consent`), the guests' time limit (40), the wait after the track for live guidance's last pass (90 s), and how long an armed take waits for its VP (60 min). |

### What a take does

1. **Arm.** Writes `ARMED`, then polls for the VP's meeting. A VP created since
   arming that FAILED (Meet turned it away) is reported and the take re-armed,
   so whoever starts the VP starts another.
2. **Guests.** Waits for the VP to be `JOINED` or `ACTIVE`, then starts every
   speaker guest at once with `--start-audio on-command`.
3. **Consent.** Waits 30 seconds after the last guest is in, then every speaker
   and keepalive types the consent (a speaker with consent given in advance
   greets instead). If consent is still pending after 90 seconds, everyone
   present writes again; if a greeter's consent given in advance has not been
   applied after 150 seconds, they type the consent; after 240 seconds the take
   fails.
4. **Capture.** Every guest is told to `playat` one moment 20 seconds ahead;
   the steps run at their times; after the longest track and `tail_s` the VP is
   ended, the speakers leave (keepalives stay), and the take waits up to 10
   minutes for the summary.
5. **Report and finish.** Writes `report-<take>-<time>.json`, deletes the
   meeting if asked, and writes `DONE`. The next take then arms.

A failure at any point writes `FAILED`, has the speaker guests leave, ends the
Virtual Participant if it had joined, and stops the chain.

### The status file

`<work-dir>/status.txt` (or `--status-file`), one line per event, each prefixed
with the local time `HH:MM:SS`:

| Line | When |
|------|------|
| `HOLD <take>: not armed (<reason>)` | The HOLD file exists (its text is the reason); nothing armed. |
| `ARMED <take>` | Waiting for the VP; again after a refused VP. |
| `FAILED <take> <reason>` | A VP was refused (the take re-arms), or the take stopped. |
| `VP seen <take> vp=<id> meeting=<id>` | The labelled meeting has a VP. |
| `VP joined <take> (<status>)` | The VP is in the meeting. |
| `guests in <take> (join spread N s; …)` | Every speaker guest is in the call. |
| `advance consent <take>: …` | Greeters greeted, or fell back to typed consent. |
| `consent <take>: still pending after 90 s; everyone present writes again` | The second round of replies. |
| `consent granted <take> at <time> (in advance: …)` | Consent granted. |
| `capture start <take>: tracks play at HH:MM:SS for N s` | The tracks are scheduled. |
| `playback <take>: every guest scheduled its track` | With `playback_check`. |
| `step <take> +Ns <slug> <command> ok` or `… FAILED <error>` | A timed step. |
| `track end <take>`, `VP ended <take>`, `summary written <take>` | The end of the meeting. |
| `report <take> <path>` | The report. |
| `deleted <take> <meetingId>` | With `delete_meeting`. |
| `DONE <take> <meetingId>` | The take is finished; the next one arms. |

Create `<work-dir>/HOLD` (or `--hold-file`) to stop the next take from arming,
for example while someone fixes the meeting; delete it and run again.

### The report

JSON with the structure of what the meeting produced, never its summary text:
the export's keys, format and schema version, whether the transcript was kept,
the transcript's segment count, kinds and chat lines, the consent status, each
consent evidence image's kind and its check's verdict (from
`get_meeting_record`'s consent section, which needs the meeting's owner or an
Admin) and the counts by verdict, whether audio and
video recordings exist, each whiteboard's title, template, version and panel
count, the numbers of decisions and risks (null where the export has no such
part), action items, links, key frames,
guidance items and checklist items, and the summary's section keys. Keep
reports in the gitignored work folder; read the summary itself in the web UI.

## Consent in a simulated meeting

With Meeting Consent set to Opt-in and the each-participant rule
([Meeting Consent](../../docs/meeting-consent.md)), a simulated meeting starts
capturing only when everyone present is covered. What that means for a script:

- **Every attendee present must consent**, keepalive guests included.
- **The VP learns a name only from a chat sender or the active speaker.** A
  silent attendee stays unidentified until they write.
- **Someone joining resets who is identified,** and so can a screen share: the
  VP counts attendees every 20 seconds, and when the count goes up everyone must
  be seen again. So the runner waits about 30 seconds after the last guest is in
  before anyone replies, and has everyone write again if consent is still
  pending after 90 seconds.
- **A guest who consented in advance greets the chat** (a message not addressed
  to LMA) rather than replying, so the VP can match them to their consent.
- **Anyone joining mid-take pauses capture** until everyone is seen again. Never
  restart a keepalive, or let a guest rejoin, during a take.

## Tests

`scripts/tests/test_meeting_guest.py`, `test_run_takes.py`, `test_mcp_client.py`
and `test_speaker_tracks.py` run in CI's demo recorder step (`make
test-ux-recorder`), with AWS, MCP and Meet faked. The integration tests
`integ-tests/test_meet_end_to_end.py` and `integ-tests/test_vp_spoken_consent.py`
use `meeting_guest.py` with its default `on-join` audio.
